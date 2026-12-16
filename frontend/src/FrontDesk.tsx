import { useEffect, useRef, useState } from "react";
import { ArrowUp, Mic, PhoneCall, Volume2, X } from "lucide-react";
import { streamChat, VoiceWsClient } from "./api/client";
import { LiveCallClient } from "./api/liveWebrtc";
import { ConfirmationCard } from "./components/ConfirmationCard";
import type {
  AudioDeltaPayload,
  AudioStreamStartPayload,
  ChatMessage,
  PendingAction,
  VoiceState,
} from "./types";
import type { ClinicSettings } from "./types";

interface FrontDeskProps {
  accessToken: string;
  clinic: ClinicSettings;
  onSignOut: () => void;
  onOpenSettings?: () => void;
  onOpenWorkspace?: () => void;
}

const QUICK_CHIPS = [
  "Whitening cost?",
  "Check 3 PM tomorrow",
  "Accepted insurance?",
  "Book a teeth cleaning",
];
const VOICE_END_SILENCE_MS = 500;
const MIN_UTTERANCE_VOICED_MS = 250;
const stripMotionTags = (text: string) =>
  text.replace(/\[(?:peaceful|reassuring|curious|upbeat)\]/gi, "").trimStart();

type VoiceQueueItem =
  | { type: "clip"; payload: AudioDeltaPayload }
  | { type: "pcm_stream"; payload: AudioStreamStartPayload };

interface PcmStreamState {
  turnId: string;
  sampleRate: number;
  chunks: Uint8Array[];
  ended: boolean;
  scheduledSources: number;
  nextPlayTime: number;
  trailingByte: number | null;
  playbackReported: boolean;
}

function decodeBase64Bytes(value: string): Uint8Array {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function pcmBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

export function FrontDesk({ accessToken, clinic, onSignOut, onOpenSettings, onOpenWorkspace }: FrontDeskProps) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);
  const [isStreaming, setIsStreaming] = useState(false);
  const [voiceState, setVoiceState] = useState<VoiceState>("idle");
  const [voiceSessionOpen, setVoiceSessionOpen] = useState(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [liveTranscript, setLiveTranscript] = useState("");
  const liveTranscriptRef = useRef("");

  const feedRef = useRef<HTMLDivElement | null>(null);
  const wsClientRef = useRef<VoiceWsClient | null>(null);
  const liveCallRef = useRef<LiveCallClient | null>(null);
  const [liveCallOpen, setLiveCallOpen] = useState(false);
  const captureNodeRef = useRef<AudioWorkletNode | null>(null);
  const voiceSessionOpenRef = useRef(false);
  const micStreamRef = useRef<MediaStream | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const vadFrameRef = useRef<number | null>(null);
  const utteranceActiveRef = useRef(false);
  const utteranceClosingRef = useRef(false);
  const utteranceVoicedMsRef = useRef(0);
  const lastMonitorAtRef = useRef(0);
  const audioQueueRef = useRef<VoiceQueueItem[]>([]);
  const pcmStreamsRef = useRef(new Map<string, PcmStreamState>());
  const pcmSourcesRef = useRef(new Set<AudioBufferSourceNode>());
  const activePcmStreamRef = useRef<string | null>(null);
  const activeAudioRef = useRef<HTMLAudioElement | null>(null);
  const isPlayingRef = useRef(false);
  const activeVoiceMsgIdRef = useRef<string | null>(null);
  const voiceTextBufferRef = useRef("");
  const voiceAudioStartedRef = useRef(false);

  useEffect(() => {
    const el = feedRef.current;
    if (el) {
      el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    }
  }, [messages, pendingAction, liveTranscript]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && voiceState === "speaking") {
        stopAudioPlayback();
        wsClientRef.current?.interrupt();
        setVoiceState("idle");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [voiceState]);

  useEffect(() => {
    return () => {
      if (vadFrameRef.current !== null) cancelAnimationFrame(vadFrameRef.current);
      micStreamRef.current?.getTracks().forEach((track) => track.stop());
      void audioContextRef.current?.close();
      wsClientRef.current?.close();
      activeAudioRef.current?.pause();
    };
  }, []);

  useEffect(() => {
    wsClientRef.current?.setAccessToken(accessToken);
  }, [accessToken]);

  function finishPcmStream(streamId: string): void {
    const state = pcmStreamsRef.current.get(streamId);
    if (!state || !state.ended || state.chunks.length || state.scheduledSources) return;
    if (activePcmStreamRef.current !== streamId) return;
    pcmStreamsRef.current.delete(streamId);
    activePcmStreamRef.current = null;
    isPlayingRef.current = false;
    playNextAudio();
  }

  function schedulePcmChunks(streamId: string): void {
    const state = pcmStreamsRef.current.get(streamId);
    const context = audioContextRef.current;
    if (!state || !context || activePcmStreamRef.current !== streamId) return;
    while (state.chunks.length) {
      const raw = state.chunks.shift()!;
      const previousTrailingByte = state.trailingByte;
      const combined = state.trailingByte === null
        ? raw
        : Uint8Array.from([state.trailingByte, ...raw]);
      const completeBytes = combined.length - (combined.length % 2);
      state.trailingByte = completeBytes < combined.length ? combined[combined.length - 1] : null;
      const sampleCount = completeBytes / 2;
      if (!sampleCount) continue;
      const samples = new Float32Array(sampleCount);
      const view = new DataView(combined.buffer, combined.byteOffset, completeBytes);
      for (let i = 0; i < sampleCount; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
      const buffer = context.createBuffer(1, sampleCount, state.sampleRate);
      buffer.copyToChannel(samples, 0);
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(context.destination);
      const startAt = Math.max(state.nextPlayTime, context.currentTime + 0.035);
      if (state.scheduledSources && startAt > context.currentTime + 0.4) {
        state.trailingByte = previousTrailingByte;
        state.chunks.unshift(raw);
        break;
      }
      state.nextPlayTime = startAt + buffer.duration;
      state.scheduledSources += 1;
      pcmSourcesRef.current.add(source);
      source.onended = () => {
        pcmSourcesRef.current.delete(source);
        state.scheduledSources = Math.max(0, state.scheduledSources - 1);
        schedulePcmChunks(streamId);
        finishPcmStream(streamId);
      };
      source.start(startAt);
      if (!state.playbackReported) {
        state.playbackReported = true;
        const delay = Math.max(0, (startAt - context.currentTime) * 1000);
        window.setTimeout(() => {
          if (pcmSourcesRef.current.has(source)) {
            wsClientRef.current?.reportAudioPlaybackStarted(state.turnId, "answer");
          }
        }, delay);
      }
    }
    finishPcmStream(streamId);
  }

  const stopAudioPlayback = () => {
    audioQueueRef.current = [];
    if (activeAudioRef.current) {
      activeAudioRef.current.pause();
      activeAudioRef.current = null;
    }
    for (const source of pcmSourcesRef.current) {
      try { source.stop(); } catch { /* The source may already have ended. */ }
    }
    pcmSourcesRef.current.clear();
    pcmStreamsRef.current.clear();
    activePcmStreamRef.current = null;
    isPlayingRef.current = false;
  };

  const playNextAudio = () => {
    if (isPlayingRef.current) return;
    const next = audioQueueRef.current.shift();
    if (!next) {
      setVoiceState((prev) => (
        prev === "speaking"
          ? (voiceSessionOpenRef.current ? "recording" : "idle")
          : prev
      ));
      return;
    }
    isPlayingRef.current = true;
    setVoiceState("speaking");
    if (next.type === "pcm_stream") {
      const streamId = next.payload.stream_id ?? next.payload.turn_id;
      activePcmStreamRef.current = streamId;
      schedulePcmChunks(streamId);
      return;
    }
    const payload = next.payload;
    const audio = new Audio(`data:audio/${payload.audio_format};base64,${payload.audio_base64}`);
    activeAudioRef.current = audio;
    let playbackReported = false;
    audio.onplaying = () => {
      if (playbackReported || !payload.turn_id || !payload.kind) return;
      playbackReported = true;
      wsClientRef.current?.reportAudioPlaybackStarted(payload.turn_id, payload.kind);
    };
    audio.onended = () => {
      isPlayingRef.current = false;
      activeAudioRef.current = null;
      playNextAudio();
    };
    audio.onerror = () => {
      isPlayingRef.current = false;
      activeAudioRef.current = null;
      playNextAudio();
    };
    void audio.play().catch(() => {
      isPlayingRef.current = false;
      playNextAudio();
    });
  };

  const markVoiceAudioStarted = () => {
    if (voiceAudioStartedRef.current) return;
    voiceAudioStartedRef.current = true;
    const buffered = voiceTextBufferRef.current;
    voiceTextBufferRef.current = "";
    const targetId = activeVoiceMsgIdRef.current;
    if (targetId && buffered) {
      setMessages((prev) => prev.map((m) => (
        m.id === targetId ? { ...m, content: stripMotionTags(m.content + buffered) } : m
      )));
    }
  };

  const ensureVoiceClient = async (): Promise<VoiceWsClient> => {
    if (!wsClientRef.current) {
      wsClientRef.current = new VoiceWsClient({
        onSessionReady: (cid) => {
          if (cid) setConversationId(cid);
        },
        onTranscript: (text) => {
          setErrorBanner(null);
          setLiveTranscript("");
          liveTranscriptRef.current = "";
          const userId = `u_${Date.now()}`;
          const assistantId = `a_${Date.now() + 1}`;
          activeVoiceMsgIdRef.current = assistantId;
          voiceTextBufferRef.current = "";
          voiceAudioStartedRef.current = false;
          setMessages((prev) => [
            ...prev,
            { id: userId, role: "user", content: text, mode: "voice" },
            {
              id: assistantId,
              role: "assistant",
              content: "",
              mode: "voice",
              isStreaming: true,
            },
          ]);
        },
        onTranscriptDelta: (delta) => {
          liveTranscriptRef.current += delta;
          setLiveTranscript(liveTranscriptRef.current);
        },
        onTextDelta: (delta) => {
          const targetId = activeVoiceMsgIdRef.current;
          if (!targetId) return;
          if (!voiceAudioStartedRef.current) {
            voiceTextBufferRef.current = stripMotionTags(voiceTextBufferRef.current + delta);
            return;
          }
          setMessages((prev) =>
            prev.map((m) =>
              m.id === targetId ? { ...m, content: stripMotionTags(m.content + delta) } : m
            )
          );
        },
        onAudioDelta: (payload) => {
          markVoiceAudioStarted();
          audioQueueRef.current.push({ type: "clip", payload });
          playNextAudio();
        },
        onAudioStreamStart: (payload) => {
          markVoiceAudioStarted();
          pcmStreamsRef.current.set(payload.stream_id ?? payload.turn_id, {
            turnId: payload.turn_id,
            sampleRate: payload.sample_rate,
            chunks: [],
            ended: false,
            scheduledSources: 0,
            nextPlayTime: 0,
            trailingByte: null,
            playbackReported: false,
          });
          audioQueueRef.current.push({ type: "pcm_stream", payload });
          playNextAudio();
        },
        onAudioStreamChunk: ({ turn_id, stream_id, audio_base64 }) => {
          const streamId = stream_id ?? turn_id;
          const state = pcmStreamsRef.current.get(streamId);
          if (!state) return;
          state.chunks.push(decodeBase64Bytes(audio_base64));
          schedulePcmChunks(streamId);
        },
        onAudioStreamEnd: (turnId) => {
          const state = pcmStreamsRef.current.get(turnId);
          if (!state) return;
          state.ended = true;
          schedulePcmChunks(turnId);
          finishPcmStream(turnId);
        },
        onTurnDone: (payload) => {
          setErrorBanner(null);
          setConversationId(payload.conversation_id);
          setPendingAction(payload.pending_action);
          const targetId = activeVoiceMsgIdRef.current;
          if (targetId) {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === targetId
                  ? { ...m, content: payload.reply, isStreaming: false }
                  : m
              )
            );
          }
          activeVoiceMsgIdRef.current = null;
          setVoiceState((prev) => (
            prev === "speaking"
              ? "speaking"
              : (voiceSessionOpenRef.current ? "recording" : "idle")
          ));
        },
        onInterrupted: () => {
          stopAudioPlayback();
          const targetId = activeVoiceMsgIdRef.current;
          if (targetId) {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === targetId ? { ...m, isStreaming: false } : m
              )
            );
          }
          activeVoiceMsgIdRef.current = null;
          setVoiceState(voiceSessionOpenRef.current ? "recording" : "idle");
        },
        onError: (detail) => {
          setErrorBanner(detail);
          setVoiceState(voiceSessionOpenRef.current ? "recording" : "idle");
        },
      }, accessToken);
    }
    await wsClientRef.current.connect(conversationId);
    return wsClientRef.current;
  };

  const handleSendText = async (
    textToSend: string,
    confirmPending: boolean | null = null
  ) => {
    const trimmed = textToSend.trim();
    if (!trimmed || isStreaming) return;
    setErrorBanner(null);

    const userMsgId = `u_${Date.now()}`;
    const assistantMsgId = `a_${Date.now() + 1}`;
    setMessages((prev) => [
      ...prev,
      { id: userMsgId, role: "user", content: trimmed, mode: "text" },
      {
        id: assistantMsgId,
        role: "assistant",
        content: "",
        mode: "text",
        isStreaming: true,
      },
    ]);
    if (confirmPending === null) {
      setInput("");
    }
    setIsStreaming(true);

    try {
      await streamChat({
        message: trimmed,
        conversationId,
        accessToken,
        confirmPending,
        onDelta: (delta) => {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantMsgId ? { ...m, content: m.content + delta } : m
            )
          );
        },
        onDone: (payload) => {
          setConversationId(payload.conversation_id);
          setPendingAction(payload.pending_action);
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantMsgId
                ? { ...m, content: payload.reply, isStreaming: false }
                : m
            )
          );
        },
        onError: (detail) => {
          setErrorBanner(detail);
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantMsgId
                ? {
                    ...m,
                    content: detail || "Sorry, something went wrong. Please try again.",
                    isStreaming: false,
                  }
                : m
            )
          );
        },
      });
    } catch (err) {
      const detail = err instanceof Error ? err.message : "The connection failed. Please try again.";
      setErrorBanner(detail);
      setMessages((prev) => prev.map((m) => m.id === assistantMsgId
        ? { ...m, content: detail, isStreaming: false }
        : m));
    } finally {
      setIsStreaming(false);
    }
  };

  const stopVoiceSession = () => {
    if (!voiceSessionOpenRef.current) return;
    voiceSessionOpenRef.current = false;
    setVoiceSessionOpen(false);
    setVoiceState("idle");
    setLiveTranscript("");
    utteranceActiveRef.current = false;
    utteranceClosingRef.current = false;
    if (vadFrameRef.current !== null) {
      cancelAnimationFrame(vadFrameRef.current);
      vadFrameRef.current = null;
    }
    stopAudioPlayback();
    const activeVoiceMessageId = activeVoiceMsgIdRef.current;
    if (activeVoiceMessageId) {
      setMessages((prev) => prev.map((message) => (
        message.id === activeVoiceMessageId
          ? { ...message, isStreaming: false }
          : message
      )));
    }
    activeVoiceMsgIdRef.current = null;
    wsClientRef.current?.interrupt();
    wsClientRef.current?.close();
    wsClientRef.current = null;
    captureNodeRef.current?.disconnect();
    captureNodeRef.current = null;
    micStreamRef.current?.getTracks().forEach((track) => track.stop());
    micStreamRef.current = null;
    analyserRef.current = null;
    const audioContext = audioContextRef.current;
    audioContextRef.current = null;
    void audioContext?.close();
  };

  const handleMicToggle = async () => {
    setErrorBanner(null);
    if (voiceSessionOpenRef.current) {
      stopVoiceSession();
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      micStreamRef.current = stream;
      const audioContext = new AudioContext();
      audioContextRef.current = audioContext;
      await audioContext.resume();
      const client = await ensureVoiceClient();
      const source = audioContext.createMediaStreamSource(stream);
      const analyser = audioContext.createAnalyser();
      analyser.fftSize = 1024;
      source.connect(analyser);
      await audioContext.audioWorklet.addModule("/pcm16-capture.js");
      const captureNode = new AudioWorkletNode(audioContext, "pcm16-capture");
      captureNode.port.onmessage = (event: MessageEvent<ArrayBuffer>) => {
        if (!utteranceActiveRef.current || !(event.data instanceof ArrayBuffer)) return;
        client.sendPcmAudioChunk(pcmBufferToBase64(event.data));
      };
      source.connect(captureNode);
      captureNode.connect(audioContext.destination);
      captureNodeRef.current = captureNode;

      voiceSessionOpenRef.current = true;
      utteranceActiveRef.current = false;
      utteranceClosingRef.current = false;
      micStreamRef.current = stream;
      audioContextRef.current = audioContext;
      analyserRef.current = analyser;
      setVoiceSessionOpen(true);
      setVoiceState("recording");

      const samples = new Float32Array(analyser.fftSize);
      let noiseFloor = 0.004;
      let loudFrames = 0;
      let lastVoiceAt = 0;

      const beginUtterance = () => {
        if (utteranceActiveRef.current || utteranceClosingRef.current) return;
        utteranceActiveRef.current = true;
        utteranceVoicedMsRef.current = 0;
        lastVoiceAt = performance.now();
        lastMonitorAtRef.current = lastVoiceAt;
        client.speechStarted();
      };

      const finishUtterance = () => {
        if (!utteranceActiveRef.current) return;
        utteranceActiveRef.current = false;
        utteranceClosingRef.current = true;
        const tooShort = utteranceVoicedMsRef.current < MIN_UTTERANCE_VOICED_MS;
        if (!tooShort) setVoiceState("processing");
        if (tooShort) {
          client.discardAudio();
        } else {
          client.commitAudio(VOICE_END_SILENCE_MS);
          liveTranscriptRef.current = "";
        }
        if (voiceSessionOpenRef.current) setVoiceState("recording");
        utteranceClosingRef.current = false;
      };

      const monitorSpeech = () => {
        if (!voiceSessionOpenRef.current) return;
        analyser.getFloatTimeDomainData(samples);
        let sumSquares = 0;
        for (let i = 0; i < samples.length; i++) sumSquares += samples[i] * samples[i];
        const rms = Math.sqrt(sumSquares / samples.length);
        const now = performance.now();
        const elapsedSinceFrame = lastMonitorAtRef.current ? now - lastMonitorAtRef.current : 0;
        lastMonitorAtRef.current = now;
        const threshold = Math.max(0.012, noiseFloor * 2.6);

        if (rms >= threshold) {
          if (utteranceActiveRef.current) {
            lastVoiceAt = now;
            utteranceVoicedMsRef.current += elapsedSinceFrame;
          } else if (!utteranceClosingRef.current && ++loudFrames >= 2) {
            beginUtterance();
          }
        } else if (utteranceActiveRef.current) {
          if (now - lastVoiceAt >= VOICE_END_SILENCE_MS) finishUtterance();
        } else {
          loudFrames = 0;
          noiseFloor = noiseFloor * 0.95 + Math.min(rms, 0.02) * 0.05;
        }

        vadFrameRef.current = requestAnimationFrame(monitorSpeech);
      };
      vadFrameRef.current = requestAnimationFrame(monitorSpeech);
    } catch (err) {
      voiceSessionOpenRef.current = false;
      setVoiceSessionOpen(false);
      captureNodeRef.current?.disconnect();
      captureNodeRef.current = null;
      micStreamRef.current?.getTracks().forEach((track) => track.stop());
      micStreamRef.current = null;
      void audioContextRef.current?.close();
      audioContextRef.current = null;
      wsClientRef.current?.close();
      wsClientRef.current = null;
      setErrorBanner(
        err instanceof Error
          ? err.message
          : "Microphone access denied or WebSocket unavailable."
      );
      setVoiceState("idle");
    }
  };

  const handleLiveCallToggle = async () => {
    setErrorBanner(null);
    if (liveCallRef.current) {
      await liveCallRef.current.stop();
      return;
    }
    const client = new LiveCallClient({
      onTranscript: (_role, delta) => setLiveTranscript((prev) => (prev + delta).slice(-400)),
      onPending: setPendingAction,
      onEnded: () => {
        liveCallRef.current = null;
        setLiveCallOpen(false);
        setLiveTranscript("");
        setPendingAction(null);
      },
      onError: setErrorBanner,
    }, accessToken);
    liveCallRef.current = client;
    setLiveCallOpen(true);
    try {
      await client.start(conversationId);
    } catch (error) {
      liveCallRef.current = null;
      setLiveCallOpen(false);
      setErrorBanner(error instanceof Error ? error.message : "Could not start the live call.");
      await client.stop();
    }
  };

  const handleConfirmDecision = (confirm: boolean) => {
    if (liveCallRef.current) {
      void liveCallRef.current.confirm(confirm);
      return;
    }
    setPendingAction(null);
    void handleSendText(
      confirm ? "Confirm action" : "Cancel action",
      confirm
    );
  };

  const hasMessages = messages.length > 0;

  return (
    <div className="app-canvas">
      <main className="assistant-shell">
        <header className="shell-header">
          <div>
            <div className="clinic-brand">
              {clinic.logo_url && <img src={clinic.logo_url} alt={`${clinic.clinic_name} logo`} />}
              <div>
                <h1 className="brand-title">{clinic.clinic_name}</h1>
                <p className="brand-subtitle">Your AI-powered front desk officer.</p>
              </div>
            </div>
          </div>
          {onOpenWorkspace && <button type="button" className="portal-link" onClick={onOpenWorkspace}>Workspace</button>}
          {onOpenSettings && <button type="button" className="portal-link" onClick={onOpenSettings}>Clinic settings</button>}
          <button type="button" className="portal-link" onClick={onSignOut}>Sign out</button>
        </header>

        <section className="stage-card">
          <div className="ambient-glow" aria-hidden="true" />

          {!hasMessages ? (
            <div className="empty-state">
              <h2 className="hero-heading">How can I help you?</h2>
              <div className="chips-grid">
                {QUICK_CHIPS.map((chip) => (
                  <button
                    key={chip}
                    type="button"
                    className="prompt-chip"
                    onClick={() => void handleSendText(chip)}
                  >
                    {chip}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="message-feed" ref={feedRef}>
              {messages.map((msg) => (
                <div key={msg.id} className={`msg-row ${msg.role}`}>
                  <div className={`msg-bubble ${msg.role}`}>
                    {msg.mode === "voice" && (
                      <span className="mode-tag">
                        <Volume2 size={11} /> Voice
                      </span>
                    )}
                    <p>
                      {msg.content}
                      {msg.isStreaming && <span className="cursor-dot" />}
                    </p>
                  </div>
                </div>
              ))}

              {voiceState === "recording" && liveTranscript && (
                <div className="msg-row user">
                  <div className="msg-bubble user" style={{ opacity: 0.78 }}>
                    <span className="mode-tag">
                      <Volume2 size={11} /> Listening...
                    </span>
                    <p>
                      {liveTranscript}
                      <span className="cursor-dot" />
                    </p>
                  </div>
                </div>
              )}

              {pendingAction && (
                <ConfirmationCard
                  action={pendingAction}
                  disabled={isStreaming}
                  onDecision={handleConfirmDecision}
                />
              )}
            </div>
          )}

          {errorBanner && (
            <div className="error-pill" role="alert">
              {errorBanner}
            </div>
          )}

          <div className="composer-dock">
            <form
              className="text-composer"
              onSubmit={(e) => {
                e.preventDefault();
                void handleSendText(input);
              }}
            >
              <input
                type="text"
                className="composer-input"
                placeholder={
                  voiceSessionOpen
                    ? "Voice session open — speak naturally"
                    : "Ask something..."
                }
                value={input}
                onChange={(e) => setInput(e.target.value)}
                disabled={isStreaming || voiceSessionOpen}
              />
              {input.trim() && (
                <button
                  type="submit"
                  className="send-btn"
                  disabled={isStreaming}
                  aria-label="Send message"
                >
                  <ArrowUp size={16} />
                </button>
              )}
            </form>

            <button
              type="button"
              className={`mic-btn ${liveCallOpen ? "state-listening" : ""}`}
              onClick={() => void handleLiveCallToggle()}
              aria-label={liveCallOpen ? "End live call" : "Start live call (beta)"}
              title={liveCallOpen ? "End live call" : "Start live call (beta)"}
              disabled={voiceSessionOpen}
            >
              {liveCallOpen ? <X size={19} /> : <PhoneCall size={18} />}
            </button>
            <button
              type="button"
              className={`mic-btn state-${voiceState}`}
              onClick={() => void handleMicToggle()}
              aria-label={
                voiceSessionOpen ? "End voice session" : "Start voice session"
              }
              title={
                voiceSessionOpen ? "End voice session" : "Start voice session"
              }
            >
              {voiceSessionOpen ? (
                <X size={19} />
              ) : (
                <Mic size={18} />
              )}
            </button>
          </div>
        </section>
      </main>
    </div>
  );
}

export default FrontDesk;
