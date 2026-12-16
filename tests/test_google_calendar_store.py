import asyncio
from datetime import date, datetime, timedelta
import json
import re
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services.calendar_schedule import GoogleCalendarScheduleStore, booking_id_for, event_id_for, _fingerprint
from app.services.google_calendar import CalendarUnavailable, GoogleCalendarClient, load_service_account_info
from app.services.tenant_context import tenant_scope

CALENDAR = "cal@group.calendar.google.com"
ZONE = "America/New_York"


def _next_weekday(offset: int = 3) -> str:
    day = date.today() + timedelta(days=offset)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.isoformat()


class FakeGoogle:
    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.fail_with: int | None = None
        self.calls: list[tuple[str, str]] = []
        self.script: list[tuple[int, dict, str]] = []
        self.sleeps: list[float] = []
        self.lose_first_insert_response = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.calls.append((request.method, path))
        if self.script:
            status, headers, text = self.script.pop(0)
            return httpx.Response(status, headers=headers, text=text)
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"error": "x"})
        assert request.headers["authorization"] == "Bearer tok"
        base = f"/calendar/v3/calendars/{CALENDAR}/events"
        assert path.startswith(base)
        event_id = path[len(base) + 1:]
        if request.method == "POST":
            body = json.loads(request.content)
            if body["id"] in self.events:
                return httpx.Response(409, json={})
            self.events[body["id"]] = {**body, "status": "confirmed"}
            if self.lose_first_insert_response:
                self.lose_first_insert_response = False
                return httpx.Response(503, json={})
            return httpx.Response(200, json=body)
        if request.method == "GET" and event_id:
            event = self.events.get(event_id)
            return httpx.Response(200, json=event) if event else httpx.Response(404, json={})
        if request.method == "PUT":
            assert event_id in self.events
            self.events[event_id] = json.loads(request.content)
            return httpx.Response(200, json=self.events[event_id])
        if request.method == "DELETE":
            event = self.events.get(event_id)
            if event is None or event.get("status") == "cancelled":
                return httpx.Response(410, json={})
            event["status"] = "cancelled"
            return httpx.Response(204)
        params = request.url.params
        lo = datetime.fromisoformat(params["timeMin"])
        hi = datetime.fromisoformat(params["timeMax"])
        wanted = params.get("privateExtendedProperty")
        items = []
        for event in self.confirmed():
            start = datetime.fromisoformat(event["start"]["dateTime"])
            end = datetime.fromisoformat(event["end"]["dateTime"])
            if not (start < hi and end > lo):
                continue
            if wanted:
                key, value = wanted.split("=", 1)
                if event.get("extendedProperties", {}).get("private", {}).get(key) != value:
                    continue
            items.append(event)
        return httpx.Response(200, json={"items": items})

    def confirmed(self) -> list[dict]:
        return [event for event in self.events.values() if event.get("status") != "cancelled"]

    def add_busy(self, day: str, hour: str, minutes: int = 60, summary: str = "Personal") -> None:
        start = datetime.fromisoformat(f"{day}T{hour}:00").replace(tzinfo=ZoneInfo(ZONE))
        self.events[f"busy{len(self.events)}"] = {
            "id": f"busy{len(self.events)}", "summary": summary, "status": "confirmed",
            "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + timedelta(minutes=minutes)).isoformat()},
        }


def _store(fake: FakeGoogle, cache_seconds: float = 0.0, clock=None) -> GoogleCalendarScheduleStore:
    async def tokens() -> str:
        return "tok"

    async def sleep(seconds: float) -> None:
        fake.sleeps.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    extra = {"clock": clock} if clock else {}
    return GoogleCalendarScheduleStore(
        GoogleCalendarClient(CALENDAR, tokens, http, sleep=sleep), ZONE, busy_cache_seconds=cache_seconds, **extra
    )


def run(coro):
    return asyncio.run(coro)


def test_free_busy_and_closed_days_decide_availability() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.add_busy(day, "10:00")
    store = _store(fake)
    open_slot = run(store.check_availability(day, "09:00", "checkup"))
    taken = run(store.check_availability(day, "10:00", "checkup"))
    lunch = run(store.check_availability(day, "12:00", "checkup"))
    assert open_slot["available"] is True and open_slot["alternatives"] == []
    assert taken["available"] is False and "10:00" not in taken["alternatives"] and "09:00" in taken["alternatives"]
    assert lunch["available"] is False and "outside" in lunch["reason"]
    sunday = date.today() + timedelta(days=(6 - date.today().weekday()) % 7 or 7)
    assert "closed on Sundays" in run(store.check_availability(sunday.isoformat(), "09:00", "checkup"))["reason"]


def test_a_longer_personal_event_blocks_every_slot_it_overlaps() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.add_busy(day, "13:30", minutes=90)
    store = _store(fake)
    results = {slot: run(store.check_availability(day, slot, "checkup"))["available"] for slot in ("13:00", "14:00", "15:00", "16:00")}
    assert results == {"13:00": False, "14:00": False, "15:00": True, "16:00": True}


def test_booking_creates_one_private_event_and_replays_safely() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    store = _store(fake)
    args = dict(date=day, time="15:00", service="teeth_cleaning", patient_name="Alex Rivera", patient_phone="555-0199")
    with tenant_scope("clinic_a"):
        first = run(store.book_appointment(**args))
        second = run(store.book_appointment(**args))
    assert first["booked"] is True and first["idempotent_replay"] is False
    assert second["booked"] is True and second["idempotent_replay"] is True and second["booking_id"] == first["booking_id"]
    assert len(fake.confirmed()) == 1
    event = fake.confirmed()[0]
    assert re.fullmatch(r"[a-v0-9]{5,}", event["id"])
    assert event["summary"] == "Cleaning - Alex R."
    assert event["extendedProperties"]["private"]["booking_id"] == first["booking_id"]
    assert event["start"]["dateTime"].startswith(f"{day}T15:00:00")


def test_a_taken_slot_is_refused_with_alternatives() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.add_busy(day, "15:00")
    with tenant_scope("clinic_a"):
        result = run(_store(fake).book_appointment(day, "15:00", "checkup", "Sam Lee", "5550100"))
    assert result["booked"] is False and "15:00" not in result["alternatives"]
    assert len(fake.events) == 1


def test_cancel_needs_matching_phone_and_tenant() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    store = _store(fake)
    with tenant_scope("clinic_a"):
        booked = run(store.book_appointment(day, "11:00", "whitening", "Jo Park", "5550123"))
        wrong_phone = run(store.cancel_appointment(booked["booking_id"], "5559999"))
    with tenant_scope("clinic_b"):
        other_clinic = run(store.cancel_appointment(booked["booking_id"], "5550123"))
    assert wrong_phone["cancelled"] is False and "Phone number" in wrong_phone["error"]
    assert other_clinic["cancelled"] is False and len(fake.events) == 1
    with tenant_scope("clinic_a"):
        done = run(store.cancel_appointment(booked["booking_id"], "(555) 0123"))
    assert done["cancelled"] is True and done["time"] == "11:00" and done["service"] == "whitening"
    assert fake.confirmed() == []


@pytest.mark.parametrize("status", [500, 503, 429, 403])
def test_google_trouble_becomes_calendar_unavailable(status: int) -> None:
    fake = FakeGoogle()
    fake.fail_with = status
    with pytest.raises(CalendarUnavailable):
        run(_store(fake).check_availability(_next_weekday(), "09:00", "checkup"))


def test_event_and_booking_ids_are_stable_and_valid() -> None:
    digest = _fingerprint("clinic_a", "2030-01-07", "10:00", "checkup", "(555) 0100")
    assert digest == _fingerprint("clinic_a", "2030-01-07", "10:00", "checkup", "5550100")
    assert digest != _fingerprint("clinic_b", "2030-01-07", "10:00", "checkup", "5550100")
    assert re.fullmatch(r"[a-v0-9]{24}", event_id_for(digest))
    assert re.fullmatch(r"BSD-[0-9A-F]{8}", booking_id_for(digest))


def test_credentials_load_from_file_or_inline_json(tmp_path) -> None:
    import base64

    info = {"client_email": "a@b.iam.gserviceaccount.com", "private_key": "k"}
    path = tmp_path / "key.json"
    path.write_text(json.dumps(info))
    assert load_service_account_info(str(path)) == info
    assert load_service_account_info(raw_json=json.dumps(info)) == info
    assert load_service_account_info(raw_json=base64.b64encode(json.dumps(info).encode()).decode()) == info
    with pytest.raises(CalendarUnavailable):
        load_service_account_info()


def test_individual_env_fields_build_the_service_account_info() -> None:
    from app.services.google_calendar import credentials_info, service_account_info_from_fields
    from auth_helpers import make_settings

    cfg = make_settings(
        google_sa_type="service_account", google_project_id="proj", google_client_email="a@proj.iam.gserviceaccount.com",
        google_private_key="-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----\\n",
        google_client_id="123", google_private_key_id="kid",
        google_universe_domain="", google_token_uri="", google_auth_provider_cert_url="", google_client_cert_url="",
    )
    info = service_account_info_from_fields(cfg)
    assert info["private_key"] == "-----BEGIN PRIVATE KEY-----\nABC\n-----END PRIVATE KEY-----\n"
    assert info["type"] == "service_account" and info["token_uri"].startswith("https://")
    assert info["project_id"] == "proj" and "universe_domain" not in info
    assert credentials_info(cfg) == info
    assert service_account_info_from_fields(make_settings(google_private_key="", google_client_email="")) is None


def test_env_file_names_from_the_google_key_are_read(tmp_path, monkeypatch) -> None:
    from app.config import Settings

    env = tmp_path / ".env"
    env.write_text('TYPE=service_account\nproject_id=proj\nclient_email=a@b.com\nprivate_key="-----BEGIN PRIVATE KEY-----\\nABC\\n-----END PRIVATE KEY-----\\n"\n')
    for name in ("TYPE", "project_id", "client_email", "private_key"):
        monkeypatch.delenv(name, raising=False)
    cfg = Settings(_env_file=str(env))
    assert cfg.google_sa_type == "service_account" and cfg.google_project_id == "proj"
    assert cfg.google_client_email == "a@b.com"
    assert "\n" in cfg.google_private_key and "ABC" in cfg.google_private_key


def test_two_callers_racing_for_the_same_slot_get_exactly_one_booking() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    store = _store(fake)

    async def caller(name: str, phone: str) -> dict:
        with tenant_scope("clinic_a"):
            return await store.book_appointment(day, "10:00", "checkup", name, phone)

    async def race() -> list[dict]:
        return await asyncio.gather(caller("Ann Lee", "5550001"), caller("Bo Chan", "5550002"))

    results = run(race())
    assert sorted(r["booked"] for r in results) == [False, True]
    loser = next(r for r in results if not r["booked"])
    assert "10:00" not in loser["alternatives"]
    assert len(fake.events) == 1


def test_the_same_caller_retrying_never_creates_a_second_event() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    store = _store(fake)

    async def retry() -> list[dict]:
        with tenant_scope("clinic_a"):
            return await asyncio.gather(*(store.book_appointment(day, "10:00", "checkup", "Ann Lee", "5550001") for _ in range(3)))

    results = run(retry())
    assert all(r["booked"] for r in results) and len(fake.events) == 1
    assert len({r["booking_id"] for r in results}) == 1


def test_a_brief_google_hiccup_is_retried_and_the_caller_never_notices() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.script = [(503, {}, ""), (500, {}, "")]
    result = run(_store(fake).check_availability(day, "09:00", "checkup"))
    assert result["available"] is True
    assert fake.sleeps == [0.3, 0.6]


def test_retry_after_is_honoured_but_capped() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.script = [(429, {"retry-after": "1"}, ""), (429, {"retry-after": "30"}, "")]
    run(_store(fake).check_availability(day, "09:00", "checkup"))
    assert fake.sleeps == [1.0, 2.0]


def test_rate_limit_403_is_retried_but_a_permission_403_is_not() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.script = [(403, {}, '{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}')]
    assert run(_store(fake).check_availability(day, "09:00", "checkup"))["available"] is True
    denied = FakeGoogle()
    denied.script = [(403, {}, '{"error":{"errors":[{"reason":"forbidden"}]}}')]
    with pytest.raises(CalendarUnavailable):
        run(_store(denied).check_availability(day, "09:00", "checkup"))
    assert len(denied.calls) == 1 and denied.sleeps == []


def test_retries_stop_after_three_attempts() -> None:
    fake = FakeGoogle()
    fake.script = [(503, {}, "")] * 5
    with pytest.raises(CalendarUnavailable, match="3 attempts"):
        run(_store(fake).check_availability(_next_weekday(), "09:00", "checkup"))
    assert len(fake.calls) == 3 and len(fake.sleeps) == 2


def test_a_lost_insert_response_is_recovered_without_a_duplicate_event() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.lose_first_insert_response = True
    with tenant_scope("clinic_a"):
        result = run(_store(fake).book_appointment(day, "14:00", "checkup", "Ann Lee", "5550001"))
    assert result["booked"] is True and result["idempotent_replay"] is True
    assert len(fake.events) == 1


def test_availability_is_cached_briefly_but_booking_always_rereads_and_clears_it() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    now = [100.0]
    store = _store(fake, cache_seconds=8.0, clock=lambda: now[0])
    lists = lambda: sum(1 for method, path in fake.calls if method == "GET" and path.endswith("/events"))
    run(store.check_availability(day, "09:00", "checkup"))
    run(store.check_availability(day, "10:00", "checkup"))
    assert lists() == 1
    now[0] += 9
    run(store.check_availability(day, "09:00", "checkup"))
    assert lists() == 2
    with tenant_scope("clinic_a"):
        run(store.book_appointment(day, "09:00", "checkup", "Ann Lee", "5550001"))
    assert run(store.check_availability(day, "09:00", "checkup"))["available"] is False
    fake.add_busy(day, "11:00")
    assert run(store.check_availability(day, "11:00", "checkup"))["available"] is True
    with tenant_scope("clinic_b"):
        taken = run(store.book_appointment(day, "11:00", "checkup", "Bo Chan", "5550002"))
    assert taken["booked"] is False


def test_rebooking_after_a_cancel_restores_the_event_instead_of_silently_failing() -> None:
    fake, day = FakeGoogle(), _next_weekday()
    store = _store(fake)
    args = dict(date=day, time="10:00", service="checkup", patient_name="Smoke Test", patient_phone="5550000")
    with tenant_scope("clinic_a"):
        first = run(store.book_appointment(**args))
        run(store.cancel_appointment(first["booking_id"], "5550000"))
        assert fake.confirmed() == []
        again = run(store.book_appointment(**args))
        assert again["booked"] is True and again["idempotent_replay"] is False and again["booking_id"] == first["booking_id"]
        assert len(fake.confirmed()) == 1
        assert run(store.check_availability(day, "10:00", "checkup"))["available"] is False
        cancelled_again = run(store.cancel_appointment(first["booking_id"], "5550000"))
    assert cancelled_again["cancelled"] is True and fake.confirmed() == []
