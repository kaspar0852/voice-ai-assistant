import { useEffect, useState } from "react";
import { Button, Card, MessageBar, Spinner } from "@fluentui/react-components";
import { Check, Clock, MessageSquareText, Plus, Trash2 } from "lucide-react";
import { saveClinicSettings } from "../api/portal";
import { askTestAssistant, fetchOutsideHours, fetchSchedule, type Appointment } from "../api/workspace";
import type { ClinicSettings, ScheduleConfig, Weekday } from "../types";

const DAYS: [Weekday, string][] = [
  ["mon", "Monday"], ["tue", "Tuesday"], ["wed", "Wednesday"], ["thu", "Thursday"],
  ["fri", "Friday"], ["sat", "Saturday"], ["sun", "Sunday"],
];

function serviceId(name: string, taken: string[]): string {
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 36) || "service";
  let id = base;
  for (let n = 2; taken.includes(id); n += 1) id = `${base}_${n}`;
  return id;
}

function errorText(error: unknown): string {
  const failure = error as Error & { payload?: { detail?: { msg?: string; loc?: string[] }[] } };
  const detail = failure.payload?.detail;
  return Array.isArray(detail) && detail[0]?.msg ? detail[0].msg.replace("Value error, ", "") : failure.message;
}

export function ScheduleSettings({ token, onClinicChange }: { token: string; onClinicChange: (clinic: ClinicSettings) => void }) {
  const [config, setConfig] = useState<ScheduleConfig | null>(null);
  const [newIds, setNewIds] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [outside, setOutside] = useState<Appointment[]>([]);

  useEffect(() => {
    fetchSchedule(token).then((result) => setConfig(result.schedule)).catch((e) => setError((e as Error).message));
  }, [token]);

  if (!config) return error ? <MessageBar intent="error">{error}</MessageBar> : <Spinner label="Loading hours and services" />;

  const change = (patch: Partial<ScheduleConfig>) => { setConfig({ ...config, ...patch }); setMessage(""); };
  const setDay = (day: Weekday, ranges: ScheduleConfig["weekly"][Weekday]) => change({ weekly: { ...config.weekly, [day]: ranges } });

  const save = async () => {
    setBusy(true); setError(""); setMessage("");
    try {
      const taken = config.services.filter((item) => !newIds.includes(item.id)).map((item) => item.id);
      const services = config.services.map((item) => {
        if (!newIds.includes(item.id)) return item;
        const id = serviceId(item.name, taken);
        taken.push(id);
        return { ...item, id };
      });
      const next = { ...config, services, closed_dates: config.closed_dates.filter((item) => item.date) };
      onClinicChange(await saveClinicSettings(token, { schedule_config: next }));
      setConfig(next); setNewIds([]); setMessage("Hours and services are saved. New calls use them now.");
      try { setOutside((await fetchOutsideHours(token)).appointments); }
      catch (e) { setError(`Saved, but existing bookings could not be checked: ${(e as Error).message}`); }
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  };

  return <div className="workspace-stack schedule-settings">
    <Card className="portal-card">
      <div className="section-title"><div><h2><Clock size={17} />Opening hours</h2><p>Add a second range for a day with a lunch break. A day with no range is closed.</p></div>
        <label>Appointment length<select value={config.slot_minutes} onChange={(e) => change({ slot_minutes: Number(e.target.value) as ScheduleConfig["slot_minutes"] })}>
          {[30, 45, 60].map((n) => <option key={n} value={n}>{n} minutes</option>)}</select></label>
      </div>
      {DAYS.map(([day, label]) => <div className="schedule-row" key={day}>
        <strong>{label}</strong>
        {config.weekly[day].length === 0 && <span className="empty-note">Closed</span>}
        {config.weekly[day].map((range, index) => <span className="schedule-range" key={index}>
          {(["start", "end"] as const).map((edge) => <input key={edge} type="time" aria-label={`${label} ${edge}`} value={range[edge]}
            onChange={(e) => setDay(day, config.weekly[day].map((item, i) => i === index ? { ...item, [edge]: e.target.value } : item))} />)}
          <Button appearance="subtle" size="small" aria-label={`Remove ${label} range`} icon={<Trash2 size={13} />} onClick={() => setDay(day, config.weekly[day].filter((_, i) => i !== index))} />
        </span>)}
        {config.weekly[day].length < 3 && <Button appearance="subtle" size="small" icon={<Plus size={13} />} onClick={() => setDay(day, [...config.weekly[day], { start: "09:00", end: "17:00" }])}>Add</Button>}
      </div>)}
    </Card>
    <Card className="portal-card">
      <div className="section-title"><div><h2>Closed dates</h2><p>Holidays and days off. Nobody can book these.</p></div>
        <Button appearance="secondary" icon={<Plus size={14} />} onClick={() => change({ closed_dates: [...config.closed_dates, { date: "", name: "" }] })}>Add date</Button></div>
      {config.closed_dates.length === 0 && <p className="empty-note">No closed dates yet.</p>}
      {config.closed_dates.map((closed, index) => <div className="schedule-row" key={index}>
        <input type="date" aria-label="Closed date" value={closed.date} onChange={(e) => change({ closed_dates: config.closed_dates.map((item, i) => i === index ? { ...item, date: e.target.value } : item) })} />
        <input aria-label="Reason" placeholder="Reason, such as Christmas Day" maxLength={60} value={closed.name} onChange={(e) => change({ closed_dates: config.closed_dates.map((item, i) => i === index ? { ...item, name: e.target.value } : item) })} />
        <Button appearance="subtle" size="small" aria-label="Remove closed date" icon={<Trash2 size={13} />} onClick={() => change({ closed_dates: config.closed_dates.filter((_, i) => i !== index) })} />
      </div>)}
    </Card>
    <Card className="portal-card">
      <div className="section-title"><div><h2>Services and prices</h2><p>The assistant offers only these and quotes the price as written.</p></div>
        <Button appearance="secondary" icon={<Plus size={14} />} onClick={() => {
          const id = `new_${Date.now()}`;
          setNewIds([...newIds, id]); change({ services: [...config.services, { id, name: "", price: "" }] });
        }}>Add service</Button></div>
      {config.services.map((service, index) => <div className="schedule-row" key={service.id}>
        {(["name", "price"] as const).map((field) => <input key={field} aria-label={`Service ${field}`} placeholder={field === "name" ? "Service name" : "Price, such as $95"} value={service[field]}
          maxLength={field === "name" ? 60 : 80} onChange={(e) => change({ services: config.services.map((item, i) => i === index ? { ...item, [field]: e.target.value } : item) })} />)}
        <Button appearance="subtle" size="small" aria-label="Remove service" icon={<Trash2 size={13} />} onClick={() => change({ services: config.services.filter((_, i) => i !== index) })} />
      </div>)}
    </Card>
    {error && <MessageBar intent="error">{error}</MessageBar>}
    {message && <MessageBar intent="success">{message}</MessageBar>}
    {outside.length > 0 && <MessageBar intent="warning">
      {outside.length} booking{outside.length === 1 ? " is" : "s are"} now outside your hours. Nothing was cancelled, so call these patients:{" "}
      {outside.map((item) => `${item.patient_name} (${item.date} ${item.time}, ${item.patient_phone})`).join("; ")}
    </MessageBar>}
    <div><Button appearance="primary" icon={<Check size={16} />} disabled={busy} onClick={() => void save()}>Save hours and services</Button></div>
    <TestAssistant token={token} />
  </div>;
}

function TestAssistant({ token }: { token: string }) {
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [turns, setTurns] = useState<{ role: string; text: string }[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const ask = async () => {
    const text = draft.trim();
    if (!text || busy) return;
    setBusy(true); setError(""); setDraft("");
    setTurns((list) => [...list, { role: "You", text }]);
    try {
      const result = await askTestAssistant(token, text, conversationId);
      setConversationId(result.conversation_id);
      setTurns((list) => [...list, { role: "Assistant", text: result.reply }]);
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  return <Card className="portal-card">
    <div className="section-title"><div><h2><MessageSquareText size={17} />Test the assistant</h2><p>Uses your saved settings. Nothing is booked, changed or recorded. Each message costs the same as a chat message.</p></div>
      {turns.length > 0 && <Button appearance="subtle" onClick={() => { setTurns([]); setConversationId(null); }}>Start over</Button>}</div>
    {turns.map((turn, index) => <p className="test-turn" key={index}><strong>{turn.role}:</strong> {turn.text}</p>)}
    {busy && <Spinner size="tiny" label="Thinking" />}
    {error && <MessageBar intent="error">{error}</MessageBar>}
    <form className="schedule-row" onSubmit={(e) => { e.preventDefault(); void ask(); }}>
      <input aria-label="Test message" placeholder="Can I book a checkup on December 25 at 10?" maxLength={500} value={draft} onChange={(e) => setDraft(e.target.value)} />
      <Button type="submit" appearance="primary" disabled={busy || !draft.trim()}>Send</Button>
    </form>
  </Card>;
}
