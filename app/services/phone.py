from __future__ import annotations

import phonenumbers

REJECTED = (
    "That does not look like a real phone number. Ask the caller to say it once more, digit by digit, "
    "including the country code if it is not a US number. Accept what they say; do not ask more than twice."
)

_policy: dict[str, object] = {"strict": False, "region": "US"}


def configure_phone_policy(strict: bool, region: str) -> None:
    _policy["strict"] = strict
    _policy["region"] = region.upper()


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def looks_made_up(national_number: str) -> bool:
    if len(set(national_number)) <= 2:
        return True
    ascending = "01234567890123456789"
    descending = ascending[::-1]
    return any(national_number[i : i + 7] in ascending or national_number[i : i + 7] in descending
               for i in range(len(national_number) - 6))


def validate_phone(value: str) -> str:
    cleaned = value.strip()
    digits = _digits(cleaned)
    if not 7 <= len(digits) <= 15:
        raise ValueError("patient_phone must contain between 7 and 15 digits")
    if not _policy["strict"]:
        return cleaned
    attempts = [cleaned]
    if not cleaned.startswith("+") and not digits.startswith("0"):
        attempts.append(f"+{digits}")
    for attempt in attempts:
        try:
            parsed = phonenumbers.parse(attempt, str(_policy["region"]))
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_valid_number(parsed) and not looks_made_up(str(parsed.national_number)):
            return cleaned
    raise ValueError(REJECTED)
