import type { AudioDeltaPayload, AudioStreamStartPayload, StreamDonePayload } from "../types";
import { requestVoiceTicket } from "./portal";

const API_BASE =
  (import.meta as unknown as { env?: Record<string, string> }).env?.VITE_API_BASE_URL ||
  "http://localhost:8000";

function wsBaseUrl(): string {
  return API_BASE.replace(/^http/i, "ws");
}

export interface StreamChatOptions {
  message: string;
  conversationId: string | null;
  accessToken: string;
  confirmPending?: boolean | null;
  onDelta: (delta: string) => void;
  onDone: (payload: StreamDonePayload) => void;
  onError: (detail: string) => void;
}

export async function streamChat({
  message,
  conversationId,
  accessToken,
  confirmPending = null,
  onDelta,
  onDone,
  onError,
}: StreamChatOptions): Promise<void> {
  const response = await fetch(`${API_BASE}/chat/stream`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${accessToken}`,
    },
    body: JSON.stringify({
      message,
      conversation_id: conversationId,
      confirm_pending: confirmPending,
    }),
  });

  if (!response.ok || !response.body) {
    const errText = await response.text().catch(() => "Request failed");
    onError(errText || `HTTP ${response.status}`);
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() ?? "";

    for (const block of blocks) {
      const lines = block.split("\n");
      let eventType = "message";
      let dataStr = "";
      for (const line of lines) {
        if (line.startsWith("event: ")) {
          eventType = line.slice(7).trim();
        } else if (line.startsWith("data: ")) {
          dataStr = line.slice(6);
        }
      }
      if (!dataStr) continue;
      const parsed = JSON.parse(dataStr);
      if (eventType === "delta") {
        onDelta(parsed.delta ?? "");
      } else if (eventType === "done") {
        onDone(parsed as StreamDonePayload);
      } else if (eventType === "error") {
        onError(parsed.detail ?? "Streaming error");
        return;
      }
    }
  }
}

export interface VoiceWsHandlers {
  onSessionReady?: (conversationId: string | null) => void;
  onTranscript?: (text: string) => void;
  onTranscriptDelta?: (delta: string) => void;
  onTextDelta?: (delta: string) => void;
  onAudioDelta?: (payload: AudioDeltaPayload) => void;
  onAudioStreamStart?: (payload: AudioStreamStartPayload) => void;
  onAudioStreamChunk?: (payload: { turn_id: string; stream_id?: string; audio_base64: string }) => void;
  onAudioStreamEnd?: (turnId: string) => void;
  onTurnDone?: (payload: StreamDonePayload) => void;
  onInterrupted?: () => void;
  onError?: (detail: string) => void;
}

export class VoiceWsClient {
  private ws: WebSocket | null = null;
  private handlers: VoiceWsHandlers;
  private accessToken: string;

  constructor(handlers: VoiceWsHandlers, accessToken: string) {
    this.handlers = handlers;
    this.accessToken = accessToken;
  }

  setAccessToken(accessToken: string): void {
    this.accessToken = accessToken;
  }

  async connect(conversationId: string | null): Promise<void> {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      return Promise.resolve();
    }
    const ticket = await requestVoiceTicket(this.accessToken);
    return new Promise((resolve, reject) => {
      const query = new URLSearchParams({ ticket });
      if (conversationId) query.set("conversation_id", conversationId);
      const qs = `?${query.toString()}`;
      const socket = new WebSocket(`${wsBaseUrl()}/ws/voice${qs}`);
      this.ws = socket;

      let ready = false;
      const readyTimeout = window.setTimeout(() => {
        if (!ready) reject(new Error("Voice session setup timed out"));
      }, 30000);
      socket.onerror = () => {
        window.clearTimeout(readyTimeout);
        reject(new Error("WebSocket connection failed"));
      };
      socket.onclose = () => {
        if (ready) return;
        window.clearTimeout(readyTimeout);
        reject(new Error("Voice session closed during setup"));
      };
      socket.onmessage = (event) => {
        const msg = JSON.parse(event.data);
        switch (msg.type) {
          case "session_ready":
            ready = true;
            window.clearTimeout(readyTimeout);
            this.handlers.onSessionReady?.(msg.conversation_id ?? null);
            resolve();
            break;
          case "transcript":
            this.handlers.onTranscript?.(msg.text ?? "");
            break;
          case "transcript_delta":
            this.handlers.onTranscriptDelta?.(msg.delta ?? "");
            break;
          case "text_delta":
            this.handlers.onTextDelta?.(msg.delta ?? "");
            break;
          case "audio_delta":
            this.handlers.onAudioDelta?.(msg as AudioDeltaPayload);
            break;
          case "audio_stream_start":
            this.handlers.onAudioStreamStart?.(msg as AudioStreamStartPayload);
            break;
          case "audio_stream_chunk":
            this.handlers.onAudioStreamChunk?.(msg as { turn_id: string; stream_id?: string; audio_base64: string });
            break;
          case "audio_stream_end":
            this.handlers.onAudioStreamEnd?.(String(msg.stream_id ?? msg.turn_id ?? ""));
            break;
          case "turn_done":
            this.handlers.onTurnDone?.(msg as StreamDonePayload);
            break;
          case "interrupted":
            this.handlers.onInterrupted?.();
            break;
          case "error":
            this.handlers.onError?.(msg.detail ?? "Voice error");
            break;
        }
      };
    });
  }

  speechStarted(): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(JSON.stringify({ type: "speech_started" }));
  }

  sendPcmAudioChunk(base64Audio: string): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(
      JSON.stringify({
        type: "pcm_audio_chunk",
        audio_base64: base64Audio,
      })
    );
  }

  reportAudioPlaybackStarted(turnId: string, kind: "filler" | "answer"): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(JSON.stringify({
      type: "audio_playback_started",
      turn_id: turnId,
      kind,
    }));
  }

  commitAudio(endpointSilenceMs = 0): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(
      JSON.stringify({
        type: "commit_audio",
        response_format: "mp3",
        endpoint_silence_ms: endpointSilenceMs,
      })
    );
  }

  discardAudio(): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(JSON.stringify({ type: "discard_audio" }));
  }

  sendConfirm(confirmPending: boolean): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(
      JSON.stringify({
        type: "text_input",
        message: confirmPending ? "Confirm" : "Cancel",
        confirm_pending: confirmPending,
        response_format: "mp3",
      })
    );
  }

  interrupt(): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(JSON.stringify({ type: "interrupt" }));
  }

  close(): void {
    this.ws?.close();
    this.ws = null;
  }
}
