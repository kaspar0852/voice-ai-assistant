from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, AsyncIterator
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from app.auth_tokens import decode_token
from app.services.clinic_profile import ScheduleConfig

DATABASE_URL = os.getenv("DATABASE_URL", "")
JWT_SECRET = os.getenv("AUTH_JWT_SECRET", "")
SERVICE_TOKEN = os.getenv("IDENTITY_SERVICE_TOKEN", "")
IDENTITY_URL = os.getenv("IDENTITY_SERVICE_URL", "http://identity:8001")
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
LOGO_DIR = Path(os.getenv("LOGO_DIR", "/var/lib/afd/logos"))
PALETTES = {"ocean", "sage", "rose", "slate"}
VOICES = {"alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse", "marin", "cedar"}
_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")


class TenantCreate(BaseModel):
    clinic_name: str = Field(min_length=2, max_length=120)
    tenant_id: str | None = Field(default=None, max_length=80)
    timezone: str = "America/New_York"
    palette: str = "ocean"
    voice_id: str = "alloy"


class TenantUpdate(BaseModel):
    clinic_name: str | None = Field(default=None, min_length=2, max_length=120)
    timezone: str | None = None
    palette: str | None = None
    voice_id: str | None = None
    is_active: bool | None = None
    schedule_config: ScheduleConfig | None = None


class ClinicUserCreate(BaseModel):
    email: str
    full_name: str = Field(min_length=2, max_length=120)
    password: str = Field(min_length=12, max_length=256)
    role: str = "clinic_admin"


def _tenant_json(row: Any, request: Request) -> dict[str, Any]:
    logo_url = f"{request.base_url}assets/logos/{row['logo_path']}" if row["logo_path"] else None
    return {
        "tenant_id": row["tenant_id"], "clinic_name": row["clinic_name"],
        "timezone": row["timezone"], "palette": row["palette"], "voice_id": row["voice_id"],
        "logo_url": logo_url, "is_active": row["is_active"],
        "schedule_config": json.loads(row["schedule_config"]) if row["schedule_config"] else None,
        "created_at": row["created_at"].isoformat(), "updated_at": row["updated_at"].isoformat(),
    }


def _column_values(body: TenantUpdate, exclude: set[str] | None = None) -> dict[str, Any]:
    values = body.model_dump(mode="json", exclude_unset=True, exclude=exclude)
    if values.get("schedule_config") is not None:
        values["schedule_config"] = json.dumps(values["schedule_config"])
    return values


def _validate_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError:
        raise HTTPException(status_code=422, detail="Unknown IANA time zone.")
    return value


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        import asyncpg
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL is required by tenant-admin-service.")
        if len(JWT_SECRET) < 32 or not SERVICE_TOKEN:
            raise RuntimeError("AUTH_JWT_SECRET and IDENTITY_SERVICE_TOKEN must be configured.")
        app.state.pool = await asyncpg.create_pool(DATABASE_URL)
        await app.state.pool.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS schedule_config JSONB")
        app.state.http = httpx.AsyncClient(timeout=10)
        LOGO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            yield
        finally:
            await app.state.http.aclose()
            await app.state.pool.close()

    app = FastAPI(title="AI Front Desk Tenant Administration", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=[FRONTEND_ORIGIN], allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH"], allow_headers=["Authorization", "Content-Type"],
    )

    async def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        try:
            claims = decode_token(authorization[7:].strip(), JWT_SECRET, expected_type="access")
        except (ValueError, KeyError):
            raise HTTPException(status_code=401, detail="Your session expired. Sign in again.")
        return claims

    def require_system_admin(user: dict[str, Any]) -> None:
        if user.get("role") != "system_admin":
            raise HTTPException(status_code=403, detail="System administrator access required.")

    def clinic_tenant(user: dict[str, Any]) -> str:
        if user.get("role") not in {"clinic_admin", "clinic_user"} or not user.get("tenant_id"):
            raise HTTPException(status_code=403, detail="Clinic account access required.")
        return user["tenant_id"]

    async def fetch_tenant(request: Request, tenant_id: str) -> Any:
        row = await request.app.state.pool.fetchrow("SELECT * FROM tenants WHERE tenant_id=$1", tenant_id)
        if not row or not row["is_active"]:
            raise HTTPException(status_code=404, detail="Clinic not found or inactive.")
        return row

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "tenant-admin"}

    @app.get("/public/tenants/{tenant_id}")
    async def public_tenant(tenant_id: str, request: Request) -> dict[str, Any]:
        row = await fetch_tenant(request, tenant_id)
        return _tenant_json(row, request)

    @app.get("/admin/tenants")
    async def list_tenants(request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        rows = await request.app.state.pool.fetch("SELECT * FROM tenants ORDER BY created_at DESC")
        return {"tenants": [_tenant_json(r, request) for r in rows]}

    @app.post("/admin/tenants", status_code=201)
    async def create_tenant(body: TenantCreate, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        if body.palette not in PALETTES or body.voice_id not in VOICES:
            raise HTTPException(status_code=422, detail="Choose a supported palette and voice.")
        timezone_value = _validate_timezone(body.timezone)
        tenant_id = body.tenant_id or re.sub(r"[^a-z0-9]+", "-", body.clinic_name.lower()).strip("-")
        if not _SLUG_RE.fullmatch(tenant_id):
            raise HTTPException(status_code=422, detail="Tenant ID must be a lowercase slug.")
        try:
            row = await request.app.state.pool.fetchrow(
                """INSERT INTO tenants(tenant_id,clinic_name,timezone,palette,voice_id)
                   VALUES($1,$2,$3,$4,$5) RETURNING *""",
                tenant_id, body.clinic_name.strip(), timezone_value, body.palette, body.voice_id,
            )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise HTTPException(status_code=409, detail="That tenant ID is already in use.")
            raise
        return _tenant_json(row, request)

    @app.patch("/admin/tenants/{tenant_id}")
    async def update_tenant(tenant_id: str, body: TenantUpdate, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        values = _column_values(body)
        if not values:
            raise HTTPException(status_code=400, detail="Provide at least one setting to update.")
        if values.get("palette") and values["palette"] not in PALETTES:
            raise HTTPException(status_code=422, detail="Unsupported palette.")
        if values.get("voice_id") and values["voice_id"] not in VOICES:
            raise HTTPException(status_code=422, detail="Unsupported voice.")
        if values.get("timezone"):
            values["timezone"] = _validate_timezone(values["timezone"])
        previous_active = await request.app.state.pool.fetchval(
            "SELECT is_active FROM tenants WHERE tenant_id=$1", tenant_id
        )
        if previous_active is None:
            raise HTTPException(status_code=404, detail="Clinic not found.")
        assignments = [f"{field}=${i}" for i, field in enumerate(values, start=2)]
        row = await request.app.state.pool.fetchrow(
            f"UPDATE tenants SET {', '.join(assignments)}, updated_at=NOW() WHERE tenant_id=$1 RETURNING *",
            tenant_id, *values.values(),
        )
        if not row:
            raise HTTPException(status_code=404, detail="Clinic not found.")
        if "is_active" in values:
            try:
                sync = await request.app.state.http.put(
                    f"{IDENTITY_URL}/internal/tenants/{tenant_id}/status",
                    json={"is_active": values["is_active"]},
                    headers={"X-Service-Token": SERVICE_TOKEN},
                )
                sync.raise_for_status()
            except httpx.HTTPError:
                await request.app.state.pool.execute(
                    "UPDATE tenants SET is_active=$2,updated_at=NOW() WHERE tenant_id=$1",
                    tenant_id, previous_active,
                )
                raise HTTPException(status_code=503, detail="Identity service could not update clinic access.")
        return _tenant_json(row, request)

    @app.post("/admin/tenants/{tenant_id}/users", status_code=201)
    async def add_tenant_user(tenant_id: str, body: ClinicUserCreate, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        await fetch_tenant(request, tenant_id)
        if body.role not in {"clinic_admin", "clinic_user"}:
            raise HTTPException(status_code=422, detail="Choose clinic_admin or clinic_user.")
        try:
            result = await request.app.state.http.post(
                f"{IDENTITY_URL}/internal/users",
                json={"tenant_id": tenant_id, **body.model_dump()},
                headers={"X-Service-Token": SERVICE_TOKEN},
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=503, detail="Identity service is unavailable.")
        if result.status_code >= 400:
            raise HTTPException(status_code=result.status_code, detail=result.json().get("detail", "Could not create user."))
        return result.json()

    @app.get("/admin/tenants/{tenant_id}/users")
    async def list_tenant_users(tenant_id: str, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        exists = await request.app.state.pool.fetchval("SELECT 1 FROM tenants WHERE tenant_id=$1", tenant_id)
        if not exists:
            raise HTTPException(status_code=404, detail="Clinic not found.")
        try:
            result = await request.app.state.http.get(
                f"{IDENTITY_URL}/internal/users", params={"tenant_id": tenant_id},
                headers={"X-Service-Token": SERVICE_TOKEN},
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=503, detail="Identity service is unavailable.")
        if result.status_code >= 400:
            raise HTTPException(status_code=503, detail="Identity service could not list users.")
        return result.json()

    @app.patch("/admin/tenants/{tenant_id}/users/{user_id}/status")
    async def update_tenant_user_status(tenant_id: str, user_id: str, request: Request, is_active: bool,
                                       user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        await fetch_tenant(request, tenant_id)
        try:
            result = await request.app.state.http.patch(
                f"{IDENTITY_URL}/internal/users/{user_id}/status",
                json={"tenant_id": tenant_id, "is_active": is_active},
                headers={"X-Service-Token": SERVICE_TOKEN},
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=503, detail="Identity service is unavailable.")
        if result.status_code >= 400:
            raise HTTPException(status_code=result.status_code, detail=result.json().get("detail", "Could not update user."))
        return result.json()

    async def patch_clinic_settings(tenant_id: str, body: TenantUpdate, request: Request) -> dict[str, Any]:
        values = _column_values(body, exclude={"is_active"})
        if not values:
            raise HTTPException(status_code=400, detail="Provide at least one setting to update.")
        if values.get("palette") and values["palette"] not in PALETTES:
            raise HTTPException(status_code=422, detail="Unsupported palette.")
        if values.get("voice_id") and values["voice_id"] not in VOICES:
            raise HTTPException(status_code=422, detail="Unsupported voice.")
        if values.get("timezone"):
            values["timezone"] = _validate_timezone(values["timezone"])
        assignments = [f"{field}=${i}" for i, field in enumerate(values, start=2)]
        row = await request.app.state.pool.fetchrow(
            f"UPDATE tenants SET {', '.join(assignments)}, updated_at=NOW() WHERE tenant_id=$1 RETURNING *",
            tenant_id, *values.values(),
        )
        if not row:
            raise HTTPException(status_code=404, detail="Clinic not found.")
        return _tenant_json(row, request)

    @app.get("/clinic/settings")
    async def get_clinic_settings(request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        tenant_id = clinic_tenant(user)
        return _tenant_json(await fetch_tenant(request, tenant_id), request)

    @app.patch("/clinic/settings")
    async def update_clinic_settings(body: TenantUpdate, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user.get("role") != "clinic_admin":
            raise HTTPException(status_code=403, detail="Clinic administrator access required.")
        return await patch_clinic_settings(user["tenant_id"], body, request)

    async def save_logo(tenant_id: str, upload: UploadFile, request: Request) -> dict[str, Any]:
        await fetch_tenant(request, tenant_id)
        extensions = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
        extension = extensions.get(upload.content_type or "")
        if not extension:
            raise HTTPException(status_code=415, detail="Upload a PNG, JPEG, or WebP logo.")
        contents = await upload.read(2_000_001)
        if not contents or len(contents) > 2_000_000:
            raise HTTPException(status_code=413, detail="Logo must be under 2 MB.")
        valid_signature = (
            (extension == ".png" and contents.startswith(b"\x89PNG\r\n\x1a\n"))
            or (extension == ".jpg" and contents.startswith(b"\xff\xd8\xff"))
            or (extension == ".webp" and contents.startswith(b"RIFF") and contents[8:12] == b"WEBP")
        )
        if not valid_signature:
            raise HTTPException(status_code=415, detail="The file contents do not match the selected image type.")
        tenant_dir = LOGO_DIR / tenant_id
        tenant_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid4().hex}{extension}"
        (tenant_dir / filename).write_bytes(contents)
        relative = f"{tenant_id}/{filename}"
        row = await request.app.state.pool.fetchrow(
            "UPDATE tenants SET logo_path=$2,updated_at=NOW() WHERE tenant_id=$1 RETURNING *",
            tenant_id, relative,
        )
        return _tenant_json(row, request)

    @app.post("/clinic/settings/logo")
    async def upload_clinic_logo(request: Request, file: UploadFile = File(...), user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user.get("role") != "clinic_admin":
            raise HTTPException(status_code=403, detail="Clinic administrator access required.")
        return await save_logo(user["tenant_id"], file, request)

    @app.post("/admin/tenants/{tenant_id}/logo")
    async def upload_tenant_logo(tenant_id: str, request: Request, file: UploadFile = File(...), user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_system_admin(user)
        return await save_logo(tenant_id, file, request)

    @app.get("/assets/logos/{tenant_id}/{filename}")
    async def logo_asset(tenant_id: str, filename: str) -> FileResponse:
        if not _SLUG_RE.fullmatch(tenant_id) or not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", filename):
            raise HTTPException(status_code=404, detail="Logo not found.")
        path = (LOGO_DIR / tenant_id / filename).resolve()
        if not path.is_relative_to(LOGO_DIR.resolve()) or not path.is_file():
            raise HTTPException(status_code=404, detail="Logo not found.")
        return FileResponse(path)

    return app


app = create_app()
