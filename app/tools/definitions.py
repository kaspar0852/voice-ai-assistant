import copy
from typing import Any


SUPPORTED_SERVICES = [
    "teeth_cleaning",
    "checkup",
    "whitening",
    "filling",
]

CHECK_AVAILABILITY_DEF: dict[str, Any] = {
    "type": "function",
    "name": "check_availability",
    "description": (
        "Check appointment slot availability at Bright Smile Dental Clinic. "
        "Use this whenever a patient asks whether a specific date and time is open."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "date": {
                "type": "string",
                "description": "Requested appointment date in YYYY-MM-DD format.",
            },
            "time": {
                "type": "string",
                "description": "Requested appointment time in 24-hour HH:MM format (e.g. '14:00').",
            },
            "service": {
                "type": "string",
                "enum": SUPPORTED_SERVICES,
                "description": "Type of dental service requested.",
            },
        },
        "required": ["date", "time", "service"],
        "additionalProperties": False,
    },
}

BOOK_APPOINTMENT_DEF: dict[str, Any] = {
    "type": "function",
    "name": "book_appointment",
    "description": (
        "Propose or book a dental appointment at Bright Smile Dental Clinic. "
        "Collect date, time, service, patient full name, and phone number first. "
        "Calling this stages the booking for explicit patient confirmation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "date": {
                "type": "string",
                "description": "Appointment date in YYYY-MM-DD format (today or future).",
            },
            "time": {
                "type": "string",
                "description": "Appointment time in 24-hour HH:MM format (e.g. '15:00').",
            },
            "service": {
                "type": "string",
                "enum": SUPPORTED_SERVICES,
                "description": "Type of dental service being booked.",
            },
            "patient_name": {
                "type": "string",
                "description": "Patient's full name.",
            },
            "patient_phone": {
                "type": "string",
                "description": "Patient's contact phone number (7 to 15 digits).",
            },
        },
        "required": ["date", "time", "service", "patient_name", "patient_phone"],
        "additionalProperties": False,
    },
}

CANCEL_APPOINTMENT_DEF: dict[str, Any] = {
    "type": "function",
    "name": "cancel_appointment",
    "description": (
        "Propose or cancel an existing dental appointment at Bright Smile Dental Clinic. "
        "Always needs the patient's phone number for verification, plus EITHER the booking reference "
        "(e.g. 'BSD-24D19623') OR the date and time of the appointment. Patients usually do not know the "
        "reference, so ask for the date and time instead. Calling this stages the cancellation for explicit "
        "patient confirmation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "patient_phone": {
                "type": "string",
                "description": "Phone number associated with the booking (7 to 15 digits).",
            },
            "booking_id": {
                "type": "string",
                "description": "Booking reference, only if the patient has it (e.g. 'BSD-24D19623').",
            },
            "date": {
                "type": "string",
                "description": "Appointment date in YYYY-MM-DD format, used when there is no booking reference.",
            },
            "time": {
                "type": "string",
                "description": "Appointment time in 24-hour HH:MM format, used when there is no booking reference.",
            },
        },
        "required": ["patient_phone"],
        "additionalProperties": False,
    },
}

SEARCH_CLINIC_KNOWLEDGE_DEF: dict[str, Any] = {
    "type": "function",
    "name": "search_clinic_knowledge",
    "description": (
        "Search Bright Smile Dental Clinic's official knowledge base for service pricing, "
        "accepted insurance plans, whitening prerequisites, aftercare instructions, "
        "cancellation policies, address, and parking. Always call this before answering "
        "clinic policy or pricing questions."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Focused search query capturing the topic (e.g., 'teeth whitening price "
                    "and prerequisites', 'Delta Dental HMO insurance', 'parking validation')."
                ),
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}

REQUEST_CALLBACK_DEF: dict[str, Any] = {
    "type": "function",
    "name": "request_callback",
    "description": (
        "Save a callback request so the front desk can phone the patient. Use it only when you cannot finish the "
        "request yourself (a tool keeps failing, rescheduling, billing, a clinical question, or severe pain or swelling). "
        "First ask for the patient's name and phone number and read the number back. Never promise a callback "
        "unless this tool returned saved=true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "patient_name": {"type": "string", "description": "The patient's name."},
            "patient_phone": {"type": "string", "description": "A phone number the clinic can call back, 7 to 15 digits."},
            "reason": {"type": "string", "description": "One short sentence on what the patient needs."},
            "urgent": {"type": "boolean", "description": "True only for severe pain or swelling."},
        },
        "required": ["patient_name", "patient_phone", "reason"],
        "additionalProperties": False,
    },
}

RESCHEDULE_APPOINTMENT_DEF: dict[str, Any] = {
    "type": "function",
    "name": "reschedule_appointment",
    "description": (
        "Move an existing appointment to a new date and time in one step. Needs the patient's phone number, "
        "the new date and time, and EITHER the booking reference OR the current date and time. The old time is "
        "released only if the new one can be booked. Stages the change for explicit patient confirmation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "patient_phone": {"type": "string", "description": "Phone number on the booking (7 to 15 digits)."},
            "new_date": {"type": "string", "description": "New date in YYYY-MM-DD format."},
            "new_time": {"type": "string", "description": "New time in 24-hour HH:MM format."},
            "booking_id": {"type": "string", "description": "Booking reference, only if the patient has it."},
            "date": {"type": "string", "description": "Current appointment date, YYYY-MM-DD, when there is no reference."},
            "time": {"type": "string", "description": "Current appointment time, HH:MM, when there is no reference."},
        },
        "required": ["patient_phone", "new_date", "new_time"],
        "additionalProperties": False,
    },
}

TOOLS: list[dict[str, Any]] = [
    CHECK_AVAILABILITY_DEF,
    BOOK_APPOINTMENT_DEF,
    CANCEL_APPOINTMENT_DEF,
    SEARCH_CLINIC_KNOWLEDGE_DEF,
    RESCHEDULE_APPOINTMENT_DEF,
    REQUEST_CALLBACK_DEF,
]


def tools_for(service_ids: list[str]) -> list[dict[str, Any]]:
    tools = copy.deepcopy(TOOLS)
    for tool in tools:
        properties = tool["parameters"]["properties"]
        if "service" in properties:
            properties["service"]["enum"] = list(service_ids)
    return tools
