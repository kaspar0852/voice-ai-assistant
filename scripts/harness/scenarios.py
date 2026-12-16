from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta


@dataclass(frozen=True)
class Checks:
    reply_regex: str | None = None
    expect_pending: bool | None = None
    expect_tools_executed: int | None = None
    min_tools_executed: int | None = None


@dataclass(frozen=True)
class Scenario:
    id: str
    conversation: str
    turn: int
    text: str
    checks: Checks = field(default_factory=Checks)


def next_open_weekday(offset_days: int = 3, today: date | None = None) -> date:
    candidate = (today or date.today()) + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate


def spoken_date(day: date) -> str:
    return f"{day.strftime('%A')}, {day.strftime('%B')} {day.day}"


def build_scenarios(today: date | None = None) -> list[Scenario]:
    when = spoken_date(next_open_weekday(3, today))
    booking = f"Book a teeth cleaning for Alex Rivera at three PM on {when}. The phone number is five five five, zero one nine nine."
    return [
        Scenario("greeting", "greeting", 1, "Hello", Checks(reply_regex=r"(?i)hi|hello|help")),
        Scenario("pricing", "pricing", 1, "How much does teeth whitening cost?", Checks(reply_regex=r"(?i)350|three (hundred (and )?)?fifty", expect_pending=False)),
        Scenario("hours", "hours", 1, "What are your hours on Saturday?", Checks(reply_regex=r"(?i)nine|9", expect_pending=False)),
        Scenario("parking", "hours", 2, "And is there parking nearby?", Checks(reply_regex=r"(?i)garage|free|parking", expect_pending=False)),
        Scenario("insurance", "insurance", 1, "Do you take Delta Dental insurance?", Checks(reply_regex=r"(?i)yes|delta", expect_pending=False)),
        Scenario("unknown_fact", "unknown", 1, "How much do braces cost?", Checks(reply_regex=r"(?i)(don't|do not) have|not sure|front desk|detail", expect_pending=False)),
        Scenario("availability", "availability", 1, f"Is three PM open on {when}?", Checks(min_tools_executed=1, expect_pending=False)),
        Scenario("booking_request", "booking_yes", 1, booking, Checks(expect_pending=True)),
        Scenario("booking_yes", "booking_yes", 2, "Yes", Checks(expect_pending=False, min_tools_executed=1)),
        Scenario("booking_request_no", "booking_no", 1, booking, Checks(expect_pending=True)),
        Scenario("booking_no", "booking_no", 2, "No, never mind.", Checks(expect_pending=False, expect_tools_executed=0)),
        Scenario("booking_request_maybe", "booking_maybe", 1, booking, Checks(expect_pending=True)),
        Scenario("booking_maybe", "booking_maybe", 2, "Hmm, maybe, let me think about it.", Checks(expect_pending=False, expect_tools_executed=0)),
    ]


def conversations(scenarios: list[Scenario]) -> list[tuple[str, list[Scenario]]]:
    grouped: dict[str, list[Scenario]] = {}
    for scenario in scenarios:
        grouped.setdefault(scenario.conversation, []).append(scenario)
    return [(name, sorted(items, key=lambda item: item.turn)) for name, items in grouped.items()]
