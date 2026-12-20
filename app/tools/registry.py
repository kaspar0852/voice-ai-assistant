import json
import logging
from dataclasses import dataclass
from datetime import date as dt_date
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ValidationError, field_validator, model_validator

from app.tools.appointment_tools import (
    book_appointment,
    cancel_appointment,
    reschedule_appointment,
    check_availability,
)
from app.services import call_log, claim_guard
from app.services.clinic_profile import ProfileUnavailable, current_profile
from app.services.callbacks import request_callback
from app.services.phone import validate_phone
from app.tools.knowledge_tools import search_clinic_knowledge


logger = logging.getLogger("front_desk.tools")


def _validate_phone_digits(value: str) -> str:
    return validate_phone(value)


class SlotInputBase(BaseModel):
    """Shared slot validation for appointment-related tools."""

    date: dt_date
    time: str
    service: str

    @field_validator("time")
    @classmethod
    def validate_hhmm(cls, value: str) -> str:
        parts = value.split(":")
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            raise ValueError("time must be in 24-hour HH:MM format (e.g. '14:00')")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("hour must be 00-23 and minute must be 00-59")
        return f"{hour:02d}:{minute:02d}"


class CheckAvailabilityInput(SlotInputBase):
    """Validated input schema for check_availability."""


class BookAppointmentInput(SlotInputBase):
    """Validated input schema for book_appointment."""

    patient_name: str
    patient_phone: str

    @field_validator("date")
    @classmethod
    def validate_not_in_past(cls, value: dt_date) -> dt_date:
        if value < dt_date.today():
            raise ValueError("date cannot be in the past")
        return value

    @field_validator("patient_name")
    @classmethod
    def validate_patient_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("patient_name must be at least 2 characters")
        return cleaned

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: str) -> str:
        return _validate_phone_digits(value)


class CancelAppointmentInput(BaseModel):
    """Validated input schema for cancel_appointment: a booking reference, or the date and time of the slot."""

    patient_phone: str
    booking_id: str | None = None
    date: dt_date | None = None
    time: str | None = None

    @field_validator("booking_id")
    @classmethod
    def validate_booking_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip().upper()
        if len(cleaned) < 4:
            raise ValueError("booking_id must be a valid booking reference")
        return cleaned

    @field_validator("time")
    @classmethod
    def validate_time(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return SlotInputBase.validate_hhmm(value)

    @model_validator(mode="after")
    def require_reference_or_slot(self) -> "CancelAppointmentInput":
        if not self.booking_id and not (self.date and self.time):
            raise ValueError("Provide the booking_id, or both the date and the time of the appointment")
        return self

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: str) -> str:
        return _validate_phone_digits(value)


class RescheduleAppointmentInput(BaseModel):
    """Validated input schema for reschedule_appointment."""

    patient_phone: str
    new_date: dt_date
    new_time: str
    booking_id: str | None = None
    date: dt_date | None = None
    time: str | None = None

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: str) -> str:
        return _validate_phone_digits(value)

    @field_validator("new_date")
    @classmethod
    def validate_new_date(cls, value: dt_date) -> dt_date:
        if value < dt_date.today():
            raise ValueError("new_date cannot be in the past")
        return value

    @field_validator("new_time", "time")
    @classmethod
    def validate_times(cls, value: str | None) -> str | None:
        return None if value is None else SlotInputBase.validate_hhmm(value)

    @field_validator("booking_id")
    @classmethod
    def validate_booking_id(cls, value: str | None) -> str | None:
        return CancelAppointmentInput.validate_booking_id(value)

    @model_validator(mode="after")
    def require_reference_or_slot(self) -> "RescheduleAppointmentInput":
        if not self.booking_id and not (self.date and self.time):
            raise ValueError("Provide the booking_id, or both the current date and time of the appointment")
        return self


class RequestCallbackInput(BaseModel):
    """Validated input schema for request_callback."""

    patient_name: str
    patient_phone: str
    reason: str
    urgent: bool = False

    @field_validator("patient_name")
    @classmethod
    def validate_patient_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("patient_name must be at least 2 characters")
        return cleaned

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: str) -> str:
        return _validate_phone_digits(value)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not 3 <= len(cleaned) <= 300:
            raise ValueError("reason must be between 3 and 300 characters")
        return cleaned


class SearchClinicKnowledgeInput(BaseModel):
    """Validated input schema for search_clinic_knowledge."""

    query: str

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("query must be at least 2 characters")
        if len(cleaned) > 300:
            raise ValueError("query must be 300 characters or fewer")
        return cleaned


@dataclass(frozen=True)
class ToolSpec:
    """Pairs an input schema, async handler, and safety/concurrency policy."""

    schema: type[BaseModel]
    handler: Callable[..., Awaitable[Any]]
    read_only: bool = True
    requires_confirmation: bool = False


TOOL_REGISTRY: dict[str, ToolSpec] = {
    "check_availability": ToolSpec(
        schema=CheckAvailabilityInput,
        handler=check_availability,
        read_only=True,
        requires_confirmation=False,
    ),
    "book_appointment": ToolSpec(
        schema=BookAppointmentInput,
        handler=book_appointment,
        read_only=False,
        requires_confirmation=True,
    ),
    "cancel_appointment": ToolSpec(
        schema=CancelAppointmentInput,
        handler=cancel_appointment,
        read_only=False,
        requires_confirmation=True,
    ),
    "reschedule_appointment": ToolSpec(
        schema=RescheduleAppointmentInput,
        handler=reschedule_appointment,
        read_only=False,
        requires_confirmation=True,
    ),
    "request_callback": ToolSpec(
        schema=RequestCallbackInput,
        handler=request_callback,
        read_only=False,
        requires_confirmation=False,
    ),
    "search_clinic_knowledge": ToolSpec(
        schema=SearchClinicKnowledgeInput,
        handler=search_clinic_knowledge,
        read_only=True,
        requires_confirmation=False,
    ),
}


def is_read_only_tool(name: str) -> bool:
    """Return True only for registered read-only tools safe for concurrent execution."""
    spec = TOOL_REGISTRY.get(name)
    return bool(spec and spec.read_only)


def requires_confirmation_tool(name: str) -> bool:
    """Return True if executing the tool requires explicit user approval first."""
    spec = TOOL_REGISTRY.get(name)
    return bool(spec and spec.requires_confirmation)


def validate_tool_arguments(
    name: str, raw_arguments: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse and Pydantic-validate LLM tool arguments.

    Returns (validated_kwargs, None) on success or (None, json_error_str) on failure.
    """
    spec = TOOL_REGISTRY.get(name)
    if spec is None:
        return None, json.dumps({"error": f"Unknown tool: '{name}'"})

    try:
        parsed_args = json.loads(raw_arguments)
    except json.JSONDecodeError as exc:
        return None, json.dumps({"error": f"Invalid JSON arguments: {exc.msg}"})

    if not isinstance(parsed_args, dict):
        return None, json.dumps({"error": "Tool arguments must decode to a JSON object."})

    try:
        validated = spec.schema(**parsed_args)
    except ValidationError as exc:
        details = [
            {
                "field": ".".join(str(part) for part in err["loc"]),
                "message": err["msg"],
            }
            for err in exc.errors()
        ]
        logger.warning(json.dumps({"event": "tool_rejected", "tool": name, "fields": [d["field"] for d in details], "reasons": [d["message"][:80] for d in details]}))
        return None, json.dumps({"error": "Validation failed", "details": details})

    kwargs = validated.model_dump(exclude_none=True)
    for field in ("date", "new_date"):
        if isinstance(kwargs.get(field), dt_date):
            kwargs[field] = kwargs[field].isoformat()
    return kwargs, None


async def booking_problem(name: str, kwargs: dict[str, Any]) -> str | None:
    if name not in ("check_availability", "book_appointment", "reschedule_appointment"):
        return None
    try:
        profile = await current_profile()
    except ProfileUnavailable as exc:
        return json.dumps({"error": str(exc)})
    service = kwargs.get("service")
    if service is not None and service not in profile.service_ids:
        return json.dumps({"error": f"The clinic does not offer '{service}'.", "services": profile.service_ids})
    if name == "check_availability":
        return None
    date = kwargs.get("new_date") or kwargs.get("date")
    time = kwargs.get("new_time") or kwargs.get("time")
    closed = profile.closed_reason(date)
    if closed:
        return json.dumps({"error": closed})
    if time not in profile.slots_for(date):
        return json.dumps({"error": f"'{time}' is not one of the clinic's appointment times.", "times_that_day": profile.slots_for(date)})
    return None


def _simulated_result(name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    result = {**kwargs, "simulated": True}
    if name == "reschedule_appointment":
        result.update(rescheduled=True, date=kwargs.get("new_date"), time=kwargs.get("new_time"))
    else:
        flag = {"book_appointment": "booked", "cancel_appointment": "cancelled", "request_callback": "saved"}[name]
        result[flag] = True
    return result


async def execute_validated_tool(name: str, kwargs: dict[str, Any]) -> str:
    """Execute a registered tool with pre-validated kwargs and return JSON output."""
    spec = TOOL_REGISTRY.get(name)
    if spec is None:
        return json.dumps({"error": f"Unknown tool: '{name}'"})

    problem = await booking_problem(name, kwargs)
    if problem is not None:
        return problem
    try:
        if not spec.read_only and call_log.is_test_conversation(call_log.current_conversation_id()):
            result = _simulated_result(name, kwargs)
        else:
            result = await spec.handler(**kwargs)
    except ProfileUnavailable as exc:
        return json.dumps({"error": str(exc)})
    except Exception:
        logger.exception(json.dumps({"event": "tool_crashed", "tool": name}))
        return json.dumps({"error": "Tool execution failed due to an internal error."})
    outcome = next((key for key in ("booked", "cancelled", "rescheduled", "saved", "available") if key in result), None)
    logger.info(json.dumps({
        "event": "tool_result", "tool": name,
        "outcome": result.get(outcome) if outcome else None,
        "error": str(result.get("error", ""))[:120] or None,
    }))
    claim_guard.record_result(result)
    await call_log.note_tool_result(name, result)
    return json.dumps(result)


async def execute_tool(name: str, raw_arguments: str) -> str:
    """Validate LLM-supplied tool arguments and execute the registered tool.

    Always returns a JSON string so both successes and recoverable errors can
    be returned directly to the LLM as function_call_output.
    """
    kwargs, error_json = validate_tool_arguments(name, raw_arguments)
    if error_json is not None:
        return error_json
    assert kwargs is not None
    return await execute_validated_tool(name, kwargs)
