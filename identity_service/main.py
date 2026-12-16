from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
import re
import secrets
from typing import Any, AsyncIterator
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from app.auth_tokens import (
    decode_token,
    hash_password,
    hash_refresh_token,
    issue_token,
    verify_password,
)
from app.services.rate_limiter import RedisSlidingWindowRateLimiter, SlidingWindowRateLimiter

DATABASE_URL = os.getenv("DATABASE_URL", "")
JWT_SECRET = os.getenv("AUTH_JWT_SECRET", "")
SERVICE_TOKEN = os.getenv("IDENTITY_SERVICE_TOKEN", "")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
REFRESH_TTL_DAYS = 30
REDIS_URL = os.getenv("REDIS_URL", "")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class LoginRequest(BaseModel):
    email: str
    password: str
    tenant_id: str | None = None


class CreateClinicUserRequest(BaseModel):
    tenant_id: str = Field(min_length=2, max_length=80)
    email: str
    full_name: str = Field(min_length=2, max_length=120)
    password: str = Field(min_length=12, max_length=256)
    role: str = "clinic_admin"

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        email = value.strip().lower()
        if not _EMAIL_RE.match(email):
            raise ValueError("Enter a valid email address.")
        return email


def _profile(row: Any, tenant_ids: list[str], selected: str | None) -> dict[str, Any]:
    return {
        "id": str(row["user_id"]),
        "email": row["email"],
        "full_name": row["full_name"],
        "role": row["role"],
        "tenant_ids": tenant_ids,
        "tenant_id": selected,
    }


def _access_token(profile: dict[str, Any]) -> str:
    claims = {
        "sub": profile["id"],
        "email": profile["email"],
        "name": profile["full_name"],
        "role": profile["role"],
        "tenant_ids": profile["tenant_ids"],
        "tenant_id": profile["tenant_id"],
        "typ": "access",
    }
    return issue_token(claims, JWT_SECRET, lifetime_seconds=600)


async def _new_refresh(pool: Any, user_id: UUID, response: Response, tenant_id: str | None) -> None:
    refresh = secrets.token_urlsafe(48)
    await pool.execute(
        "INSERT INTO identity_refresh_sessions(token_hash,user_id,tenant_id,expires_at) VALUES($1,$2,$3,$4)",
        hash_refresh_token(refresh), user_id, tenant_id,
        datetime.now(timezone.utc) + timedelta(days=REFRESH_TTL_DAYS),
    )
    response.set_cookie(
        "afd_refresh", refresh, httponly=True, secure=COOKIE_SECURE,
        samesite="lax", path="/auth", max_age=REFRESH_TTL_DAYS * 86400,
    )


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        import asyncpg
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL is required by identity-service.")
        if len(JWT_SECRET) < 32:
            raise RuntimeError("Set AUTH_JWT_SECRET to a random value of at least 32 characters.")
        app.state.pool = await asyncpg.create_pool(DATABASE_URL)
        app.state.redis = None
        if REDIS_URL:
            import redis.asyncio as aioredis
            app.state.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            app.state.rate_limiter = RedisSlidingWindowRateLimiter(app.state.redis, 10, 60.0)
        else:
            app.state.rate_limiter = SlidingWindowRateLimiter(10, 60.0)
        bootstrap_email = os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
        bootstrap_password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
        if bootstrap_email and bootstrap_password:
            existing = await app.state.pool.fetchval(
                "SELECT 1 FROM identity_users WHERE email=$1", bootstrap_email
            )
            if not existing:
                await app.state.pool.execute(
                    "INSERT INTO identity_users(user_id,email,full_name,password_hash,role) VALUES($1,$2,$3,$4,'system_admin')",
                    uuid4(), bootstrap_email,
                    os.getenv("BOOTSTRAP_ADMIN_NAME", "System Administrator"),
                    hash_password(bootstrap_password),
                )
        try:
            yield
        finally:
            await app.state.pool.close()
            if app.state.redis is not None:
                await app.state.redis.aclose()

    app = FastAPI(title="AI Front Desk Identity", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=[FRONTEND_ORIGIN], allow_credentials=True,
        allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type", "X-Service-Token"],
    )

    async def claims_from_header(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        try:
            claims = decode_token(authorization[7:].strip(), JWT_SECRET, expected_type="access")
        except (ValueError, KeyError):
            raise HTTPException(status_code=401, detail="Your session expired. Sign in again.")
        return claims

    async def require_service_token(x_service_token: str | None = Header(default=None)) -> None:
        if not SERVICE_TOKEN or not secrets.compare_digest(x_service_token or "", SERVICE_TOKEN):
            raise HTTPException(status_code=403, detail="Service authorization failed.")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "identity"}

    @app.post("/auth/login")
    async def login(body: LoginRequest, response: Response, request: Request) -> dict[str, Any]:
        email = body.email.strip().lower()
        client_host = request.client.host if request.client else "unknown"
        allowed, retry_after = await request.app.state.rate_limiter.check(f"login:{client_host}:{email}")
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again shortly.",
                                headers={"Retry-After": str(retry_after)})
        row = await request.app.state.pool.fetchrow(
            "SELECT * FROM identity_users WHERE email=$1 AND is_active=TRUE", email
        )
        if not row or not verify_password(body.password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Email or password is incorrect.")
        tenant_ids = [r["tenant_id"] for r in await request.app.state.pool.fetch(
            """SELECT m.tenant_id FROM identity_memberships m
               LEFT JOIN identity_tenant_access a USING(tenant_id)
               WHERE m.user_id=$1 AND COALESCE(a.is_active,TRUE)=TRUE ORDER BY m.tenant_id""",
            row["user_id"],
        )]
        selected = body.tenant_id
        if row["role"] == "system_admin":
            selected = None
        elif not tenant_ids:
            raise HTTPException(status_code=403, detail="Clinic access is paused. Contact your administrator.")
        elif selected is None and len(tenant_ids) == 1:
            selected = tenant_ids[0]
        elif selected not in tenant_ids:
            raise HTTPException(status_code=400, detail={
                "message": "Select one of your clinics to continue.", "tenant_ids": tenant_ids
            })
        profile = _profile(row, tenant_ids, selected)
        await _new_refresh(request.app.state.pool, row["user_id"], response, selected)
        return {"access_token": _access_token(profile), "token_type": "bearer", "user": profile}

    @app.post("/auth/refresh")
    async def refresh(request: Request, response: Response) -> dict[str, Any]:
        raw = request.cookies.get("afd_refresh")
        if not raw:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        async with request.app.state.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT u.*, s.token_hash, s.tenant_id AS active_tenant_id FROM identity_refresh_sessions s
                       JOIN identity_users u USING(user_id)
                       WHERE s.token_hash=$1 AND s.expires_at>NOW() AND u.is_active=TRUE FOR UPDATE OF s""",
                    hash_refresh_token(raw),
                )
                if not row:
                    response.delete_cookie("afd_refresh", path="/auth")
                    raise HTTPException(status_code=401, detail="Sign in to continue.")
                await conn.execute("DELETE FROM identity_refresh_sessions WHERE token_hash=$1", row["token_hash"])
                tenant_ids = [r["tenant_id"] for r in await conn.fetch(
                    """SELECT m.tenant_id FROM identity_memberships m
                       LEFT JOIN identity_tenant_access a USING(tenant_id)
                       WHERE m.user_id=$1 AND COALESCE(a.is_active,TRUE)=TRUE ORDER BY m.tenant_id""",
                    row["user_id"],
                )]
                selected = row["active_tenant_id"] if row["active_tenant_id"] in tenant_ids else None
                if selected is None and len(tenant_ids) == 1:
                    selected = tenant_ids[0]
                if row["role"] == "system_admin":
                    selected = None
                elif not tenant_ids:
                    await conn.execute("DELETE FROM identity_refresh_sessions WHERE token_hash=$1", row["token_hash"])
                    response.delete_cookie("afd_refresh", path="/auth")
                    raise HTTPException(status_code=401, detail="Clinic access is paused. Contact your administrator.")
                profile = _profile(row, tenant_ids, selected)
                await _new_refresh(conn, row["user_id"], response, selected)
                return {"access_token": _access_token(profile), "token_type": "bearer", "user": profile}

    @app.post("/auth/logout", status_code=204)
    async def logout(request: Request, response: Response) -> Response:
        raw = request.cookies.get("afd_refresh")
        if raw:
            await request.app.state.pool.execute(
                "DELETE FROM identity_refresh_sessions WHERE token_hash=$1", hash_refresh_token(raw)
            )
        response.delete_cookie("afd_refresh", path="/auth", httponly=True, secure=COOKIE_SECURE, samesite="lax")
        # Returning an injected Response without a status leaves status_code=None.
        # Uvicorn then raises while writing the response (and its access logger fails too).
        response.status_code = 204
        return response

    @app.get("/auth/me")
    async def me(claims: dict[str, Any] = Depends(claims_from_header)) -> dict[str, Any]:
        return {"user": {
            "id": claims["sub"], "email": claims["email"], "full_name": claims["name"],
            "role": claims["role"], "tenant_ids": claims.get("tenant_ids", []),
            "tenant_id": claims.get("tenant_id"),
        }}

    @app.post("/auth/voice-ticket")
    async def voice_ticket(claims: dict[str, Any] = Depends(claims_from_header)) -> dict[str, str]:
        return {"ticket": issue_token({**claims, "typ": "voice_ticket"}, JWT_SECRET, lifetime_seconds=60)}

    @app.post("/internal/users", dependencies=[Depends(require_service_token)])
    async def create_clinic_user(body: CreateClinicUserRequest, request: Request) -> dict[str, Any]:
        if body.role not in {"clinic_admin", "clinic_user"}:
            raise HTTPException(status_code=400, detail="Clinic users can only be clinic_admin or clinic_user.")
        user_id = uuid4()
        async with request.app.state.pool.acquire() as conn:
            async with conn.transaction():
                try:
                    await conn.execute(
                        "INSERT INTO identity_users(user_id,email,full_name,password_hash,role) VALUES($1,$2,$3,$4,$5)",
                        user_id, body.email, body.full_name.strip(), hash_password(body.password), body.role,
                    )
                    await conn.execute(
                        "INSERT INTO identity_memberships(user_id,tenant_id) VALUES($1,$2)", user_id, body.tenant_id
                    )
                except Exception as exc:
                    if getattr(exc, "sqlstate", None) == "23505":
                        raise HTTPException(status_code=409, detail="An account with this email already exists.")
                    raise
        return {"id": str(user_id), "email": body.email, "full_name": body.full_name, "role": body.role, "tenant_id": body.tenant_id}

    @app.get("/internal/users", dependencies=[Depends(require_service_token)])
    async def list_clinic_users(tenant_id: str, request: Request) -> dict[str, Any]:
        rows = await request.app.state.pool.fetch(
            """SELECT u.user_id,u.email,u.full_name,u.role,u.is_active FROM identity_users u
               JOIN identity_memberships m USING(user_id) WHERE m.tenant_id=$1 ORDER BY u.created_at""",
            tenant_id,
        )
        return {"users": [{"id": str(r["user_id"]), "email": r["email"], "full_name": r["full_name"],
                            "role": r["role"], "is_active": r["is_active"]} for r in rows]}

    class UserStatusRequest(BaseModel):
        tenant_id: str
        is_active: bool

    @app.patch("/internal/users/{user_id}/status", dependencies=[Depends(require_service_token)])
    async def set_user_status(user_id: UUID, body: UserStatusRequest, request: Request) -> dict[str, Any]:
        async with request.app.state.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """UPDATE identity_users u SET is_active=$3
                       WHERE u.user_id=$1 AND EXISTS (
                         SELECT 1 FROM identity_memberships m WHERE m.user_id=u.user_id AND m.tenant_id=$2
                       ) RETURNING u.user_id,u.email,u.full_name,u.role,u.is_active""",
                    user_id, body.tenant_id, body.is_active,
                )
                if not row:
                    raise HTTPException(status_code=404, detail="Clinic user not found.")
                if not body.is_active:
                    await conn.execute("DELETE FROM identity_refresh_sessions WHERE user_id=$1", user_id)
        return {"id": str(row["user_id"]), "email": row["email"], "full_name": row["full_name"],
                "role": row["role"], "is_active": row["is_active"]}

    @app.get("/internal/users/{user_id}/active", dependencies=[Depends(require_service_token)])
    async def user_active(user_id: UUID, request: Request) -> dict[str, bool]:
        active = await request.app.state.pool.fetchval(
            "SELECT is_active FROM identity_users WHERE user_id=$1", user_id
        )
        return {"is_active": bool(active)}

    class TenantAccessRequest(BaseModel):
        is_active: bool

    @app.put("/internal/tenants/{tenant_id}/status", dependencies=[Depends(require_service_token)])
    async def set_tenant_status(tenant_id: str, body: TenantAccessRequest, request: Request) -> dict[str, Any]:
        row = await request.app.state.pool.fetchrow(
            """INSERT INTO identity_tenant_access(tenant_id,is_active,updated_at) VALUES($1,$2,NOW())
               ON CONFLICT(tenant_id) DO UPDATE SET is_active=EXCLUDED.is_active,updated_at=NOW()
               RETURNING tenant_id,is_active""",
            tenant_id, body.is_active,
        )
        return dict(row)

    return app


app = create_app()
