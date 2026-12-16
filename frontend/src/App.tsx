import { useEffect, useState, type FormEvent } from "react";
import {
  Button, Card, CardHeader, Field, FluentProvider, Input, MessageBar,
  Spinner, webLightTheme,
} from "@fluentui/react-components";
import { ArrowRight, ShieldCheck, Sparkles } from "lucide-react";
import { FrontDesk } from "./FrontDesk";
import { AdminConsole } from "./portal/AdminConsole";
import { ClinicSettingsPage } from "./portal/ClinicSettingsPage";
import { Workspace } from "./portal/Workspace";
import {
  fetchPublicClinic, login as loginRequest, logout, restoreSession,
} from "./api/portal";
import type { AuthSession, ClinicSettings, UserProfile } from "./types";

type Page = "login" | "admin" | "settings" | "frontdesk" | "workspace";
type LoginError = Error & { payload?: any };

const EMPTY_CLINIC: ClinicSettings = {
  tenant_id: "", clinic_name: "Bright Smile Dental Clinic", timezone: "America/New_York",
  palette: "ocean", voice_id: "alloy", logo_url: null, is_active: true,
};

function pageFor(user: UserProfile): Page {
  if (user.role === "system_admin") return "admin";
  if (user.role === "clinic_admin") return "settings";
  return "frontdesk";
}

export function App() {
  const [session, setSession] = useState<AuthSession | null>(null);
  const [clinic, setClinic] = useState<ClinicSettings>(EMPTY_CLINIC);
  const [page, setPage] = useState<Page>("login");
  const [booting, setBooting] = useState(true);

  useEffect(() => {
    let active = true;
    void restoreSession().then(async (restored) => {
      if (!active) return;
      if (!restored) {
        setBooting(false);
        return;
      }
      setSession(restored);
      setPage(pageFor(restored.user));
      if (restored.user.tenant_id) {
        try { setClinic(await fetchPublicClinic(restored.user.tenant_id)); }
        catch { setClinic({ ...EMPTY_CLINIC, tenant_id: restored.user.tenant_id }); }
      }
      setBooting(false);
    }).catch(() => setBooting(false));
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!session) return;
    const timer = window.setTimeout(() => {
      void restoreSession().then((refreshed) => {
        if (refreshed) setSession(refreshed);
        else { setSession(null); setPage("login"); }
      }).catch(() => { setSession(null); setPage("login"); });
    }, 8 * 60 * 1000);
    return () => window.clearTimeout(timer);
  }, [session?.access_token]);

  const handleLogin = async (email: string, password: string, tenantId?: string) => {
    const next = await loginRequest(email, password, tenantId);
    setSession(next);
    setPage(pageFor(next.user));
    if (next.user.tenant_id) {
      const config = await fetchPublicClinic(next.user.tenant_id);
      setClinic(config);
    } else {
      setClinic(EMPTY_CLINIC);
    }
  };

  const signOut = async () => {
    try { await logout(); } catch { /* Clear the local session even if the service cannot be reached. */ }
    setSession(null);
    setClinic(EMPTY_CLINIC);
    setPage("login");
  };

  if (booting) {
    return <FluentProvider theme={webLightTheme}><div className="portal-loading"><Spinner label="Restoring your session" /></div></FluentProvider>;
  }

  if (!session) {
    return <FluentProvider theme={webLightTheme}><LoginPage onLogin={handleLogin} /></FluentProvider>;
  }

  if (session.user.role === "system_admin") {
    return <FluentProvider theme={webLightTheme}>
      <AdminConsole session={session} onSignOut={signOut} />
    </FluentProvider>;
  }

  if (page === "workspace") {
    return <FluentProvider theme={webLightTheme}>
      <Workspace token={session.access_token} email={session.user.email} role={session.user.role} clinic={clinic}
        onBack={() => setPage("frontdesk")} onSignOut={signOut}
        onOpenSettings={session.user.role === "clinic_admin" ? () => setPage("settings") : undefined} />
    </FluentProvider>;
  }

  if (page === "settings" && session.user.role === "clinic_admin") {
    return <FluentProvider theme={webLightTheme}>
      <ClinicSettingsPage token={session.access_token} email={session.user.email} clinic={clinic} onClinicChange={setClinic}
        onBack={() => setPage("frontdesk")} onSignOut={signOut} />
    </FluentProvider>;
  }

  return <FluentProvider theme={webLightTheme}>
    <div className={`tenant-theme theme-${clinic.palette}`}>
      <FrontDesk accessToken={session.access_token} clinic={clinic}
        onSignOut={signOut}
        onOpenWorkspace={() => setPage("workspace")}
        onOpenSettings={session.user.role === "clinic_admin" ? () => setPage("settings") : undefined} />
    </div>
  </FluentProvider>;
}

function LoginPage({ onLogin }: { onLogin: (email: string, password: string, tenantId?: string) => Promise<void> }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [tenantId, setTenantId] = useState("");
  const [tenantOptions, setTenantOptions] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setLoading(true);
    setError("");
    try {
      await onLogin(email, password, tenantId || undefined);
    } catch (reason) {
      const failure = reason as LoginError;
      const options = failure.payload?.detail?.tenant_ids;
      if (Array.isArray(options)) {
        setTenantOptions(options);
        if (options.length) setTenantId(options[0]);
        setError("Choose the clinic you want to open, then sign in again.");
      } else {
        setError(failure.message || "Sign in failed. Check your details and try again.");
      }
    } finally {
      setLoading(false);
    }
  };

  return <main className="portal-login">
    <section className="login-story">
      <div className="story-top"><div className="portal-mark"><Sparkles size={19} /></div><span>Bright Smile</span></div>
      <div className="story-copy">
        <p className="portal-kicker">Clinic operations, together</p>
        <h1>Welcome to a calmer front desk.</h1>
        <p>Sign in to manage your clinic workspace, configure your assistant, or oversee clinic accounts.</p>
      </div>
      <div className="story-note"><ShieldCheck size={18} /><span>One secure sign-in for clinic teams and administrators</span></div>
    </section>
    <section className="login-panel">
      <Card className="login-card">
        <CardHeader header={<div><h2>Sign in</h2><p>Use the account provided by your administrator.</p></div>} />
        <form className="portal-form" onSubmit={submit}>
          {error && <MessageBar intent="error">{error}</MessageBar>}
          <Field label="Work email" required>
            <Input type="email" autoComplete="username" value={email} onChange={(_, data) => setEmail(data.value)} />
          </Field>
          <Field label="Password" required>
            <Input type="password" autoComplete="current-password" value={password} onChange={(_, data) => setPassword(data.value)} />
          </Field>
          {tenantOptions.length > 0 && <Field label="Clinic workspace" required>
            <select value={tenantId} onChange={(event) => setTenantId(event.target.value)}>
              {tenantOptions.map((id) => <option key={id} value={id}>{id}</option>)}
            </select>
          </Field>}
          <Button type="submit" appearance="primary" disabled={loading || !email || !password} icon={<ArrowRight size={16} />}>
            {loading ? "Signing in…" : "Continue"}
          </Button>
          <p className="login-footnote">Need access? Ask your clinic administrator to create your account.</p>
        </form>
      </Card>
      <span className="login-privacy">Your clinic workspace is available only to assigned team members.</span>
    </section>
  </main>;
}

export default App;
