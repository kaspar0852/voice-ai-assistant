from __future__ import annotations

from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth_tokens import issue_token
from app.config import Settings

TEST_JWT_SECRET = "test-only-jwt-secret-0123456789abcdef"

CLINIC_CONFIGURATION: dict[str, Any] = {
    "clinic_name": "Bright Smile Dental Clinic",
    "timezone": "America/New_York",
    "voice_id": "alloy",
}


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "openai_api_key": "test-key",
        "auth_jwt_secret": TEST_JWT_SECRET,
        "identity_service_token": "",
    }
    values.update(overrides)
    return Settings(**values)


def _claims(tenant_id: str, role: str, token_type: str) -> dict[str, Any]:
    return {
        "sub": f"user-{tenant_id}",
        "role": role,
        "tenant_id": tenant_id,
        "tenant_ids": [tenant_id],
        "typ": token_type,
    }


def access_headers(tenant_id: str = "clinic_a", role: str = "clinic_user") -> dict[str, str]:
    token = issue_token(_claims(tenant_id, role, "access"), TEST_JWT_SECRET)
    return {"Authorization": f"Bearer {token}"}


def voice_ws_url(tenant_id: str = "clinic_a", path: str = "/ws/voice") -> str:
    ticket = issue_token(_claims(tenant_id, "clinic_user", "voice_ticket"), TEST_JWT_SECRET, lifetime_seconds=60)
    return f"{path}?ticket={ticket}"


def stub_tenant_admin(app: FastAPI) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=CLINIC_CONFIGURATION)

    app.state.tenant_admin_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


def authed_client(app: FastAPI, tenant_id: str = "clinic_a") -> TestClient:
    stub_tenant_admin(app)
    return TestClient(app, headers=access_headers(tenant_id))
