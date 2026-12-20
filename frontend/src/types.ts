export interface PendingAction {
  action_id: string;
  tool_name: "book_appointment" | "cancel_appointment" | string;
  arguments: Record<string, string>;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  mode?: "text" | "voice";
  isStreaming?: boolean;
}

export interface StreamDonePayload {
  conversation_id: string;
  reply: string;
  tool_calls_executed: number;
  pending_action: PendingAction | null;
}

export interface AudioDeltaPayload {
  text: string;
  audio_format: string;
  audio_base64: string;
  turn_id?: string;
  kind?: "filler" | "answer";
  filler_id?: string;
}

export interface AudioStreamStartPayload {
  turn_id: string;
  stream_id?: string;
  kind: "answer";
  text: string;
  audio_format: "pcm";
  sample_rate: number;
}

export type VoiceState = "idle" | "recording" | "processing" | "speaking";

export type UserRole = "system_admin" | "clinic_admin" | "clinic_user";

export interface UserProfile {
  id: string;
  email: string;
  full_name: string;
  role: UserRole;
  tenant_ids?: string[];
  tenant_id?: string | null;
  is_active?: boolean;
}

export type Weekday = "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun";

export interface ScheduleConfig {
  slot_minutes: 30 | 45 | 60;
  weekly: Record<Weekday, { start: string; end: string }[]>;
  closed_dates: { date: string; name: string }[];
  services: { id: string; name: string; price: string }[];
}

export interface ClinicSettings {
  schedule_config?: ScheduleConfig | null;
  tenant_id: string;
  clinic_name: string;
  timezone: string;
  palette: "ocean" | "sage" | "rose" | "slate";
  voice_id: string;
  logo_url: string | null;
  is_active: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface AuthSession {
  access_token: string;
  token_type: "bearer";
  user: UserProfile;
}
