import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Button, Card, Field, Input, MessageBar, Spinner } from "@fluentui/react-components";
import { ArrowDown, ArrowUp, Building2, ChevronLeft, ChevronRight, Eye, LogOut, MoreHorizontal, Pencil, Plus, Save, Search, Trash2, Upload, Users } from "lucide-react";
import {
  createTenant, createTenantUser, listTenantUsers,
  listTenants, setTenantUserActive, updateTenant, uploadTenantLogo,
} from "../api/portal";
import type { AuthSession, ClinicSettings, UserProfile } from "../types";

const PALETTES = ["ocean", "sage", "rose", "slate"] as const;
const VOICES = ["alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse", "marin", "cedar"];

export function AdminConsole({ session, onSignOut }: { session: AuthSession; onSignOut: () => void }) {
  const [tenants, setTenants] = useState<ClinicSettings[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [users, setUsers] = useState<UserProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [clinicName, setClinicName] = useState("");
  const [newClinicName, setNewClinicName] = useState("");
  const [tenantId, setTenantId] = useState("");
  const [newTimezone, setNewTimezone] = useState("America/New_York");
  const [newPalette, setNewPalette] = useState<ClinicSettings["palette"]>("ocean");
  const [newVoice, setNewVoice] = useState("alloy");
  const [timezone, setTimezone] = useState("America/New_York");
  const [palette, setPalette] = useState<ClinicSettings["palette"]>("ocean");
  const [voice, setVoice] = useState("alloy");
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteName, setInviteName] = useState("");
  const [invitePassword, setInvitePassword] = useState("");
  const [inviteRole, setInviteRole] = useState<"clinic_admin" | "clinic_user">("clinic_admin");
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<{ key: "clinic_name" | "tenant_id" | "timezone" | "is_active" | "created_at"; direction: "asc" | "desc" }>({ key: "clinic_name", direction: "asc" });
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(5);
  const [deleteTarget, setDeleteTarget] = useState<ClinicSettings | null>(null);
  const [route, setRoute] = useState(window.location.pathname);
  const selectedFromRoute = decodeURIComponent(route.match(/^\/admin\/clinics\/([^/]+)/)?.[1] || "");
  const activeId = selectedFromRoute || selectedId;
  const selected = useMemo(() => tenants.find((tenant) => tenant.tenant_id === activeId) || null, [tenants, activeId]);
  const visibleTenants = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const filtered = tenants.filter((tenant) => !needle || `${tenant.clinic_name} ${tenant.tenant_id} ${tenant.timezone}`.toLowerCase().includes(needle));
    return filtered.sort((a, b) => {
      const left = a[sort.key] ?? "";
      const right = b[sort.key] ?? "";
      const comparison = typeof left === "boolean" ? Number(left) - Number(right) : String(left).localeCompare(String(right), undefined, { numeric: true });
      return sort.direction === "asc" ? comparison : -comparison;
    });
  }, [tenants, query, sort]);
  const pageCount = Math.max(1, Math.ceil(visibleTenants.length / pageSize));
  const pageTenants = visibleTenants.slice((page - 1) * pageSize, page * pageSize);

  useEffect(() => { setPage(1); }, [query, pageSize]);

  useEffect(() => {
    const onPopState = () => setRoute(window.location.pathname);
    window.addEventListener("popstate", onPopState);
    if (window.location.pathname === "/" || window.location.pathname === "/admin") {
      window.history.replaceState({}, "", "/admin/clinics");
      setRoute("/admin/clinics");
    }
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const navigate = (path: string) => {
    window.history.pushState({}, "", path);
    setRoute(path);
  };

  const setSortKey = (key: typeof sort.key) => {
    setSort((current) => current.key === key ? { key, direction: current.direction === "asc" ? "desc" : "asc" } : { key, direction: "asc" });
  };

  const goToClinic = (tenant: ClinicSettings, page: "view" | "edit" | "team" = "view") => {
    setSelectedId(tenant.tenant_id);
    navigate(page === "view" ? `/admin/clinics/${encodeURIComponent(tenant.tenant_id)}` : `/admin/clinics/${encodeURIComponent(tenant.tenant_id)}/${page}`);
  };

  const loadTenants = async () => {
    const rows = await listTenants(session.access_token);
    setTenants(rows);
    if (!selectedId && rows.length) setSelectedId(rows[0].tenant_id);
  };

  useEffect(() => {
    void loadTenants().catch((e) => setError(e.message)).finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (!selected) return;
    setClinicName(selected.clinic_name);
    setTimezone(selected.timezone);
    setPalette(selected.palette);
    setVoice(selected.voice_id);
    void listTenantUsers(session.access_token, selected.tenant_id).then(setUsers).catch((e) => setError(e.message));
  }, [selectedId, tenants]);

  const create = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setError(""); setNotice("");
    try {
      const created = await createTenant(session.access_token, {
        clinic_name: newClinicName, tenant_id: tenantId, timezone: newTimezone, palette: newPalette, voice_id: newVoice,
      });
      const rows = await listTenants(session.access_token);
      setTenants(rows); setSelectedId(created.tenant_id); setNotice(`${created.clinic_name} is ready for setup.`); navigate(`/admin/clinics/${encodeURIComponent(created.tenant_id)}`);
      setNewClinicName(""); setTenantId("");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const saveTenant = async () => {
    if (!selected) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const updated = await updateTenant(session.access_token, selected.tenant_id, {
        clinic_name: clinicName, timezone, palette, voice_id: voice,
      });
      setTenants((rows) => rows.map((row) => row.tenant_id === updated.tenant_id ? updated : row));
      setNotice("Clinic settings saved.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const toggleActive = async () => {
    if (!selected) return;
    setBusy(true); setError("");
    try {
      const updated = await updateTenant(session.access_token, selected.tenant_id, { is_active: !selected.is_active });
      setTenants((rows) => rows.map((row) => row.tenant_id === updated.tenant_id ? updated : row));
      setNotice(updated.is_active ? "Clinic access restored." : "Clinic access paused.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const deleteClinic = async () => {
    if (!deleteTarget) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const updated = await updateTenant(session.access_token, deleteTarget.tenant_id, { is_active: false });
      setTenants((rows) => rows.map((row) => row.tenant_id === updated.tenant_id ? updated : row));
      setNotice(`${updated.clinic_name} access is paused. The clinic and its data remain available in the paused list.`);
      setDeleteTarget(null);
      navigate("/admin/clinics");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const invite = async (event: FormEvent) => {
    event.preventDefault(); if (!selected) return;
    setBusy(true); setError(""); setNotice("");
    try {
      await createTenantUser(session.access_token, selected.tenant_id, {
        email: inviteEmail, full_name: inviteName, password: invitePassword, role: inviteRole,
      });
      setUsers(await listTenantUsers(session.access_token, selected.tenant_id));
      setInviteEmail(""); setInviteName(""); setInvitePassword("");
      setNotice("Clinic account created.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const uploadLogo = async (file?: File) => {
    if (!selected || !file) return;
    setBusy(true); setError("");
    try {
      const updated = await uploadTenantLogo(session.access_token, selected.tenant_id, file);
      setTenants((rows) => rows.map((row) => row.tenant_id === updated.tenant_id ? updated : row));
      setNotice("Clinic logo uploaded.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const toggleUser = async (person: UserProfile) => {
    if (!selected) return;
    setBusy(true); setError("");
    try {
      await setTenantUserActive(session.access_token, selected.tenant_id, person.id, person.is_active === false);
      setUsers(await listTenantUsers(session.access_token, selected.tenant_id));
      setNotice(person.is_active === false ? "Account access restored." : "Account access paused.");
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };

  const isDirectory = route === "/admin/clinics" || route === "/admin" || route === "/";
  const isNewClinic = route === "/admin/clinics/new";
  const isEditClinic = route.endsWith("/edit");
  const isTeamPage = route.endsWith("/team");

  return <div className="portal-frame admin-frame">
    <PortalHeader title="Clinic administration" subtitle="Manage clinic workspaces and access" email={session.user.email} onSignOut={onSignOut} />
    <main className="portal-main admin-main">
      {error && <MessageBar intent="error">{error}</MessageBar>}
      {notice && <MessageBar intent="success">{notice}</MessageBar>}

      {isDirectory && <>
        <section className="portal-page-heading admin-directory-heading">
          <div><span className="portal-kicker">Platform</span><h1>Clinic workspaces</h1><p>Manage clinic workspaces, their settings, and team access.</p></div>
          <div className="directory-heading-actions"><div className="admin-stat"><Building2 size={18} /><strong>{tenants.length}</strong><span>clinics</span></div><Button appearance="primary" icon={<Plus size={16} />} onClick={() => navigate("/admin/clinics/new")}>Add clinic</Button></div>
        </section>
        <Card className="portal-card tenant-list-card directory-card">
          <div className="section-title"><div><h2>All clinics</h2><p>Search, sort, and manage clinic workspaces.</p></div></div>
          <div className="tenant-table-toolbar"><label className="tenant-search"><Search size={16} /><input aria-label="Search clinics" placeholder="Search clinics" value={query} onChange={(e) => setQuery(e.target.value)} /></label><span>{visibleTenants.length} {visibleTenants.length === 1 ? "clinic" : "clinics"}</span></div>
          {loading ? <Spinner label="Loading clinics" /> : tenants.length === 0 ? <div className="empty-directory"><Building2 size={24} /><h3>No clinics yet</h3><p>Add your first clinic workspace to get started.</p><Button appearance="primary" icon={<Plus size={16} />} onClick={() => navigate("/admin/clinics/new")}>Add clinic</Button></div> : visibleTenants.length === 0 ? <p className="empty-note">No clinics match “{query}”.</p> : <>
            <div className="tenant-table-wrap"><table className="tenant-table"><thead><tr>
              {([ ["clinic_name", "Clinic"], ["tenant_id", "Workspace ID"], ["timezone", "Time zone"], ["is_active", "Status"], ["created_at", "Created"] ] as const).map(([key, label]) => <th key={key}><button className="table-sort" onClick={() => setSortKey(key)}>{label}{sort.key === key ? (sort.direction === "asc" ? <ArrowUp size={13} /> : <ArrowDown size={13} />) : <span className="sort-placeholder">↕</span>}</button></th>)}<th className="table-actions-heading">Actions</th>
            </tr></thead><tbody>{pageTenants.map((tenant) => <tr key={tenant.tenant_id}>
              <td><button className="clinic-cell" onClick={() => goToClinic(tenant)}><span className="tenant-logo">{tenant.logo_url ? <img src={tenant.logo_url} alt="" /> : <Building2 size={17} />}</span><span><strong>{tenant.clinic_name}</strong><small>{tenant.voice_id} voice · {tenant.palette}</small></span></button></td>
              <td><code>{tenant.tenant_id}</code></td><td>{tenant.timezone}</td><td><span className={`status-label ${tenant.is_active ? "active" : "paused"}`}>{tenant.is_active ? "Active" : "Paused"}</span></td>
              <td>{tenant.created_at ? new Date(tenant.created_at).toLocaleDateString() : "—"}</td>
              <td className="table-actions"><details className="clinic-actions"><summary aria-label={`Actions for ${tenant.clinic_name}`}><MoreHorizontal size={19} /></summary><div className="clinic-action-menu"><button onClick={() => goToClinic(tenant, "view")}><Eye size={15} />View</button><button onClick={() => goToClinic(tenant, "edit")}><Pencil size={15} />Edit</button><button onClick={() => goToClinic(tenant, "team")}><Users size={15} />Manage team</button><button className="danger-action" onClick={() => setDeleteTarget(tenant)}><Trash2 size={15} />Delete</button></div></details></td>
            </tr>)}</tbody></table></div>
            <div className="tenant-table-footer"><label>Rows per page <select value={pageSize} onChange={(e) => setPageSize(Number(e.target.value))}><option value={5}>5</option><option value={10}>10</option><option value={20}>20</option></select></label><span>{visibleTenants.length ? (page - 1) * pageSize + 1 : 0}–{Math.min(page * pageSize, visibleTenants.length)} of {visibleTenants.length}</span><div className="page-buttons"><button aria-label="Previous page" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}><ChevronLeft size={17} /></button><span>Page {page} of {pageCount}</span><button aria-label="Next page" disabled={page >= pageCount} onClick={() => setPage((p) => Math.min(pageCount, p + 1))}><ChevronRight size={17} /></button></div></div>
          </>}
        </Card>
      </>}

      {isNewClinic && <>
        <AdminBreadcrumb onBack={() => navigate("/admin/clinics")} title="Add clinic" />
        <section className="portal-page-heading"><div><span className="portal-kicker">New workspace</span><h1>Add a clinic</h1><p>Create a clinic workspace and choose its default assistant settings.</p></div></section>
        <Card className="portal-card route-form-card"><form className="portal-form" onSubmit={create}>
          <Field label="Clinic name" required><Input value={newClinicName} onChange={(_, d) => setNewClinicName(d.value)} placeholder="e.g. Bright Smile Dental" /></Field>
          <Field label="Workspace ID" hint="Lowercase letters, numbers, and hyphens. Leave blank to derive it from the clinic name."><Input value={tenantId} onChange={(_, d) => setTenantId(d.value)} placeholder="bright-smile" /></Field>
          <Field label="Clinic time zone" required><Input value={newTimezone} onChange={(_, d) => setNewTimezone(d.value)} placeholder="America/New_York" /></Field>
          <div className="field-pair"><Field label="Color palette"><select value={newPalette} onChange={(e) => setNewPalette(e.target.value as ClinicSettings["palette"])}>{PALETTES.map((p) => <option key={p} value={p}>{p[0].toUpperCase() + p.slice(1)}</option>)}</select></Field><VoiceSelect value={newVoice} onChange={setNewVoice} /></div>
          <div className="route-form-actions"><Button appearance="secondary" onClick={() => navigate("/admin/clinics")}>Cancel</Button><Button type="submit" appearance="primary" disabled={busy || !newClinicName.trim()}>{busy ? "Creating…" : "Create clinic"}</Button></div>
        </form></Card>
      </>}

      {!isDirectory && !isNewClinic && selected && <>
        <AdminBreadcrumb onBack={() => navigate("/admin/clinics")} title="Clinic directory" />
        <section className="clinic-route-heading"><div><span className="portal-kicker">Clinic workspace</span><h1>{selected.clinic_name}</h1><p>Workspace ID: <code>{selected.tenant_id}</code></p></div><span className={`status-label ${selected.is_active ? "active" : "paused"}`}>{selected.is_active ? "Active" : "Paused"}</span></section>
        <nav className="clinic-route-nav" aria-label="Clinic pages"><button className={!isEditClinic && !isTeamPage ? "active" : ""} onClick={() => goToClinic(selected, "view")}>Overview</button><button className={isEditClinic ? "active" : ""} onClick={() => goToClinic(selected, "edit")}>Settings</button><button className={isTeamPage ? "active" : ""} onClick={() => goToClinic(selected, "team")}>Team</button></nav>

        {!isEditClinic && !isTeamPage && <Card className="portal-card clinic-overview-card"><div className="clinic-overview-brand">{selected.logo_url ? <img src={selected.logo_url} alt={`${selected.clinic_name} logo`} /> : <span className="logo-placeholder"><Building2 size={22} /></span>}<div><h2>{selected.clinic_name}</h2><p>{selected.is_active ? "Clinic workspace is active" : "Clinic access is paused"}</p></div></div><div className="overview-facts"><div><small>Workspace ID</small><strong>{selected.tenant_id}</strong></div><div><small>Time zone</small><strong>{selected.timezone}</strong></div><div><small>Assistant voice</small><strong>{selected.voice_id}</strong></div><div><small>Color palette</small><strong>{selected.palette}</strong></div></div><div className="route-form-actions"><Button appearance="secondary" onClick={() => goToClinic(selected, "team")} icon={<Users size={16} />}>Manage team</Button><Button appearance="primary" onClick={() => goToClinic(selected, "edit")} icon={<Pencil size={16} />}>Edit clinic</Button></div></Card>}

        {isEditClinic && <Card className="portal-card route-form-card"><div className="section-title"><div><h2>Clinic settings</h2><p>Update branding, time zone, and assistant voice.</p></div><Button appearance="secondary" disabled={busy} onClick={() => void toggleActive()}>{selected.is_active ? "Pause access" : "Restore access"}</Button></div><div className="detail-form">
          <Field label="Clinic name"><Input value={clinicName} onChange={(_, d) => setClinicName(d.value)} /></Field><Field label="Clinic time zone"><Input value={timezone} onChange={(_, d) => setTimezone(d.value)} /></Field>
          <div className="field-pair"><Field label="Color palette"><select value={palette} onChange={(e) => setPalette(e.target.value as ClinicSettings["palette"])}>{PALETTES.map((p) => <option key={p} value={p}>{p[0].toUpperCase() + p.slice(1)}</option>)}</select></Field><VoiceSelect value={voice} onChange={setVoice} /></div>
          <div className="logo-control">{selected.logo_url ? <img src={selected.logo_url} alt={`${selected.clinic_name} logo`} /> : <span className="logo-placeholder"><Building2 size={18} /></span>}<label className="file-button"><Upload size={15} /> Upload logo<input type="file" accept="image/png,image/jpeg,image/webp" onChange={(e) => void uploadLogo(e.target.files?.[0])} /></label><small>PNG, JPG, or WebP. Maximum 2 MB.</small></div>
          <div className="route-form-actions"><Button appearance="secondary" onClick={() => goToClinic(selected)}>Cancel</Button><Button appearance="primary" icon={<Save size={16} />} disabled={busy} onClick={() => void saveTenant()}>Save changes</Button></div>
        </div></Card>}

        {isTeamPage && <Card className="portal-card route-form-card users-card"><div className="section-title"><div><h2>Clinic team</h2><p>Accounts assigned to this workspace.</p></div><Users size={18} /></div>
          <div className="user-list">{users.map((person) => <div className="user-row" key={person.id}><span className="user-avatar">{person.full_name.slice(0, 1).toUpperCase()}</span><span><strong>{person.full_name}</strong><small>{person.email}</small></span><span className="role-tag">{person.role.replace("clinic_", "")}{person.is_active === false ? " · paused" : ""}</span><Button size="small" appearance="subtle" disabled={busy} onClick={() => void toggleUser(person)}>{person.is_active === false ? "Restore" : "Pause"}</Button></div>)}{users.length === 0 && <p className="empty-note">No clinic accounts yet.</p>}</div>
          <form className="portal-form invite-form" onSubmit={invite}><h3>Add a team member</h3><Field label="Full name" required><Input value={inviteName} onChange={(_, d) => setInviteName(d.value)} /></Field><Field label="Email" required><Input type="email" value={inviteEmail} onChange={(_, d) => setInviteEmail(d.value)} /></Field><Field label="Temporary password" hint="At least 12 characters. The team member can change it after sign-in."><Input type="password" value={invitePassword} onChange={(_, d) => setInvitePassword(d.value)} /></Field><Field label="Role"><select value={inviteRole} onChange={(e) => setInviteRole(e.target.value as typeof inviteRole)}><option value="clinic_admin">Clinic administrator</option><option value="clinic_user">Front desk user</option></select></Field><Button appearance="primary" disabled={busy || !inviteEmail || !inviteName || invitePassword.length < 12}>Create account</Button></form>
        </Card>}
      </>}

      {!isDirectory && !isNewClinic && !selected && <Card className="portal-card route-form-card"><p className="empty-note">{loading ? "Loading clinic…" : "Clinic not found."}</p><Button appearance="secondary" onClick={() => navigate("/admin/clinics")}>Back to clinics</Button></Card>}
      {deleteTarget && <div className="dialog-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) setDeleteTarget(null); }}><section className="delete-dialog" role="alertdialog" aria-modal="true" aria-labelledby="delete-clinic-title"><span className="delete-icon"><Trash2 size={19} /></span><h2>Delete {deleteTarget.clinic_name}?</h2><p>This will pause clinic access and keep its accounts and data in the system. You can restore access later from clinic settings.</p><div><Button appearance="secondary" disabled={busy} onClick={() => setDeleteTarget(null)}>Cancel</Button><Button className="confirm-delete" disabled={busy} onClick={() => void deleteClinic()}>{busy ? "Deleting…" : "Delete clinic"}</Button></div></section></div>}
    </main>
  </div>;
}

function AdminBreadcrumb({ onBack, title }: { onBack: () => void; title: string }) {
  return <button className="admin-breadcrumb" onClick={onBack}><ChevronLeft size={16} />{title}</button>;
}

export function PortalHeader({ title, subtitle, email, onSignOut }: { title: string; subtitle: string; email: string; onSignOut: () => void }) {
  return <header className="portal-header"><div className="portal-header-brand"><span className="portal-mark"><Building2 size={17} /></span><div><strong>{title}</strong><small>{subtitle}</small></div></div><div className="portal-header-user"><span>{email}</span><Button appearance="subtle" icon={<LogOut size={16} />} onClick={onSignOut}>Sign out</Button></div></header>;
}

export function VoiceSelect({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  return <Field label="Assistant voice"><select value={value} onChange={(e) => onChange(e.target.value)}>{VOICES.map((voice) => <option key={voice} value={voice}>{voice[0].toUpperCase() + voice.slice(1)}</option>)}</select></Field>;
}

