"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { AppIdentityError, api, describeError, isIdentityCompromised, onIdentityCompromised, session, verifyAppIdentity } from "../lib/api";
import { LOCALES, localeName, useI18n } from "../lib/i18n";
import { formatDateTime } from "../lib/format";
import { AssistantDrawer } from "./AssistantDrawer";

const NAV: [string, string][] = [["/", "nav.dashboard"], ["/approvals", "nav.actions"], ["/response", "nav.response"],
  ["/incidents", "nav.incidents"],
  ["/alerts", "nav.alerts"], ["/security", "nav.security"], ["/devices", "nav.devices"], ["/quarantine", "nav.quarantine"], ["/policies", "nav.policies"],
  ["/ddos", "nav.ddos"], ["/integrations", "nav.integrations"], ["/files", "nav.files"]];
const NAV2: [string, string][] = [["/settings", "nav.settings"], ["/billing", "nav.billing"], ["/audit", "nav.audit"],
  ["/help", "nav.help"], ["/privacy", "nav.privacy"]];

const THEME_KEY = "aav.theme";

export function useTheme(): [string, (t: string) => void] {
  const [theme, setTheme] = useState("system");
  useEffect(() => {
    try { setTheme(window.localStorage.getItem(THEME_KEY) ?? "system"); } catch { /* ignore */ }
  }, []);
  useEffect(() => { document.documentElement.dataset.theme = theme; }, [theme]);
  return [theme, (t: string) => { setTheme(t); try { window.localStorage.setItem(THEME_KEY, t); } catch { /* ignore */ } }];
}

export type Entitlement = { state: "trial" | "paid" | "expired"; trial_days_left: number; paid_until: string | null;
  ad_rate: number; console_access: boolean; protection_enabled: boolean };

export function Shell({ children, pending }: { children: ReactNode; pending?: number }) {
  const { t, locale, setLocale, machine, available } = useI18n();
  const [theme, setTheme] = useTheme();
  const path = usePathname();
  const router = useRouter();
  const [me, setMe] = useState<any>(null);
  const [ent, setEnt] = useState<Entitlement | null>(null);
  const [err, setErr] = useState<string | null>(null);
  // null = not yet checked, true = confirmed talking to AAV's own control plane, false = refused.
  // Checked before any authenticated data is fetched or rendered: AAV and BAM are co-hosted behind one
  // shared reverse proxy (see lib/api.ts's verifyAppIdentity), and nothing about a wrong backend's
  // response would otherwise look wrong to this component -- it would just render whatever came back.
  const [identityOk, setIdentityOk] = useState<boolean | null>(null);

  // Covers every api() call this app ever makes, not only the auth/licence calls this effect issues
  // directly below -- any component, anywhere in the tree, whose api() call hits a response that
  // doesn't carry AAV's own identity header flips this immediately. That is what closes the "correct
  // /health, wrong endpoint" partial-routing gap: the initial check below only ever proved /health was
  // fine, and a later, different endpoint being misrouted must still produce this same fail-closed
  // screen, not a generic error banner buried in whichever page happened to be open.
  useEffect(() => onIdentityCompromised(() => setIdentityOk(false)), []);

  useEffect(() => {
    if (!session.token()) { router.replace("/login"); return; }
    let cancelled = false;
    verifyAppIdentity().then((ok) => {
      if (cancelled) return;
      setIdentityOk(ok);
      if (!ok) {
        // Fail closed: do not fetch or render any authenticated content from a backend that didn't
        // confirm it is AAV's own control plane. Clear the session too, so a stale/misrouted proxy
        // can't leave a token sitting around to be replayed once routing is fixed by someone else.
        session.clear();
        return;
      }
      api("/v1/auth/me").then((m) => {
        setMe(m);
        if (!session.tenant() && m.tenants[0]) session.setTenant(m.tenants[0].tenant_id);
        return api<Entitlement>("/v1/licence").then(setEnt);
      }).catch((e) => {
        // isIdentityCompromised() is checked in addition to `e instanceof AppIdentityError` because this
        // effect's two api() calls (auth/me, then licence) are not the only api() calls in flight around
        // this same mount -- a page's own useApi() calls (e.g. app/page.tsx's /v1/incidents, /v1/licence)
        // can race ahead and trip the shared identity gate (lib/api.ts's identityCompromised flag) first.
        // When that happens, a request that had already been dispatched before the trip -- using session
        // headers that were valid at dispatch time but got cleared by the other call's markIdentityCompromised()
        // before this one's response was handled -- can come back as an ordinary, correctly-identified 401
        // (ApiError), not an AppIdentityError, purely because of dispatch ordering. Treating that as a plain
        // "your session expired, go to /login" would let an identity failure elsewhere in the app silently
        // win a race against this fail-closed screen and send the user to the login page instead of showing
        // it. So: once the shared gate is tripped for any reason, every subsequent error here is treated as
        // part of that same identity failure, never as an independent, ordinary session expiry.
        if (e instanceof AppIdentityError || isIdentityCompromised()) { setIdentityOk(false); return; } // same fail-closed screen, not an error banner
        setErr(describeError(e));
        if ((e as any).status === 401) { session.clear(); router.replace("/login"); }
      });
    });
    return () => { cancelled = true; };
  }, [router]);

  if (identityOk === false) {
    return (
      <div className="frame">
        <main className="main" role="alert">
          <h1>Can&rsquo;t confirm this is Agentic Antivirus</h1>
          <p className="banner warn">
            This page could not confirm it is talking to Agentic Antivirus&rsquo;s own service. For your
            safety, nothing has been loaded. This can happen if the shared connection this console runs
            behind is temporarily misconfigured.
          </p>
          <p>
            <button onClick={() => location.reload()}>Try again</button>{" "}
            <Link href="/login">Back to sign in</Link>
          </p>
        </main>
      </div>
    );
  }
  if (identityOk === null) {
    // Still checking: render nothing authenticated yet rather than flash content that might belong
    // to the wrong application.
    return <div className="frame" aria-busy="true" />;
  }

  const logout = async () => {
    try { await api("/v1/auth/logout", { method: "POST" }); } catch { /* already gone */ }
    session.clear();
    router.replace("/login");
  };

  const link = ([href, key]: [string, string]) => (
    <Link key={href} href={href} aria-current={path === href ? "page" : undefined}>
      {t(key)}{href === "/approvals" && pending ? <span className="count" aria-label={`${pending} waiting`}>{pending}</span> : null}
    </Link>);

  return (
    <>
      <a className="skip" href="#main">{t("a11y.skip")}</a>
      <div className="frame">
        <nav className="rail" aria-label={t("ui.primary")}>
          <div className="brand"><img src={`${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/icons/icon.svg`} alt="" width={28} height={28} />{t("app.name")}</div>
          {NAV.map(link)}
          <div className="group" />
          {NAV2.map(link)}
        </nav>
        <div>
          <main id="main" className="main" tabIndex={-1}>
            {locale !== "en" && machine > 0 && <p className="banner info">{t("i18n.machineBanner", { n: machine })}</p>}
            {locale !== "en" && !available && <p className="banner info">{t("i18n.notTranslated")}</p>}
            <div className="topbar">
              {me && me.tenants.length > 1 && (
                <label style={{ margin: 0 }}><span className="hint">{t("auth.organisation")}</span>
                  <select value={session.tenant() ?? ""} onChange={(e) => { session.setTenant(e.target.value); location.reload(); }}>
                    {me.tenants.map((x: any) => <option key={x.tenant_id} value={x.tenant_id}>{x.name}</option>)}
                  </select></label>)}
              <label style={{ margin: 0 }}><span className="hint">{t("settings.language")}</span>
                <select value={locale} onChange={(e) => setLocale(e.target.value)}>
                  {LOCALES.map((l) => <option key={l} value={l} lang={l}>{localeName(l, l)} ({l})</option>)}
                </select></label>
              <label style={{ margin: 0 }}><span className="hint">{t("settings.theme")}</span>
                <select value={theme} onChange={(e) => setTheme(e.target.value)}>
                  <option value="system">{t("ui.system")}</option><option value="light">{t("settings.theme.light")}</option>
                  <option value="dark">{t("settings.theme.dark")}</option>
                  <option value="high_contrast">{t("settings.theme.high_contrast")}</option>
                </select></label>
              {me && <span>{me.email}</span>}
              <button onClick={logout}>{t("auth.logout")}</button>
            </div>
            {ent?.state === "trial" && <p className="banner">{t("billing.trial", { days: ent.trial_days_left })} <Link href="/billing">{t("billing.subscribe")}</Link></p>}
            {ent?.state === "paid" && ent.paid_until && <p className="banner">{t("billing.paid", { date: formatDateTime(ent.paid_until, locale) })}</p>}
            {ent?.state === "expired" && <p className="banner warn">{t("billing.expired")} <Link href="/billing">{t("billing.subscribe")}</Link></p>}
            {err && <p className="banner warn" role="alert">{err}</p>}
            {children}
          </main>
          {me && <AssistantDrawer />}
        </div>
      </div>
    </>
  );
}
