from __future__ import annotations

from dataclasses import dataclass
from datetime import date as dt_date
import hashlib
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.services.tenant_context import get_current_tenant_id

logger = logging.getLogger("front_desk.clinic_profile")

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
CACHE_SECONDS = 15.0
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SPOKEN_PRICE_RE = re.compile(r"\bcosts? \$\d")
UNAVAILABLE_MESSAGE = (
    "The clinic's opening hours could not be loaded, so nothing can be checked or booked right now. "
    "Offer to take a callback request."
)


def to_minutes(value: str) -> int:
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def to_clock(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"


class TimeRange(BaseModel):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def valid_time(cls, value: str) -> str:
        if not _TIME_RE.match(value):
            raise ValueError("times must look like 09:00")
        return value

    @model_validator(mode="after")
    def ordered(self) -> "TimeRange":
        if to_minutes(self.start) >= to_minutes(self.end):
            raise ValueError("each opening range must end after it starts")
        return self


class Service(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9]+(?:_[a-z0-9]+)*$", max_length=40)
    name: str = Field(min_length=2, max_length=60)
    price: str = Field(default="", max_length=80)

    @field_validator("name", "price")
    @classmethod
    def single_line(cls, value: str) -> str:
        return " ".join(value.split())


class ClosedDate(BaseModel):
    date: dt_date
    name: str = Field(default="", max_length=60)

    @field_validator("name")
    @classmethod
    def single_line(cls, value: str) -> str:
        return " ".join(value.split())


def _default_weekly() -> dict[str, list[TimeRange]]:
    day = [TimeRange(start="09:00", end="12:00"), TimeRange(start="13:00", end="17:00")]
    return {name: ([] if name == "sun" else list(day)) for name in WEEKDAYS}


def _default_services() -> list[Service]:
    return [
        Service(id="teeth_cleaning", name="Teeth cleaning", price="$120"),
        Service(id="checkup", name="Checkup", price="$95"),
        Service(id="whitening", name="Whitening", price="$350 in-office, $220 take-home kit"),
        Service(id="filling", name="Filling", price="$180 to $260"),
    ]


class ScheduleConfig(BaseModel):
    slot_minutes: Literal[30, 45, 60] = 60
    weekly: dict[str, list[TimeRange]] = Field(default_factory=_default_weekly)
    closed_dates: list[ClosedDate] = Field(default_factory=list, max_length=100)
    services: list[Service] = Field(default_factory=_default_services, min_length=1, max_length=20)

    @field_validator("weekly")
    @classmethod
    def valid_week(cls, value: dict[str, list[TimeRange]]) -> dict[str, list[TimeRange]]:
        if set(value) - set(WEEKDAYS):
            raise ValueError(f"days must be one of {', '.join(WEEKDAYS)}")
        week: dict[str, list[TimeRange]] = {}
        for name in WEEKDAYS:
            ranges = sorted(value.get(name, []), key=lambda item: item.start)
            for earlier, later in zip(ranges, ranges[1:]):
                if to_minutes(later.start) < to_minutes(earlier.end):
                    raise ValueError("opening ranges on one day must not overlap")
            week[name] = ranges
        return week

    @model_validator(mode="after")
    def usable(self) -> "ScheduleConfig":
        if len({service.id for service in self.services}) != len(self.services):
            raise ValueError("service IDs must be unique")
        if not any(
            to_minutes(item.end) - to_minutes(item.start) >= self.slot_minutes for day in self.weekly.values() for item in day
        ):
            raise ValueError("at least one day needs an opening long enough for one appointment")
        return self


@dataclass(frozen=True)
class ClinicProfile:
    schedule: ScheduleConfig
    configured: bool = False
    timezone: str | None = None
    clinic_name: str | None = None

    @property
    def slot_minutes(self) -> int:
        return self.schedule.slot_minutes

    @property
    def service_ids(self) -> list[str]:
        return [service.id for service in self.schedule.services]

    @property
    def version(self) -> str:
        return hashlib.sha256(self.schedule.model_dump_json().encode()).hexdigest()[:12]

    def closed_reason(self, date: str) -> str | None:
        day = dt_date.fromisoformat(date)
        for closed in self.schedule.closed_dates:
            if closed.date == day:
                return f"The clinic is closed on {date}" + (f" for {closed.name}." if closed.name else ".")
        if not self.schedule.weekly[WEEKDAYS[day.weekday()]]:
            return f"The clinic is closed on {WEEKDAY_NAMES[day.weekday()]}s."
        return None

    def slots_for(self, date: str) -> list[str]:
        if self.closed_reason(date):
            return []
        day = dt_date.fromisoformat(date)
        step = self.slot_minutes
        return [
            to_clock(start)
            for item in self.schedule.weekly[WEEKDAYS[day.weekday()]]
            for start in range(to_minutes(item.start), to_minutes(item.end) - step + 1, step)
        ]

    def open_slots(self, date: str, busy: list[tuple[int, int]]) -> list[str]:
        return [
            slot for slot in self.slots_for(date)
            if not overlaps(to_minutes(slot), self.slot_minutes, busy)
        ]

    def evaluate(self, date: str, time: str, busy: list[tuple[int, int]]) -> tuple[bool, list[str], str | None]:
        closed = self.closed_reason(date)
        if closed:
            return False, [], closed
        open_slots = self.open_slots(date, busy)
        if time not in self.slots_for(date):
            return False, open_slots, f"Requested time '{time}' is outside the clinic's appointment times."
        if time not in open_slots:
            return False, open_slots, "Requested slot is already booked."
        return True, [], None

    def hours_lines(self) -> list[str]:
        lines = []
        for index, name in enumerate(WEEKDAYS):
            ranges = self.schedule.weekly[name]
            text = ", ".join(f"{item.start} to {item.end}" for item in ranges) if ranges else "closed"
            lines.append(f"{WEEKDAY_NAMES[index]}: {text}")
        return lines

    def summary(self, today: str) -> str:
        parts = [
            "Opening hours:\n" + "\n".join(self.hours_lines()),
            f"Appointments last {self.slot_minutes} minutes. Only offer start times returned by the availability tool.",
        ]
        upcoming = sorted(
            (item for item in self.schedule.closed_dates if item.date.isoformat() >= today), key=lambda item: item.date
        )[:20]
        if upcoming:
            parts.append(
                "Closed dates: "
                + "; ".join(item.date.isoformat() + (f" ({item.name})" if item.name else "") for item in upcoming)
                + "."
            )
        lines = [
            f"- {service.name} (service id {service.id})" + (f": {service.price}" if service.price else ": price not listed")
            if self.configured else f"- {service.id}"
            for service in self.schedule.services
        ]
        parts.append("Services:\n" + "\n".join(lines))
        if self.configured:
            parts.append(
                "These hours, services and prices are set by the clinic. They override anything different in "
                "reference excerpts."
            )
        return "\n".join(parts)

    def filter_reference(self, text: str) -> str:
        if not self.configured:
            return text
        kept: list[str] = []
        skipping = False
        for line in text.splitlines():
            if line.startswith("## "):
                skipping = "pricing" in line.lower()
            if skipping or line.lstrip().startswith("- **Hours:**") or _SPOKEN_PRICE_RE.search(line):
                continue
            kept.append(line)
        return "\n".join(kept)


def overlaps(start: int, minutes: int, busy: list[tuple[int, int]]) -> bool:
    return any(start < end and start + minutes > begin for begin, end in busy)


DEFAULT_PROFILE = ClinicProfile(ScheduleConfig())


def profile_from_clinic(clinic: dict[str, Any] | None) -> ClinicProfile:
    if not clinic:
        return DEFAULT_PROFILE
    raw = clinic.get("schedule_config")
    if isinstance(raw, str):
        raw = json.loads(raw)
    return ClinicProfile(
        schedule=ScheduleConfig.model_validate(raw) if raw else DEFAULT_PROFILE.schedule,
        configured=bool(raw),
        timezone=clinic.get("timezone"),
        clinic_name=clinic.get("clinic_name"),
    )


class ProfileUnavailable(RuntimeError):
    pass


ProfileLoader = Callable[[str], Awaitable["dict[str, Any] | None"]]

_loader: ProfileLoader | None = None
_cache: dict[str, tuple[float, ClinicProfile]] = {}


def configure_profile_loader(loader: ProfileLoader | None) -> ProfileLoader | None:
    global _loader
    previous = _loader
    _loader = loader
    _cache.clear()
    return previous


def forget(tenant_id: str) -> None:
    _cache.pop(tenant_id, None)


async def current_profile() -> ClinicProfile:
    tenant_id = get_current_tenant_id()
    if _loader is None:
        return DEFAULT_PROFILE
    cached = _cache.get(tenant_id)
    if cached is not None and time.monotonic() < cached[0]:
        return cached[1]
    try:
        profile = profile_from_clinic(await _loader(tenant_id))
    except Exception as exc:
        logger.warning(json.dumps({"event": "clinic_profile_unavailable", "error": type(exc).__name__}))
        raise ProfileUnavailable(UNAVAILABLE_MESSAGE) from exc
    _cache[tenant_id] = (time.monotonic() + CACHE_SECONDS, profile)
    return profile


async def current_profile_or_none() -> ClinicProfile | None:
    try:
        return await current_profile()
    except ProfileUnavailable:
        return None


def live_facts(profile: ClinicProfile | None, reference: str) -> str:
    if profile is None:
        return ""
    if not profile.configured:
        return reference
    today = dt_date.today().isoformat()
    return f"{profile.summary(today)}\n\n{profile.filter_reference(reference)}".strip()
