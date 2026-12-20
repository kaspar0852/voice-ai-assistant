import { useCallback, useEffect, useMemo, useState, type ReactElement, type ReactNode } from "react";
import { Button, Card, MessageBar, Spinner } from "@fluentui/react-components";
import { ArrowLeft, CalendarDays, CheckCircle2, Inbox as InboxIcon, MessageSquareText, Phone, Search, Settings, TriangleAlert, Trash2, BarChart3 } from "lucide-react";
import { PortalHeader } from "./AdminConsole";
import {
  cancelAppointment, deleteConversation, fetchAppointments, fetchConversation, fetchConversations, fetchInbox,
  fetchInsights, fetchSchedule, finishCallback, rescheduleAppointment,
  type Appointment, type ConversationDetail, type ConversationSummary, type Inbox, type Insights,
} from "../api/workspace";
import type { ClinicSettings } from "../types";

type Tab = "inbox" | "appointments" | "calls" | "insights";

const SERVICE_NAMES: Record<string, string> = { teeth_cleaning: "Teeth cleaning", checkup: "Checkup", whitening: "Whitening", filling: "Filling" };
const serviceName = (names: Record<string, string>, id: string) => names[id] ?? SERVICE_NAMES[id] ?? id.replace(/_/g, " ");
const OUTCOME_LABELS: Record<string, string> = { booked: "Booked", rescheduled: "Rescheduled", cancelled: "Cancelled", callback: "Callback" };
const CHANNEL_LABELS: Record<string, string> = { live: "Voice call", voice: "Voice (classic)", chat: "Chat" };

const isoToday = () => new Date().toISOString().slice(0, 10);
const isoPlus = (days: number) => new Date(Date.now() + days * 86400000).toISOString().slice(0, 10);
const prettyDate = (iso: string) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
const prettyTime = (hhmm: string) => { const [h, m] = hhmm.split(":").map(Number); return `${h % 12 || 12}${m ? `:${String(m).padStart(2, "0")}` : ""} ${h < 12 ? "AM" : "PM"}`; };
const prettyDuration = (seconds: number) => seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
const prettyStamp = (iso: string) => new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

export function Workspace({ token, email, role, clinic, onBack, onOpenSettings, onSignOut }: {
  token: string; email: string; role: string; clinic: ClinicSettings;
  onBack: () => void; onOpenSettings?: () => void; onSignOut: () => void;
}) {
  const isAdmin = role === "clinic_admin";
  const [tab, setTab] = useState<Tab>("inbox");
  const [inboxCount, setInboxCount] = useState(0);
  const serviceNames: Record<string, string> = Object.fromEntries((clinic.schedule_config?.services ?? []).map((item) => [item.id, item.name]));

  const tabs: { key: Tab; label: string; icon: ReactElement; adminOnly?: boolean }[] = [
    { key: "inbox", label: "Today's inbox", icon: <InboxIcon size={16} /> },
    { key: "appointments", label: "Appointments", icon: <CalendarDays size={16} /> },
    { key: "calls", label: "Calls", icon: <MessageSquareText size={16} />, adminOnly: true },
    { key: "insights", label: "Insights", icon: <BarChart3 size={16} />, adminOnly: true },
  ];

  return <div className={`portal-frame theme-${clinic.palette}`}>
    <PortalHeader title={clinic.clinic_name} subtitle="Clinic workspace" email={email} onSignOut={onSignOut} />
    <main className="portal-main workspace-main">
      <div className="workspace-topline">
        <Button appearance="subtle" icon={<ArrowLeft size={16} />} onClick={onBack}>Back to front desk</Button>
        {onOpenSettings && <Button appearance="subtle" icon={<Settings size={16} />} onClick={onOpenSettings}>Clinic settings</Button>}
      </div>
      <section className="portal-page-heading">
        <div><span className="portal-kicker">Front desk workspace</span><h1>What needs you today.</h1><p>See what the assistant handled and what is waiting for a person.</p></div>
      </section>
      <nav className="workspace-tabs" aria-label="Workspace sections">
        {tabs.filter((item) => !item.adminOnly || isAdmin).map((item) =>
          <button key={item.key} className={tab === item.key ? "active" : ""} onClick={() => setTab(item.key)}>
            {item.icon}{item.label}{item.key === "inbox" && inboxCount > 0 && <span className="tab-badge">{inboxCount}</span>}
          </button>)}
      </nav>
      {tab === "inbox" && <InboxTab token={token} serviceNames={serviceNames} onCount={setInboxCount} onOpenAppointments={() => setTab("appointments")} />}
      {tab === "appointments" && <AppointmentsTab token={token} serviceNames={serviceNames} />}
      {tab === "calls" && isAdmin && <CallsTab token={token} />}
      {tab === "insights" && isAdmin && <InsightsTab token={token} />}
    </main>
  </div>;
}

function InboxTab({ token, serviceNames, onCount, onOpenAppointments }: { token: string; serviceNames: Record<string, string>; onCount: (n: number) => void; onOpenAppointments: () => void }) {
  const [inbox, setInbox] = useState<Inbox | null>(null);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      const next = await fetchInbox(token);
      setInbox(next); setError("");
      onCount(next.counts.callbacks + next.counts.conflicts);
    } catch (e) { setError((e as Error).message); }
  }, [token, onCount]);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 30000);
    return () => window.clearInterval(timer);
  }, [load]);

  const markDone = async (id: number) => {
    setBusyId(id);
    try { await finishCallback(token, id); await load(); }
    catch (e) { setError((e as Error).message); }
    finally { setBusyId(null); }
  };

  if (!inbox && !error) return <Spinner label="Loading your inbox" />;
  return <div className="workspace-stack">
    {error && <MessageBar intent="error">{error}</MessageBar>}
    {inbox && <>
      <Card className="portal-card">
        <div className="section-title"><div><h2><Phone size={17} />People waiting for a call</h2><p>Urgent requests come first. Mark one done after you have called.</p></div></div>
        {inbox.callbacks.length === 0 ? <p className="empty-note"><CheckCircle2 size={14} /> Nobody is waiting for a call.</p> :
          <ul className="work-list">{inbox.callbacks.map((item) => <li key={item.callback_id} className={item.urgent ? "urgent" : ""}>
            <div className="work-main">
              <strong>{item.patient_name}{item.urgent && <span className="pill pill-urgent">Urgent</span>}{item.source === "sync_conflict" && <span className="pill pill-warn">Booking clash</span>}</strong>
              <span>{item.reason}</span>
              <small>{prettyStamp(item.created_at)}</small>
            </div>
            <a className="call-link" href={`tel:${item.patient_phone}`}><Phone size={14} />{item.patient_phone}</a>
            <Button appearance="secondary" disabled={busyId === item.callback_id} onClick={() => void markDone(item.callback_id)}>Mark done</Button>
          </li>)}</ul>}
      </Card>
      <Card className="portal-card">
        <div className="section-title"><div><h2><TriangleAlert size={17} />Calendar clashes</h2><p>These bookings overlap something on the clinic calendar. Call the patient, then move or cancel the booking.</p></div><Button appearance="subtle" onClick={onOpenAppointments}>Open appointments</Button></div>
        {inbox.conflicts.length === 0 ? <p className="empty-note"><CheckCircle2 size={14} /> No clashes.</p> :
          <ul className="work-list">{inbox.conflicts.map((item) => <li key={item.booking_id} className="urgent">
            <div className="work-main"><strong>{item.patient_name}</strong><span>{serviceName(serviceNames, item.service)}, {prettyDate(item.date)} at {prettyTime(item.time)}</span><small>{item.booking_id}</small></div>
            <a className="call-link" href={`tel:${item.patient_phone}`}><Phone size={14} />{item.patient_phone}</a>
          </li>)}</ul>}
        {inbox.pending_sync > 0 && <p className="empty-note">{inbox.pending_sync} booking{inbox.pending_sync === 1 ? " is" : "s are"} waiting to reach the calendar and will retry automatically.</p>}
      </Card>
    </>}
  </div>;
}

function AppointmentsTab({ token, serviceNames }: { token: string; serviceNames: Record<string, string> }) {
  const [from, setFrom] = useState(isoToday());
  const [to, setTo] = useState(isoPlus(14));
  const [query, setQuery] = useState("");
  const [includeCancelled, setIncludeCancelled] = useState(false);
  const [rows, setRows] = useState<Appointment[] | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [cancelTarget, setCancelTarget] = useState<Appointment | null>(null);
  const [moveTarget, setMoveTarget] = useState<Appointment | null>(null);
  const [moveDate, setMoveDate] = useState(isoPlus(1));
  const [moveTime, setMoveTime] = useState("");
  const [slots, setSlots] = useState<string[]>([]);
  const [closedReason, setClosedReason] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const result = await fetchAppointments(token, { from, to, q: query.trim(), includeCancelled });
      setRows(result.appointments); setError("");
    } catch (e) { setError((e as Error).message); setRows([]); }
  }, [token, from, to, query, includeCancelled]);

  useEffect(() => { const timer = window.setTimeout(() => void load(), 250); return () => window.clearTimeout(timer); }, [load]);

  useEffect(() => {
    if (!moveTarget || !moveDate) return;
    let current = true;
    fetchSchedule(token, moveDate).then((result) => {
      if (!current) return;
      const next = result.slots ?? [];
      setSlots(next); setClosedReason(result.closed_reason ?? "");
      setMoveTime((time) => next.includes(time) ? time : next[0] ?? "");
    }).catch((e) => setError((e as Error).message));
    return () => { current = false; };
  }, [token, moveTarget, moveDate]);

  const doCancel = async () => {
    if (!cancelTarget) return;
    setBusy(true);
    try { await cancelAppointment(token, cancelTarget.booking_id); setMessage(`Cancelled ${cancelTarget.patient_name}'s appointment.`); setCancelTarget(null); await load(); }
    catch (e) { setError((e as Error).message); setCancelTarget(null); }
    finally { setBusy(false); }
  };

  const doMove = async () => {
    if (!moveTarget || !moveTime) return;
    setBusy(true);
    try {
      await rescheduleAppointment(token, moveTarget.booking_id, moveDate, moveTime);
      setMessage(`Moved ${moveTarget.patient_name} to ${prettyDate(moveDate)} at ${prettyTime(moveTime)}.`);
      setMoveTarget(null); await load();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  return <Card className="portal-card">
    <div className="section-title"><div><h2><CalendarDays size={17} />Appointments</h2><p>Everything the assistant and your team have booked.</p></div></div>
    {error && <MessageBar intent="error">{error}</MessageBar>}
    {message && <MessageBar intent="success">{message}</MessageBar>}
    <div className="workspace-filters">
      <label>From<input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
      <label>To<input type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
      <label className="tenant-search"><Search size={16} /><input aria-label="Search appointments" placeholder="Search name or phone" value={query} onChange={(e) => setQuery(e.target.value)} /></label>
      <label className="check-filter"><input type="checkbox" checked={includeCancelled} onChange={(e) => setIncludeCancelled(e.target.checked)} />Show cancelled</label>
    </div>
    {rows === null ? <Spinner label="Loading appointments" /> : rows.length === 0 ? <p className="empty-note">No appointments in this range.</p> :
      <div className="tenant-table-wrap"><table className="tenant-table"><thead><tr><th>Date</th><th>Time</th><th>Patient</th><th>Phone</th><th>Service</th><th>Status</th><th className="table-actions-heading">Actions</th></tr></thead>
        <tbody>{rows.map((row) => <tr key={row.booking_id} className={row.status === "cancelled" ? "row-muted" : ""}>
          <td>{prettyDate(row.date)}</td><td>{prettyTime(row.time)}</td><td><strong>{row.patient_name}</strong></td>
          <td><a className="call-link" href={`tel:${row.patient_phone}`}>{row.patient_phone}</a></td>
          <td>{serviceName(serviceNames, row.service)}</td>
          <td>{row.status === "cancelled" ? <span className="pill">Cancelled</span> : row.sync_status === "conflict" ? <span className="pill pill-warn">Clash</span> : row.sync_status === "synced" ? <span className="pill pill-ok">Confirmed</span> : <span className="pill pill-wait">Reserved</span>}</td>
          <td className="row-actions">{row.status === "confirmed" && <>
            <Button appearance="subtle" size="small" onClick={() => { setMoveTarget(row); setMoveDate(row.date); setMoveTime(row.time); }}>Move</Button>
            <Button appearance="subtle" size="small" onClick={() => setCancelTarget(row)}>Cancel</Button></>}</td>
        </tr>)}</tbody></table></div>}
    {cancelTarget && <Dialog title={`Cancel ${cancelTarget.patient_name}'s appointment?`} confirmLabel="Cancel appointment" danger busy={busy} onConfirm={() => void doCancel()} onClose={() => setCancelTarget(null)}>
      <p>{serviceName(serviceNames, cancelTarget.service)} on {prettyDate(cancelTarget.date)} at {prettyTime(cancelTarget.time)}. The time becomes available again. This does not contact the patient, so call them if needed.</p></Dialog>}
    {moveTarget && <Dialog title={`Move ${moveTarget.patient_name}`} confirmLabel="Move appointment" busy={busy} onConfirm={() => void doMove()} onClose={() => setMoveTarget(null)}>
      <div className="move-fields"><label>New date<input type="date" value={moveDate} min={isoToday()} onChange={(e) => setMoveDate(e.target.value)} /></label>
        <label>New time<select value={moveTime} onChange={(e) => setMoveTime(e.target.value)}>{slots.map((slot) => <option key={slot} value={slot}>{prettyTime(slot)}</option>)}</select></label></div>
      <p>{closedReason || "The old time is released only if the new one is free."}</p></Dialog>}
  </Card>;
}

function CallsTab({ token }: { token: string }) {
  const [list, setList] = useState<ConversationSummary[] | null>(null);
  const [info, setInfo] = useState({ stored: true, days: 90 });
  const [outcome, setOutcome] = useState("");
  const [channel, setChannel] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<ConversationDetail | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ConversationDetail | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const result = await fetchConversations(token, { outcome, channel, q: query.trim() });
      setList(result.conversations); setInfo({ stored: result.transcripts_stored, days: result.retention_days }); setError("");
    } catch (e) { setError((e as Error).message); setList([]); }
  }, [token, outcome, channel, query]);

  useEffect(() => { const timer = window.setTimeout(() => void load(), 250); return () => window.clearTimeout(timer); }, [load]);

  const open = async (id: string) => {
    try { setSelected(await fetchConversation(token, id)); }
    catch (e) { setError((e as Error).message); }
  };

  const remove = async () => {
    if (!deleteTarget) return;
    setBusy(true);
    try { await deleteConversation(token, deleteTarget.id); setDeleteTarget(null); setSelected(null); await load(); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  return <div className="workspace-split">
    <Card className="portal-card">
      <div className="section-title"><div><h2><MessageSquareText size={17} />Call history</h2><p>{info.stored ? `Transcripts are kept for ${info.days} days, then deleted automatically.` : "Transcript text is switched off. Only call outcomes are kept."}</p></div></div>
      {error && <MessageBar intent="error">{error}</MessageBar>}
      <div className="workspace-filters">
        <label className="tenant-search"><Search size={16} /><input aria-label="Search transcripts" placeholder="Search what was said" value={query} onChange={(e) => setQuery(e.target.value)} /></label>
        <label>Result<select value={outcome} onChange={(e) => setOutcome(e.target.value)}><option value="">All</option><option value="booked">Booked</option><option value="rescheduled">Rescheduled</option><option value="cancelled">Cancelled</option><option value="callback">Callback</option><option value="none">No action</option></select></label>
        <label>Type<select value={channel} onChange={(e) => setChannel(e.target.value)}><option value="">All</option><option value="live">Voice call</option><option value="voice">Voice (classic)</option><option value="chat">Chat</option></select></label>
      </div>
      {list === null ? <Spinner label="Loading calls" /> : list.length === 0 ? <p className="empty-note">No calls match yet.</p> :
        <ul className="call-list">{list.map((item) => <li key={item.id}><button className={selected?.id === item.id ? "active" : ""} onClick={() => void open(item.id)}>
          <span><strong>{prettyStamp(item.started_at)}</strong><small>{CHANNEL_LABELS[item.channel] ?? item.channel} · {prettyDuration(item.duration_seconds)} · {item.turns} turn{item.turns === 1 ? "" : "s"}</small></span>
          <span className="outcome-chips">{item.outcomes.length === 0 ? <span className="pill">No action</span> : item.outcomes.map((o) => <span key={o} className="pill pill-ok">{OUTCOME_LABELS[o] ?? o}</span>)}</span>
        </button></li>)}</ul>}
    </Card>
    <Card className="portal-card transcript-card">
      {!selected ? <p className="empty-note">Choose a call to read what was said.</p> : <>
        <div className="section-title"><div><h2>{prettyStamp(selected.started_at)}</h2><p>{CHANNEL_LABELS[selected.channel] ?? selected.channel} · {prettyDuration(selected.duration_seconds)}</p></div>
          <Button appearance="subtle" icon={<Trash2 size={15} />} onClick={() => setDeleteTarget(selected)}>Delete</Button></div>
        {selected.messages.length === 0 ? <p className="empty-note">No transcript was stored for this call.</p> :
          <ol className="transcript">{selected.messages.map((m, index) => <li key={index} className={m.role}><small>{m.role === "user" ? "Patient" : "Assistant"}</small><p>{m.text}</p></li>)}</ol>}
      </>}
    </Card>
    {deleteTarget && <Dialog title="Delete this call record?" confirmLabel="Delete call" danger busy={busy} onConfirm={() => void remove()} onClose={() => setDeleteTarget(null)}>
      <p>The transcript is removed for good. This cannot be undone.</p></Dialog>}
  </div>;
}

function InsightsTab({ token }: { token: string }) {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<Insights | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    setData(null);
    fetchInsights(token, days).then((result) => { setData(result); setError(""); }).catch((e) => setError((e as Error).message));
  }, [token, days]);

  const cards = useMemo(() => data ? [
    { label: "Conversations", value: data.calls.conversations },
    { label: "Bookings made", value: data.calls.outcomes.booked },
    { label: "Moved", value: data.calls.outcomes.rescheduled },
    { label: "Cancelled", value: data.calls.outcomes.cancelled },
    { label: "Callbacks requested", value: data.calls.outcomes.callback },
    { label: "Answered, no action", value: data.calls.no_action },
    { label: "Average length", value: prettyDuration(data.calls.average_seconds) },
    { label: "Callbacks waiting now", value: data.open_callbacks },
    ...(data.appointments ? [{ label: "Appointments today", value: data.appointments.today }, { label: "Next 7 days", value: data.appointments.next_7_days }] : []),
  ] : [], [data]);

  return <Card className="portal-card">
    <div className="section-title"><div><h2><BarChart3 size={17} />Insights</h2><p>A simple view of what the assistant handled.</p></div>
      <select aria-label="Time range" value={days} onChange={(e) => setDays(Number(e.target.value))}><option value={7}>Last 7 days</option><option value={30}>Last 30 days</option><option value={90}>Last 90 days</option></select></div>
    {error && <MessageBar intent="error">{error}</MessageBar>}
    {!data && !error ? <Spinner label="Loading insights" /> : <div className="stat-grid">{cards.map((c) => <div key={c.label} className="stat-card"><strong>{c.value}</strong><span>{c.label}</span></div>)}</div>}
  </Card>;
}

function Dialog({ title, children, confirmLabel, danger, busy, onConfirm, onClose }: {
  title: string; children: ReactNode; confirmLabel: string; danger?: boolean; busy: boolean; onConfirm: () => void; onClose: () => void;
}) {
  return <div className="dialog-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
    <section className="delete-dialog" role="alertdialog" aria-modal="true" aria-label={title}>
      <h2>{title}</h2>{children}
      <div><Button appearance="secondary" disabled={busy} onClick={onClose}>Keep</Button>
        <Button className={danger ? "confirm-delete" : ""} appearance={danger ? "secondary" : "primary"} disabled={busy} onClick={onConfirm}>{busy ? "Working…" : confirmLabel}</Button></div>
    </section>
  </div>;
}
