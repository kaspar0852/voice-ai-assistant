from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, Awaitable, Callable

import httpx

API_ROOT = "https://www.googleapis.com/calendar/v3/calendars"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
TOKEN_REFRESH_MARGIN_SECONDS = 120
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 0.3
RETRY_MAX_WAIT_SECONDS = 2.0
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded")


class CalendarUnavailable(RuntimeError):
    pass


FIELD_MAP = {
    "type": "google_sa_type",
    "project_id": "google_project_id",
    "private_key_id": "google_private_key_id",
    "private_key": "google_private_key",
    "client_email": "google_client_email",
    "client_id": "google_client_id",
    "token_uri": "google_token_uri",
    "auth_provider_x509_cert_url": "google_auth_provider_cert_url",
    "client_x509_cert_url": "google_client_cert_url",
    "universe_domain": "google_universe_domain",
}


def service_account_info_from_fields(settings: Any) -> dict[str, Any] | None:
    info = {key: getattr(settings, attr, "") for key, attr in FIELD_MAP.items()}
    info = {key: value for key, value in info.items() if value}
    if "private_key" not in info or "client_email" not in info:
        return None
    info["private_key"] = info["private_key"].replace("\\n", "\n")
    info.setdefault("type", "service_account")
    info.setdefault("token_uri", "https://oauth2.googleapis.com/token")
    return info


def credentials_info(settings: Any) -> dict[str, Any]:
    return service_account_info_from_fields(settings) or load_service_account_info(
        settings.google_service_account_file, settings.google_service_account_json
    )


def load_service_account_info(file_path: str = "", raw_json: str = "") -> dict[str, Any]:
    if raw_json.strip():
        text = raw_json.strip()
        if not text.startswith("{"):
            text = base64.b64decode(text).decode("utf-8")
        return json.loads(text)
    if file_path:
        with open(file_path, encoding="utf-8") as handle:
            return json.load(handle)
    raise CalendarUnavailable("No Google service account credentials are configured.")


class ServiceAccountTokens:
    def __init__(self, info: dict[str, Any]) -> None:
        from google.oauth2 import service_account

        self._credentials = service_account.Credentials.from_service_account_info(info, scopes=[CALENDAR_SCOPE])
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        async with self._lock:
            expiry = self._credentials.expiry
            fresh = self._credentials.token and expiry is not None and (expiry.timestamp() - time.time()) > TOKEN_REFRESH_MARGIN_SECONDS
            if not fresh:
                from google.auth.transport.requests import Request

                try:
                    await asyncio.to_thread(self._credentials.refresh, Request())
                except Exception as exc:
                    raise CalendarUnavailable(f"Google sign-in failed ({type(exc).__name__}).") from exc
            return str(self._credentials.token)


class GoogleCalendarClient:
    def __init__(
        self,
        calendar_id: str,
        tokens: Callable[[], Awaitable[str]],
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._calendar_id = calendar_id
        self._tokens = tokens
        self._http = http or httpx.AsyncClient(timeout=8.0)
        self._sleep = sleep

    def _url(self, suffix: str = "") -> str:
        return f"{API_ROOT}/{self._calendar_id}/events{suffix}"

    @staticmethod
    def _is_retryable(response: httpx.Response) -> bool:
        if response.status_code in RETRYABLE_STATUS:
            return True
        return response.status_code == 403 and any(reason in response.text for reason in RATE_LIMIT_REASONS)

    def _wait_for(self, attempt: int, response: httpx.Response | None) -> float:
        header = response.headers.get("retry-after", "") if response is not None else ""
        wait = float(header) if header.replace(".", "", 1).isdigit() else RETRY_BASE_SECONDS * (2 ** attempt)
        return min(wait, RETRY_MAX_WAIT_SECONDS)

    async def _request(self, method: str, url: str, ok: tuple[int, ...], **kwargs: Any) -> httpx.Response:
        last_problem = "unknown"
        for attempt in range(MAX_ATTEMPTS):
            response: httpx.Response | None = None
            try:
                token = await self._tokens()
                response = await self._http.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            except CalendarUnavailable:
                raise
            except httpx.HTTPError as exc:
                last_problem = f"request failed ({type(exc).__name__})"
            else:
                if response.status_code in ok:
                    return response
                last_problem = f"returned {response.status_code}"
                if not self._is_retryable(response):
                    raise CalendarUnavailable(f"Calendar {last_problem}.")
            if attempt < MAX_ATTEMPTS - 1:
                await self._sleep(self._wait_for(attempt, response))
        raise CalendarUnavailable(f"Calendar {last_problem} after {MAX_ATTEMPTS} attempts.")

    async def list_events(self, time_min: str, time_max: str, private_property: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeMin": time_min, "timeMax": time_max, "singleEvents": "true", "orderBy": "startTime", "maxResults": 250}
        if private_property:
            params["privateExtendedProperty"] = private_property
        response = await self._request("GET", self._url(), (200,), params=params)
        return list(response.json().get("items", []))

    async def insert_event(self, body: dict[str, Any]) -> bool:
        response = await self._request("POST", self._url(), (200, 409), json=body)
        return response.status_code == 200

    async def get_event(self, event_id: str, include_cancelled: bool = False) -> dict[str, Any] | None:
        response = await self._request("GET", self._url(f"/{event_id}"), (200, 404, 410))
        if response.status_code != 200:
            return None
        event = response.json()
        if event.get("status") == "cancelled" and not include_cancelled:
            return None
        return event

    async def restore_event(self, event_id: str, body: dict[str, Any]) -> None:
        await self._request("PUT", self._url(f"/{event_id}"), (200,), json={**body, "status": "confirmed"})

    async def delete_event(self, event_id: str) -> bool:
        response = await self._request("DELETE", self._url(f"/{event_id}"), (200, 204, 404, 410))
        return response.status_code in (200, 204)
