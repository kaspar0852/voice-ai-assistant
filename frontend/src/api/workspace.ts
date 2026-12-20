import { authorizedFetch } from "./portal";
import type { ScheduleConfig } from "../types";

const env = (import.meta as unknown as { env?: Record<string, string> }).env ?? {};
const API_BASE = env.VITE_API_BASE_URL || "http://localhost:8000";

export interface Appointment {
  booking_id: string; date: string; time: string; service: string;
  patient_name: string; patient_phone: string; status: string; sync_status: string;
}
export interface CallbackRequest {
  callback_id: number; patient_name: string; patient_phone: string; reason: string;
  urgent: boolean; source: string; booking_id: string | null; created_at: string;
}
export interface Inbox {
  callbacks: CallbackRequest[]; conflicts: Appointment[]; pending_sync: number;
  counts: { callbacks: number; urgent: number; conflicts: number };
}
export interface ConversationSummary {
  id: string; channel: string; turns: number; outcomes: string[];
  started_at: string; last_at: string; duration_seconds: number;
}
export interface ConversationDetail extends ConversationSummary {
  messages: { role: "user" | "assistant"; text: string; at: string }[];
}
export interface Insights {
  days: number;
  calls: {
    conversations: number; channels: Record<string, number>; no_action: number; average_seconds: number;
    outcomes: { booked: number; rescheduled: number; cancelled: number; callback: number };
  };
  open_callbacks: number;
  appointments: { today: number; next_7_days: number } | null;
}

async function call<T>(token: string, path: string, init: RequestInit = {}): Promise<T> {
  const response = await authorizedFetch(`${API_BASE}${path}`, token, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof payload.detail === "string" ? payload.detail : `Request failed (${response.status})`);
  }
  return payload as T;
}

export const fetchInbox = (token: string) => call<Inbox>(token, "/api/inbox");

export const finishCallback = (token: string, id: number) =>
  call<{ done: boolean }>(token, `/api/callbacks/${id}/done`, { method: "POST" });

export function fetchAppointments(token: string, params: { from: string; to: string; q: string; includeCancelled: boolean }) {
  const query = new URLSearchParams({ from: params.from, to: params.to });
  if (params.q) query.set("q", params.q);
  if (params.includeCancelled) query.set("include_cancelled", "true");
  return call<{ appointments: Appointment[] }>(token, `/api/appointments?${query}`);
}

export const cancelAppointment = (token: string, bookingId: string) =>
  call<{ cancelled: boolean }>(token, `/api/appointments/${encodeURIComponent(bookingId)}/cancel`, { method: "POST" });

export const rescheduleAppointment = (token: string, bookingId: string, newDate: string, newTime: string) =>
  call<{ rescheduled: boolean }>(token, `/api/appointments/${encodeURIComponent(bookingId)}/reschedule`, {
    method: "POST", body: JSON.stringify({ new_date: newDate, new_time: newTime }),
  });

export function fetchConversations(token: string, params: { outcome: string; channel: string; q: string }) {
  const query = new URLSearchParams();
  if (params.outcome) query.set("outcome", params.outcome);
  if (params.channel) query.set("channel", params.channel);
  if (params.q) query.set("q", params.q);
  return call<{ conversations: ConversationSummary[]; transcripts_stored: boolean; retention_days: number }>(
    token, `/api/conversations?${query}`);
}

export const fetchConversation = (token: string, id: string) =>
  call<ConversationDetail>(token, `/api/conversations/${encodeURIComponent(id)}`);

export const deleteConversation = (token: string, id: string) =>
  call<{ deleted: boolean }>(token, `/api/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });

export const fetchInsights = (token: string, days: number) => call<Insights>(token, `/api/insights?days=${days}`);

export const fetchSchedule = (token: string, date?: string) =>
  call<{ configured: boolean; schedule: ScheduleConfig; slots?: string[]; closed_reason?: string | null }>(
    token, `/api/schedule${date ? `?date=${encodeURIComponent(date)}` : ""}`);

export const fetchOutsideHours = (token: string) => call<{ appointments: Appointment[] }>(token, "/api/schedule/outside-hours");

export const askTestAssistant = (token: string, message: string, conversationId: string | null) =>
  call<{ conversation_id: string; reply: string }>(token, "/api/test-assistant", {
    method: "POST", body: JSON.stringify({ message, conversation_id: conversationId }),
  });
