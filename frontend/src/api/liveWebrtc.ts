import type { PendingAction } from "../types";

const API_BASE =
  (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_API_BASE_URL ||
  "http://localhost:8000";
const ICE_GATHER_TIMEOUT_MS = 10000;
const STATE_POLL_MS = 1000;

export interface LiveCallHandlers {
  onTranscript: (role: "caller" | "assistant", delta: string) => void;
  onPending: (action: PendingAction | null) => void;
  onEnded: (reason: string) => void;
  onError: (detail: string) => void;
}

async function postJson<T>(path: string, token: string, body: unknown): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = await response.json().then((d) => d.detail).catch(() => response.statusText);
    throw new Error(typeof detail === "string" ? detail : "Live call failed");
  }
  return response.json() as Promise<T>;
}

export class LiveCallClient {
  private pc: RTCPeerConnection | null = null;
  private channel: RTCDataChannel | null = null;
  private stream: MediaStream | null = null;
  private audio: HTMLAudioElement | null = null;
  private pollTimer: number | null = null;
  private conversationId: string | null = null;
  private lastPending = "";
  private ended = false;

  constructor(private handlers: LiveCallHandlers, private accessToken: string) {}

  get isOpen(): boolean {
    return this.pc !== null;
  }

  async start(conversationId: string | null): Promise<string> {
    const pc = new RTCPeerConnection();
    this.pc = pc;
    this.audio = new Audio();
    this.audio.autoplay = true;
    pc.ontrack = (event) => {
      if (this.audio) this.audio.srcObject = event.streams[0];
    };
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    this.stream.getTracks().forEach((track) => pc.addTrack(track, this.stream as MediaStream));
    const channel = pc.createDataChannel("oai-events");
    this.channel = channel;
    channel.onmessage = (message) => this.onEvent(message.data);
    pc.onconnectionstatechange = () => {
      if (["failed", "closed", "disconnected"].includes(pc.connectionState)) this.finish("connection_lost");
    };
    await pc.setLocalDescription(await pc.createOffer());
    await this.waitForIceGathering(pc);
    const created = await postJson<{ conversation_id: string; sdp_answer: string }>(
      "/api/live/webrtc/session",
      this.accessToken,
      { sdp: pc.localDescription?.sdp, conversation_id: conversationId },
    );
    this.conversationId = created.conversation_id;
    await pc.setRemoteDescription({ type: "answer", sdp: created.sdp_answer });
    this.pollTimer = window.setInterval(() => void this.pollState(), STATE_POLL_MS);
    return created.conversation_id;
  }

  async confirm(approved: boolean): Promise<void> {
    if (!this.conversationId) return;
    await postJson(`/api/live/webrtc/${this.conversationId}/confirm`, this.accessToken, { approved });
    this.lastPending = "";
    this.handlers.onPending(null);
  }

  async stop(): Promise<void> {
    if (this.channel?.readyState === "open") this.channel.send(JSON.stringify({ type: "session.close" }));
    if (this.conversationId) {
      await postJson(`/api/live/webrtc/${this.conversationId}/hangup`, this.accessToken, {}).catch(() => undefined);
    }
    this.finish("caller_hung_up");
  }

  private waitForIceGathering(pc: RTCPeerConnection): Promise<void> {
    return new Promise((resolve) => {
      if (pc.iceGatheringState === "complete") return resolve();
      const timer = window.setTimeout(resolve, ICE_GATHER_TIMEOUT_MS);
      pc.addEventListener("icegatheringstatechange", () => {
        if (pc.iceGatheringState === "complete") {
          window.clearTimeout(timer);
          resolve();
        }
      });
    });
  }

  private onEvent(raw: string): void {
    let event: { type?: string; delta?: string; reason?: string };
    try {
      event = JSON.parse(raw);
    } catch {
      return;
    }
    if (event.type === "session.input_transcript.delta" && event.delta) this.handlers.onTranscript("caller", event.delta);
    else if (event.type === "session.output_transcript.delta" && event.delta) this.handlers.onTranscript("assistant", event.delta);
    else if (event.type === "session.closed") this.finish(event.reason ?? "closed");
    else if (event.type === "error") this.handlers.onError("The voice session had a problem.");
  }

  private async pollState(): Promise<void> {
    if (!this.conversationId || this.ended) return;
    try {
      const response = await fetch(`${API_BASE}/api/live/webrtc/${this.conversationId}/state`, {
        headers: { Authorization: `Bearer ${this.accessToken}` },
      });
      if (response.status === 404) return this.finish("ended");
      if (!response.ok) return;
      const state = (await response.json()) as { pending_action: PendingAction | null };
      const key = state.pending_action ? state.pending_action.action_id : "";
      if (key !== this.lastPending) {
        this.lastPending = key;
        this.handlers.onPending(state.pending_action);
      }
    } catch {
      return;
    }
  }

  private finish(reason: string): void {
    if (this.ended) return;
    this.ended = true;
    if (this.pollTimer !== null) window.clearInterval(this.pollTimer);
    this.stream?.getTracks().forEach((track) => track.stop());
    this.channel?.close();
    this.pc?.close();
    this.pc = null;
    this.audio = null;
    this.handlers.onEnded(reason);
  }
}
