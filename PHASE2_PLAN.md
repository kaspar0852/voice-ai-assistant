# Phase 2 plan: each clinic sets its own hours and services

Written 2026-12-16. Plan only; no code has been changed.

## The problem

Every clinic gets the same week: Monday to Saturday, hourly slots from 9 to 4 with lunch off, and four fixed services.

Example: Christmas is Friday, December 25. The knowledge base says the clinic is closed on major federal holidays, but the booking code only knows about Sundays. A patient asking for 10 AM that day would be offered it and could book it.

## Done means

- A clinic admin sets weekly hours, breaks, closed dates, appointment length, and services with prices.
- Chat, both voice paths, the Workspace and Google Calendar all follow those settings.
- A clinic that changes nothing behaves as it does today.
- A "Test the assistant" box answers with the saved settings and books nothing.

## Choices I made (change any before we start)

| Choice | Proposed | Why |
|---|---|---|
| Appointment length | One length per clinic (30, 45 or 60 min) | Per-service lengths and several dentist chairs are a much bigger change to double-booking protection |
| Holidays | Admin adds dates by hand | No country holiday list to get wrong |
| Prices | Free text, such as "$180 to $260" | Fillings are a range today |
| Who edits | Clinic admin only | Same as the other clinic settings |
| Existing bookings outside new hours | Keep them and list them for staff | Never cancel a patient automatically |
| Test box | Text only | Cheap, and no microphone setup |

## Problems found while reading the code

These shape the plan. The first three exist today.

1. **The assistant is told two different things.** The prompt says the last appointment starts at 4:30 and its examples offer half past the hour. The booking code only allows on-the-hour times, the last at 4:00.
2. **Calendar and reminders ignore the clinic.** Both use one global time zone, and reminders use one global clinic name.
3. **Holidays are not enforced.** See the Christmas example.
4. **Rescheduling could lose an appointment.** It cancels the old time, books the new one, and re-books the old one if that fails. If the old time is no longer within the new hours, the re-booking would be refused. The restore must skip the hours check.
5. **Changing appointment length can double-book.** Protection is "one booking per start time". A 60-minute booking at 10:00 would not block a new 10:30 slot. Each booking needs its length saved, and the check must look for overlap.
6. **Prices and hours are written in the shared knowledge file.** Editing them on screen would leave the old values for the assistant to quote.

## Steps

Each step ends with all tests passing.

### 0. Safety first
The folder is not a git repository, so there is no undo. Run `git init` and commit, after checking that `.gitignore` covers `.env` and any key file. Start Docker and run the full tests. Last results: 219 passed and 17 skipped without Docker (today), 236 passed with it (from the handoff).

### 1. One place for the clinic's rules
- New `app/services/clinic_profile.py`: the settings, their defaults (today's values), and pure functions for "is this date open" and "which times exist on this date".
- A provider that returns the profile by tenant ID with a short cache, so tool calls and the confirmation step can reach it from any path.
- If settings cannot be loaded, do not book on guessed hours. Offer a callback.
- Tests: closed day, holiday, lunch break, half-hour slots, last slot fits before closing.

### 2. Save and serve the settings
- `db/tenant_admin_schema.sql`: one `schedule_config` JSONB column on `tenants`, plus `ADD COLUMN IF NOT EXISTS` for existing databases.
- `tenant_admin_service/main.py`: validate it (no overlapping ranges, at least one service, unique service IDs) and allow clinic admins to update it.
- Saving returns the future bookings that now fall outside the hours.

### 3. Make booking obey them
- `appointment_tools.py`, `calendar_schedule.py`, `hybrid_schedule.py`: replace the fixed slot list and Sunday checks with the profile.
- Add `duration_minutes` to `appointments` (default 60). Check overlap while holding a lock on that clinic and day.
- Fix the reschedule restore (problem 4).
- Use the clinic's own time zone and name in calendar events and reminders.
- Tests: the holiday, a length change with existing bookings, two callers racing for overlapping times, reschedule rollback. Real Postgres for the database ones.

### 4. Make the assistant know them
- Build the hours and services text in the prompt from the profile (`agent.py`, `live_prompts.py`, `definitions.py`).
- Tool service lists and validation become per clinic (`definitions.py`, `registry.py`). A removed service keeps its name on old bookings.
- Leave the pricing and hours sections out of what gets indexed and preloaded from the knowledge file, and confirm old copies are removed from Postgres.
- Include a settings version in the answer cache key, so an old price is not replayed.

### 5. Settings screen
- New "Hours and services" section in clinic settings: weekly grid, breaks, closed dates, appointment length, services table.
- Show the affected bookings after saving.
- The Workspace reads service names from the settings instead of its fixed list.

### 6. Test box
- Ask a question, see the reply and which times it would offer.
- Booking, cancelling, rescheduling and callbacks are simulated. Nothing is written to the database, the calendar or call history.
- Test that all four write tools leave no trace.

### 7. Check the whole thing
- Full tests with Docker, `npm run build`, rebuild the containers.
- One or two paid text turns at most.
- You test in the browser: set December 25 as closed, save, ask for it in the test box, then by voice.

## Not included
Separate Google calendar per clinic, separate knowledge base per clinic (insurance, parking and address stay shared), per-service lengths, several chairs, automatic holiday lists.

Until calendars are separate, one clinic's events still block another clinic's times, so use one real clinic with the shared calendar.

## Order and risk
Steps 1 to 4 carry the risk, because they touch how bookings are made. Steps 5 and 6 are mostly screen work. If you want to stop early, stop after step 4: the rules work and can be set through the API.
