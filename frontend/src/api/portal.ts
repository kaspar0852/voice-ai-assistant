import type { AuthSession, ClinicSettings, UserProfile } from "../types";

const env = (import.meta as unknown as { env?: Record<string, string> }).env ?? {};
export const IDENTITY_BASE = env.VITE_IDENTITY_API_URL || "http://localhost:8001";
export const ADMIN_BASE = env.VITE_ADMIN_API_URL || "http://localhost:8002";

async function readResponse<T>(response: Response): Promise<T> {
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(
      typeof payload.detail === "string" ? payload.detail : payload.detail?.message || `Request failed (${response.status})`
    ) as Error & { status?: number; payload?: any };
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload as T;
}

export async function login(email: string, password: string, tenantId?: string): Promise<AuthSession> {
  const response = await fetch(`${IDENTITY_BASE}/auth/login`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password, ...(tenantId ? { tenant_id: tenantId } : {}) }),
  });
  return readResponse<AuthSession>(response);
}

export async function restoreSession(): Promise<AuthSession | null> {
  const response = await fetch(`${IDENTITY_BASE}/auth/refresh`, {
    method: "POST", credentials: "include",
  });
  if (response.status === 401) return null;
  return readResponse<AuthSession>(response);
}

export async function logout(): Promise<void> {
  await fetch(`${IDENTITY_BASE}/auth/logout`, { method: "POST", credentials: "include" });
}

export async function authorizedFetch(
  url: string,
  token: string,
  init: RequestInit = {},
): Promise<Response> {
  return fetch(url, {
    ...init,
    headers: {
      ...(init.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(init.headers || {}),
      Authorization: `Bearer ${token}`,
    },
  });
}

export async function fetchClinicSettings(token: string): Promise<ClinicSettings> {
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/clinic/settings`, token));
}

export async function fetchPublicClinic(tenantId: string): Promise<ClinicSettings> {
  return readResponse(await fetch(`${ADMIN_BASE}/public/tenants/${encodeURIComponent(tenantId)}`));
}

export async function saveClinicSettings(token: string, patch: Partial<ClinicSettings>): Promise<ClinicSettings> {
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/clinic/settings`, token, {
    method: "PATCH", body: JSON.stringify(patch),
  }));
}

export async function uploadClinicLogo(token: string, file: File): Promise<ClinicSettings> {
  const data = new FormData();
  data.append("file", file);
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/clinic/settings/logo`, token, {
    method: "POST", body: data,
  }));
}

export async function requestVoiceTicket(token: string): Promise<string> {
  return (await readResponse<{ ticket: string }>(await authorizedFetch(`${IDENTITY_BASE}/auth/voice-ticket`, token, {
    method: "POST",
  }))).ticket;
}

export async function listTenants(token: string): Promise<ClinicSettings[]> {
  return (await readResponse<{ tenants: ClinicSettings[] }>(await authorizedFetch(`${ADMIN_BASE}/admin/tenants`, token))).tenants;
}

export async function createTenant(token: string, payload: Pick<ClinicSettings, "clinic_name" | "tenant_id" | "timezone" | "palette" | "voice_id">): Promise<ClinicSettings> {
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/admin/tenants`, token, {
    method: "POST", body: JSON.stringify(payload),
  }));
}

export async function updateTenant(token: string, tenantId: string, patch: Partial<ClinicSettings>): Promise<ClinicSettings> {
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/admin/tenants/${encodeURIComponent(tenantId)}`, token, {
    method: "PATCH", body: JSON.stringify(patch),
  }));
}

export async function listTenantUsers(token: string, tenantId: string): Promise<UserProfile[]> {
  return (await readResponse<{ users: UserProfile[] }>(await authorizedFetch(
    `${ADMIN_BASE}/admin/tenants/${encodeURIComponent(tenantId)}/users`, token,
  ))).users;
}

export async function createTenantUser(token: string, tenantId: string, payload: {
  email: string; full_name: string; password: string; role: "clinic_admin" | "clinic_user";
}): Promise<UserProfile> {
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/admin/tenants/${encodeURIComponent(tenantId)}/users`, token, {
    method: "POST", body: JSON.stringify(payload),
  }));
}

export async function setTenantUserActive(token: string, tenantId: string, userId: string, isActive: boolean): Promise<UserProfile> {
  return readResponse(await authorizedFetch(
    `${ADMIN_BASE}/admin/tenants/${encodeURIComponent(tenantId)}/users/${encodeURIComponent(userId)}/status?is_active=${isActive}`,
    token, { method: "PATCH" },
  ));
}

export async function uploadTenantLogo(token: string, tenantId: string, file: File): Promise<ClinicSettings> {
  const data = new FormData();
  data.append("file", file);
  return readResponse(await authorizedFetch(`${ADMIN_BASE}/admin/tenants/${encodeURIComponent(tenantId)}/logo`, token, {
    method: "POST", body: data,
  }));
}
