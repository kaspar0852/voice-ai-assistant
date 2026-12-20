import { useState, type ChangeEvent } from "react";
import { Button, Card, Field, Input, MessageBar } from "@fluentui/react-components";
import { ArrowLeft, Check, Palette, Upload } from "lucide-react";
import { saveClinicSettings, uploadClinicLogo } from "../api/portal";
import type { ClinicSettings } from "../types";
import { PortalHeader, VoiceSelect } from "./AdminConsole";
import { ScheduleSettings } from "./ScheduleSettings";

const PALETTES: ClinicSettings["palette"][] = ["ocean", "sage", "rose", "slate"];

export function ClinicSettingsPage({
  token, email, clinic, onClinicChange, onBack, onSignOut,
}: {
  token: string;
  email: string;
  clinic: ClinicSettings;
  onClinicChange: (clinic: ClinicSettings) => void;
  onBack: () => void;
  onSignOut: () => void;
}) {
  const [palette, setPalette] = useState(clinic.palette);
  const [voice, setVoice] = useState(clinic.voice_id);
  const [timezone, setTimezone] = useState(clinic.timezone);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  const save = async () => {
    setBusy(true); setError(""); setMessage("");
    try {
      const updated = await saveClinicSettings(token, { palette, voice_id: voice, timezone });
      onClinicChange(updated); setMessage("Your clinic preferences are saved.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const upload = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    setBusy(true); setError(""); setMessage("");
    try {
      const updated = await uploadClinicLogo(token, file);
      onClinicChange(updated); setMessage("Your clinic logo has been updated.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); event.target.value = ""; }
  };

  return <div className={`portal-frame theme-${clinic.palette}`}>
    <PortalHeader title={clinic.clinic_name} subtitle="Clinic workspace" email={email} onSignOut={onSignOut} />
    <main className="portal-main settings-main">
      <Button appearance="subtle" icon={<ArrowLeft size={16} />} onClick={onBack}>Back to front desk</Button>
      <section className="portal-page-heading settings-heading">
        <div><span className="portal-kicker">Workspace preferences</span><h1>Make it yours.</h1><p>Set your hours and services, and how your front desk looks and sounds.</p></div>
      </section>
      {error && <MessageBar intent="error">{error}</MessageBar>}
      {message && <MessageBar intent="success">{message}</MessageBar>}
      <div className="settings-grid">
        <Card className="portal-card branding-card">
          <div className="section-title"><div><h2>Clinic identity</h2><p>Your logo appears in the assistant workspace.</p></div><Palette size={19} /></div>
          <div className="logo-preview-row">
            {clinic.logo_url ? <img src={clinic.logo_url} alt={`${clinic.clinic_name} logo`} /> : <div className="logo-placeholder"><Palette size={21} /></div>}
            <div><strong>{clinic.clinic_name}</strong><small>{clinic.tenant_id}</small></div>
            <label className="file-button"><Upload size={15} /> Change logo<input type="file" accept="image/png,image/jpeg,image/webp" onChange={upload} /></label>
          </div>
          <p className="field-help">PNG, JPG, or WebP. Keep it under 2 MB for a quick load.</p>
          <div className="palette-options">
            <span className="input-label">Color palette</span>
            <div className="palette-grid">{PALETTES.map((option) => <button type="button" key={option}
              aria-pressed={palette === option} className={`palette-choice palette-${option} ${palette === option ? "chosen" : ""}`}
              onClick={() => setPalette(option)}>
              <span className="palette-swatch"><i /><i /><i /></span>
              <span>{option[0].toUpperCase() + option.slice(1)}</span>
              {palette === option && <Check size={15} />}
            </button>)}</div>
          </div>
        </Card>
        <Card className="portal-card voice-card">
          <div className="section-title"><div><h2>Assistant voice</h2><p>Pick the voice patients will hear during spoken replies.</p></div></div>
          <VoiceSelect value={voice} onChange={setVoice} />
          <div className="voice-preview"><span className="voice-wave"><i /><i /><i /><i /><i /></span><p>Voice preview can be added after the service is connected to the clinic’s voice setting.</p></div>
          <Field label="Clinic time zone" hint="Used when the assistant interprets dates and appointment times.">
            <Input value={timezone} onChange={(_, data) => setTimezone(data.value)} />
          </Field>
          <Button appearance="primary" icon={<Check size={16} />} onClick={() => void save()} disabled={busy}>Save preferences</Button>
        </Card>
      </div>
      <ScheduleSettings token={token} onClinicChange={onClinicChange} />
    </main>
  </div>;
}

