import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from app.services.reminders import MAX_ATTEMPTS, OutboxSender, ReminderService, TwilioSender, ensure_schema, reminder_text
from tests.test_hybrid_schedule import postgres_url, with_db  # noqa: F401

ZONE = ZoneInfo("America/New_York")


class RecordingSender:
    delivery = "recorded"

    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = fail

    async def send(self, to_phone: str, body: str) -> None:
        await asyncio.sleep(0.01)
        if self.fail:
            raise RuntimeError("provider down")
        self.sent.append((to_phone, body))


async def add(pool, booking_id: str, hours_ahead: float, status: str = "confirmed", booked_hours_ago: float = 48, phone: str = "(212) 555-0147") -> None:
    when = (datetime.now(ZONE) + timedelta(hours=hours_ahead)).replace(second=0, microsecond=0)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO appointments (tenant_id, booking_id, appt_date, appt_time, service, patient_name, patient_phone, status, created_at)"
            " VALUES ('clinic_a',$1,$2,$3,'teeth_cleaning','Ann Lee',$4,$5, NOW() - make_interval(hours => $6))",
            booking_id, when.date(), when.strftime("%H:%M"), phone, status, booked_hours_ago,
        )


def service(pool, sender) -> ReminderService:
    return ReminderService(pool, sender, "Bright Smile Dental Clinic", "America/New_York", 24)


def test_text_is_short_and_has_day_time_and_service_but_no_reference() -> None:
    text = reminder_text("Bright Smile Dental Clinic", "Ann Lee", "teeth_cleaning", datetime(2030, 1, 7, 14, 30))
    assert text == "Hi Ann, a reminder of your teeth cleaning at Bright Smile Dental Clinic on Monday, January 7 at 2:30 PM. Need to change it? Call us."
    assert len(text) < 160


def test_due_appointments_are_reminded_once_and_logged(postgres_url) -> None:  # noqa: F811
    async def scenario(pool) -> None:
        await ensure_schema(pool)
        await add(pool, "due", 20)
        await add(pool, "too_far", 48)
        await add(pool, "too_soon", 0.5)
        await add(pool, "cancelled", 21, status="cancelled")
        await add(pool, "just_booked", 22, booked_hours_ago=0)
        sender = RecordingSender()
        reminders = service(pool, sender)
        assert await reminders.run_once() == {"sent": 1, "failed": 0}
        assert await reminders.run_once() == {"sent": 0, "failed": 0}
        assert len(sender.sent) == 1 and "teeth cleaning" in sender.sent[0][1]
        messages = await reminders.recent_messages("clinic_a")
        assert len(messages) == 1 and messages[0]["booking_id"] == "due" and messages[0]["delivery"] == "recorded"
        assert await reminders.recent_messages("clinic_b") == []

    with_db(postgres_url, scenario)


def test_a_failing_provider_is_retried_then_given_up_on(postgres_url) -> None:  # noqa: F811
    async def scenario(pool) -> None:
        await ensure_schema(pool)
        await add(pool, "due", 20)
        broken = service(pool, RecordingSender(fail=True))
        for _ in range(MAX_ATTEMPTS):
            assert await broken.run_once() == {"sent": 0, "failed": 1}
        assert await broken.run_once() == {"sent": 0, "failed": 0}
        assert await broken.recent_messages("clinic_a") == []

    with_db(postgres_url, scenario)


def test_a_recovered_provider_sends_after_an_earlier_failure(postgres_url) -> None:  # noqa: F811
    async def scenario(pool) -> None:
        await ensure_schema(pool)
        await add(pool, "due", 20)
        assert await service(pool, RecordingSender(fail=True)).run_once() == {"sent": 0, "failed": 1}
        good = RecordingSender()
        assert await service(pool, good).run_once() == {"sent": 1, "failed": 0}

    with_db(postgres_url, scenario)


def test_two_servers_running_at_once_send_one_text(postgres_url) -> None:  # noqa: F811
    async def scenario(pool) -> None:
        await ensure_schema(pool)
        await add(pool, "due", 20)
        sender = RecordingSender()
        results = await asyncio.gather(*(service(pool, sender).run_once() for _ in range(4)))
        assert sum(item["sent"] for item in results) == 1 and len(sender.sent) == 1

    with_db(postgres_url, scenario)


def test_twilio_sender_posts_an_e164_number_with_basic_auth() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"sid": "SM1"})

    sender = TwilioSender("AC123", "secret", "+15005550006", "US", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    asyncio.run(sender.send("(212) 555-0147", "hello"))
    request = seen[0]
    assert str(request.url) == "https://api.twilio.com/2010-04-01/Accounts/AC123/Messages.json"
    assert request.headers["authorization"].startswith("Basic ")
    body = request.content.decode()
    assert "To=%2B12125550147" in body and "From=%2B15005550006" in body and "Body=hello" in body


def test_twilio_errors_surface_so_the_reminder_is_retried() -> None:
    sender = TwilioSender("AC1", "s", "+15005550006", "US", http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(400))))
    try:
        asyncio.run(sender.send("(212) 555-0147", "hello"))
    except httpx.HTTPStatusError:
        return
    raise AssertionError("expected the failure to be raised")


def test_the_default_outbox_sender_sends_nothing_to_anyone() -> None:
    assert asyncio.run(OutboxSender().send("(212) 555-0147", "hello")) is None
    assert OutboxSender.delivery == "queued_for_staff"
