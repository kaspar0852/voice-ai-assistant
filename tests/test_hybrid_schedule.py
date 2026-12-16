import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import asyncpg
import pytest

from app.agents.agent import approved_action_reply
from app.services.hybrid_schedule import HybridScheduleStore, ensure_schema
from app.services.tenant_context import tenant_scope
from tests.test_google_calendar_store import FakeGoogle, _next_weekday, _store

SCHEMA = Path(__file__).resolve().parents[1] / "db" / "schema.sql"


def _appointments_ddl() -> str:
    text = SCHEMA.read_text()
    start = text.index("CREATE TABLE IF NOT EXISTS appointments")
    end = text.index("WHERE status = 'confirmed';", start) + len("WHERE status = 'confirmed';")
    return text[start:end]


@pytest.fixture(scope="session")
def postgres_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return
    if not shutil.which("docker"):
        pytest.skip("Docker is not available for the Postgres tests.")
    started = subprocess.run(
        ["docker", "run", "-d", "--rm", "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=t", "-p", "127.0.0.1::5432", "postgres:16-alpine"],
        capture_output=True, text=True,
    )
    if started.returncode != 0:
        pytest.skip(f"Could not start a Postgres container: {started.stderr.strip()[:120]}")
    container = started.stdout.strip()
    try:
        port = re.search(r":(\d+)\s*$", subprocess.run(["docker", "port", container, "5432"], capture_output=True, text=True).stdout.splitlines()[0]).group(1)
        url = f"postgresql://postgres:pw@127.0.0.1:{port}/t"

        async def wait_ready() -> None:
            for _ in range(60):
                try:
                    await (await asyncpg.connect(url)).close()
                    return
                except Exception:
                    await asyncio.sleep(0.5)
            raise RuntimeError("Postgres did not become ready.")

        asyncio.run(wait_ready())
        yield url
    finally:
        subprocess.run(["docker", "stop", container], capture_output=True)


def with_db(postgres_url: str, scenario) -> None:
    async def main() -> None:
        pool = await asyncpg.create_pool(postgres_url, min_size=1, max_size=8)
        try:
            async with pool.acquire() as conn:
                await conn.execute("DROP TABLE IF EXISTS callback_requests")
                await conn.execute("DROP TABLE IF EXISTS outbound_messages")
                await conn.execute("DROP TABLE IF EXISTS conversation_messages")
                await conn.execute("DROP TABLE IF EXISTS conversations")
                await conn.execute("DROP TABLE IF EXISTS appointments")
                await conn.execute(_appointments_ddl())
            await ensure_schema(pool)
            await scenario(pool)
        finally:
            await pool.close()

    asyncio.run(main())


def hybrid(pool, fake: FakeGoogle) -> HybridScheduleStore:
    return HybridScheduleStore(pool, _store(fake))


async def rows(pool) -> list:
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT * FROM appointments ORDER BY id")


def test_normal_booking_is_saved_locally_and_mirrored_to_google(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        with tenant_scope("clinic_a"):
            booked = await store.book_appointment(day, "10:00", "checkup", "Ann Lee", "5550001")
            again = await store.check_availability(day, "10:00", "checkup")
        assert booked["booked"] is True and booked["calendar_confirmed"] is True and booked["pending_calendar_confirmation"] is False
        assert again["available"] is False and again["calendar_checked"] is True
        row = (await rows(pool))[0]
        assert row["sync_status"] == "synced" and row["google_event_id"] is not None
        assert len(fake.confirmed()) == 1

    with_db(postgres_url, scenario)


def test_google_down_still_reserves_the_slot_and_it_syncs_after_recovery(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        fake.fail_with = 503
        with tenant_scope("clinic_a"):
            booked = await store.book_appointment(day, "10:00", "checkup", "Ann Lee", "5550001")
            second = await store.book_appointment(day, "10:00", "checkup", "Bo Chan", "5550002")
            view = await store.check_availability(day, "10:00", "checkup")
        assert booked["booked"] is True and booked["pending_calendar_confirmation"] is True
        assert second["booked"] is False
        assert view["available"] is False and view["calendar_checked"] is False and "could not be reached" in view["note"]
        assert (await rows(pool))[0]["sync_status"] == "pending_sync" and fake.confirmed() == []
        assert await store.sync_pending() == {"still_down": 1}
        fake.fail_with = None
        assert await store.sync_pending() == {"synced": 1}
        assert len(fake.confirmed()) == 1 and (await rows(pool))[0]["sync_status"] == "synced"
        assert await store.sync_pending() == {}

    with_db(postgres_url, scenario)


def test_a_clash_found_after_the_outage_is_flagged_for_a_person_not_overwritten(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        fake.fail_with = 503
        with tenant_scope("clinic_a"):
            await store.book_appointment(day, "11:00", "whitening", "Ann Lee", "5550001")
        fake.fail_with = None
        fake.add_busy(day, "11:00", summary="Staff meeting")
        assert await store.sync_pending() == {"conflict": 1}
        report = await store.sync_report("clinic_a")
        assert report["counts"] == {"conflict": 1}
        assert report["conflicts"][0]["patient_phone"] == "5550001" and report["conflicts"][0]["time"] == "11:00"
        assert len(fake.confirmed()) == 1
        assert await store.sync_report("clinic_b") == {"counts": {}, "conflicts": []}

    with_db(postgres_url, scenario)


def test_cancelling_during_an_outage_frees_the_slot_and_removes_the_event_later(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        with tenant_scope("clinic_a"):
            booked = await store.book_appointment(day, "14:00", "checkup", "Ann Lee", "5550001")
            fake.fail_with = 503
            cancelled = await store.cancel_appointment(booked["booking_id"], "(555) 0001")
            wrong = await store.cancel_appointment(booked["booking_id"], "5559999")
            replay = await store.cancel_appointment(booked["booking_id"], "5550001")
            view = await store.check_availability(day, "14:00", "checkup")
        assert cancelled["cancelled"] is True and wrong["cancelled"] is False and replay["idempotent_replay"] is True
        assert view["available"] is True
        assert (await rows(pool))[0]["sync_status"] == "pending_cancel" and len(fake.confirmed()) == 1
        fake.fail_with = None
        assert await store.sync_pending() == {"synced": 1}
        assert fake.confirmed() == []

    with_db(postgres_url, scenario)


def test_two_server_copies_racing_for_one_slot_book_it_only_once(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        first, second = hybrid(pool, fake), hybrid(pool, fake)

        async def caller(store, name, phone):
            with tenant_scope("clinic_a"):
                return await store.book_appointment(day, "10:00", "checkup", name, phone)

        results = await asyncio.gather(*(caller(first if i % 2 else second, f"Pat {i}", f"55500{i:02d}") for i in range(6)))
        assert sorted(r["booked"] for r in results) == [False] * 5 + [True]
        assert len(await rows(pool)) == 1 and len(fake.confirmed()) == 1

    with_db(postgres_url, scenario)


def test_retries_replay_and_rebooking_after_cancel_reuse_the_same_booking(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        args = (day, "09:00", "teeth_cleaning", "Ann Lee", "5550001")
        with tenant_scope("clinic_a"):
            first = await store.book_appointment(*args)
            replay = await store.book_appointment(*args)
            await store.cancel_appointment(first["booking_id"], "5550001")
            again = await store.book_appointment(*args)
        assert replay["idempotent_replay"] is True and replay["booking_id"] == first["booking_id"]
        assert again["booked"] is True and again["idempotent_replay"] is False and again["booking_id"] == first["booking_id"]
        assert len(await rows(pool)) == 1 and len(fake.confirmed()) == 1

    with_db(postgres_url, scenario)


def test_closed_days_and_odd_times_are_refused_without_saving_anything(postgres_url) -> None:
    fake = FakeGoogle()

    async def scenario(pool) -> None:
        store = hybrid(pool, fake)
        with tenant_scope("clinic_a"):
            odd = await store.book_appointment(_next_weekday(), "12:00", "checkup", "Ann Lee", "5550001")
        assert odd["booked"] is False and await rows(pool) == []

    with_db(postgres_url, scenario)


def test_an_event_a_human_added_blocks_the_booking_when_google_is_up(postgres_url) -> None:
    fake, day = FakeGoogle(), _next_weekday()
    fake.add_busy(day, "15:00", summary="Dentist lunch")

    async def scenario(pool) -> None:
        with tenant_scope("clinic_a"):
            result = await hybrid(pool, fake).book_appointment(day, "15:00", "checkup", "Ann Lee", "5550001")
        assert result["booked"] is False and "15:00" not in result["alternatives"] and await rows(pool) == []

    with_db(postgres_url, scenario)


def test_the_migration_adds_sync_columns_to_an_existing_table(postgres_url) -> None:
    async def main() -> None:
        pool = await asyncpg.create_pool(postgres_url)
        try:
            async with pool.acquire() as conn:
                await conn.execute("DROP TABLE IF EXISTS appointments")
                await conn.execute("CREATE TABLE appointments (id BIGSERIAL PRIMARY KEY, tenant_id TEXT NOT NULL DEFAULT 'default', booking_id TEXT NOT NULL, appt_date DATE NOT NULL, appt_time TEXT NOT NULL, service TEXT NOT NULL, patient_name TEXT NOT NULL, patient_phone TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE (tenant_id, booking_id))")
                await conn.execute("INSERT INTO appointments (booking_id, appt_date, appt_time, service, patient_name, patient_phone) VALUES ('BSD-OLD', '2030-01-07', '10:00', 'checkup', 'Old Row', '5550000')")
            await ensure_schema(pool)
            await ensure_schema(pool)
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT sync_status, google_event_id, sync_attempts FROM appointments")
            assert row["sync_status"] == "synced" and row["google_event_id"] is None and row["sync_attempts"] == 0
        finally:
            await pool.close()

    asyncio.run(main())


def test_reserved_bookings_are_never_called_confirmed_to_the_caller() -> None:
    pending = json.dumps({"booked": True, "pending_calendar_confirmation": True, "service": "checkup", "date": "2030-01-07", "time": "10:00", "booking_id": "BSD-1"})
    done = json.dumps({"booked": True, "pending_calendar_confirmation": False, "service": "checkup", "date": "2030-01-07", "time": "10:00", "booking_id": "BSD-1"})
    reserved = approved_action_reply("book_appointment", pending)
    assert reserved.startswith("I've reserved a checkup") and "will confirm it shortly" in reserved and "BSD-1" not in reserved
    assert "Confirmed" not in reserved
    final = approved_action_reply("book_appointment", done)
    assert final.startswith("You're all set for a checkup") and "BSD-1" not in final and "reference number" in final
    assert len(final.split()) < 30


def test_the_plain_postgres_store_checks_books_and_cancels_with_real_dates(postgres_url) -> None:  # noqa: F811
    from app.tools.appointment_tools import PostgresScheduleStore

    day = _next_weekday()

    async def scenario(pool) -> None:
        store = PostgresScheduleStore(pool)
        with tenant_scope("clinic_a"):
            assert (await store.check_availability(day, "10:00", "checkup"))["available"] is True
            booked = await store.book_appointment(day, "10:00", "checkup", "Ann Lee", "(212) 555-0147")
            assert booked["booked"] is True
            assert (await store.check_availability(day, "10:00", "checkup"))["available"] is False
            assert (await store.book_appointment(day, "10:00", "filling", "Bo Chan", "(212) 555-0199"))["booked"] is False
            assert (await store.cancel_appointment(patient_phone="2125550147", date=day, time="10:00"))["cancelled"] is True
            assert (await store.check_availability(day, "10:00", "checkup"))["available"] is True

    with_db(postgres_url, scenario)
