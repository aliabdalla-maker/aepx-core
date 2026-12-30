// Control-plane client. Session token and tenant live in sessionStorage (cleared with the tab);
// storage access is wrapped because it can throw in privacy modes and embedded shells.
export const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "/api";

/** Absolute control-plane address, for agents enrolling against this console. */
export function apiUrl(): string {
  return new URL(API_BASE, typeof location === "undefined" ? "https://localhost" : location.origin).href.replace(/\/$/, "");
}

// AAV and Business AI Manager (BAM) are co-hosted behind one shared reverse proxy on the same VM/domain
// (see products/agentic-antivirus/deploy/caddy-cohost.caddy): the proxy's exact `handle_path` route and
// this build's baked-in API_BASE are what keep this console talking to AAV's own control-plane rather
// than a neighbour app's. Both of those are config, not something the browser can see -- a stale/misrouted
// proxy entry or a misconfigured build would otherwise be invisible to the page itself, which would just
// render whatever JSON came back under AAV's own branding. `/health` already reports a server-derived
// `service` identity (app/main.py); this checks that value before any authenticated content is rendered,
// so a wrong backend is refused instead of silently displayed. This is defense-in-depth, not a reaction to
// a reproduced incident -- see the isolation tests alongside this file for what is independently enforced
// at the proxy/build-config layer.
export const EXPECTED_SERVICE_IDENTITY = "agentic-antivirus-control-plane";

/** Resolves true only if `${API_BASE}/health` is reachable and identifies itself as AAV's own control
 * plane. Never throws: any failure (network error, non-OK status, malformed body, wrong identity) resolves
 * false, so a caller can fail closed on anything other than an explicit, confirmed "yes". */
export async function verifyAppIdentity(fetcher: typeof fetch = fetch): Promise<boolean> {
  // Captured *before* the request goes out. This health check and some other component's api() call
  // (e.g. a page's own useApi() for a different endpoint) can be in flight at the same time, and the
  // other call can resolve first -- including tripping the identity gate via markIdentityCompromised(),
  // which bumps compromiseEpoch. If that happens, this health check's own "it's fine!" success below
  // must not be allowed to silently reopen a gate that a *newer* failure, discovered after this check
  // started, just closed -- otherwise the very next request Shell sends (now with an already-cleared
  // session token, since markIdentityCompromised() also clears the session) would go out unauthenticated
  // and come back as a plain, correctly-identified 401, which looks like ordinary session expiry rather
  // than the identity failure it actually is.
  const epochAtStart = compromiseEpoch;
  try {
    const res = await fetcher(`${API_BASE}/health`);
    if (!res.ok) return false;
    const data = await res.json();
    const ok = data?.service === EXPECTED_SERVICE_IDENTITY;
    // A fresh, confirmed-good check is the only thing allowed to lift api()'s own identity gate below
    // (see identityCompromised) -- so re-verifying after a partial-routing failure (health is fine,
    // some other endpoint wasn't) genuinely re-opens authenticated requests rather than leaving them
    // silently blocked forever. But only if nothing compromised the gate *after* this particular check
    // began (see epochAtStart above) -- a stale, slower-to-resolve health check must never clobber a
    // newer failure.
    if (ok && compromiseEpoch === epochAtStart) identityCompromised = false;
    return ok;
  } catch {
    return false;
  }
}

// --- Per-response application-identity gate -------------------------------------------------------
//
// verifyAppIdentity() above only ever checked `/health`. That leaves a gap: a shared proxy or Compose
// network could route `/health` correctly while a *different* endpoint (one actually carrying tenant
// data) is misrouted -- a stale cache entry, a partially-applied Caddy change, one upstream in a
// multi-upstream config pointing the wrong way, and so on. The health check alone cannot see that.
//
// `app/identity.py` on the control plane now stamps every response -- success, 4xx and 5xx,
// authenticated and unauthenticated alike -- with an `X-Application-Identity` header via server-side
// middleware (never a client-supplied value). `api()` below checks that header on every call, not
// just the initial one, and refuses to return or render a response body that doesn't carry it.
export const IDENTITY_HEADER = "X-Application-Identity";

export class AppIdentityError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "AppIdentityError";
  }
}

// Flips true the moment any api() call sees a missing/wrong identity header. While true, api() refuses
// every subsequent call outright -- without even attempting the fetch -- until verifyAppIdentity()
// confirms the backend again. A single bad response is treated as reason to distrust the backend as a
// whole for this page, not just that one call: a proxy/network fault that misroutes one endpoint is
// not guaranteed to leave every other endpoint trustworthy either.
let identityCompromised = false;

// Bumped on every markIdentityCompromised() call. See verifyAppIdentity()'s epochAtStart for why this
// exists: it lets a health check tell whether a *newer* compromise happened after it started, so it
// knows not to reset a flag it no longer has up-to-date information about.
let compromiseEpoch = 0;

type IdentityListener = () => void;
const identityListeners = new Set<IdentityListener>();

/** Shell.tsx subscribes to this so the existing fail-closed screen appears no matter which component's
 * api() call is the one that first detects a bad backend identity -- not only the initial check Shell
 * itself makes before rendering. Returns an unsubscribe function. */
export function onIdentityCompromised(listener: IdentityListener): () => void {
  identityListeners.add(listener);
  return () => { identityListeners.delete(listener); };
}

function markIdentityCompromised() {
  identityCompromised = true;
  compromiseEpoch += 1;
  session.clear(); // a stale token must not be replayed once routing is fixed by someone else
  identityListeners.forEach((l) => {
    try { l(); } catch { /* a broken listener must not stop the gate itself from taking effect */ }
  });
}

export function isIdentityCompromised(): boolean {
  return identityCompromised;
}

/** Resolves exactly as the browser's own fetch() would resolve `${API_BASE}${path}`, then refuses
 * (throws AppIdentityError) if that destination is not same-origin or falls outside the configured
 * API_BASE path prefix -- *before* any Authorization/X-Tenant-Id header is attached below. In the
 * normal, intended configuration (a relative API_BASE such as "/apps/agentic-antivirus/api") this
 * always passes; it exists to catch API_BASE ever being misconfigured to an absolute, different-origin
 * URL, which would otherwise silently hand the AAV bearer token to whatever that URL pointed at. */
function resolvedApiUrl(path: string, qs: string): URL {
  const origin = typeof location === "undefined" ? "https://localhost" : location.origin;
  if (typeof location !== "undefined") {
    const host = new URL(origin).hostname.replace(/\.+$/, "");
    if ((host === "api.softwareequality.com" && API_BASE !== "/apps/agentic-antivirus/api") ||
        (host === "aav.softwareequality.com" && API_BASE !== "/api")) {
      throw new AppIdentityError("API base does not match this AAV host");
    }
  }
  const url = new URL(`${API_BASE}${path}${qs}`, origin);
  if (typeof location !== "undefined" && url.origin !== location.origin) {
    throw new AppIdentityError(`refusing to call a cross-origin API destination (${url.origin})`);
  }
  const expectedPrefix = new URL(API_BASE, origin).pathname;
  if (!url.pathname.startsWith(expectedPrefix + "/")) {
    throw new AppIdentityError(
      `refusing to call an API path ("${url.pathname}") outside the configured API_BASE ("${expectedPrefix}")`);
  }
  return url;
}

const TOKEN = "aav.token";
const TENANT = "aav.tenant";

function store(): Storage | undefined {
  try {
    return typeof window === "undefined" ? undefined : window.sessionStorage;
  } catch {
    return undefined;
  }
}

export const session = {
  token: () => store()?.getItem(TOKEN) ?? null,
  tenant: () => store()?.getItem(TENANT) ?? null,
  set(token: string, tenant?: string) {
    try {
      store()?.setItem(TOKEN, token);
      if (tenant) store()?.setItem(TENANT, tenant);
    } catch { /* storage unavailable: session lasts for this page only */ }
  },
  setTenant(tenant: string) {
    try { store()?.setItem(TENANT, tenant); } catch { /* ignore */ }
  },
  clear() {
    try { store()?.removeItem(TOKEN); store()?.removeItem(TENANT); } catch { /* ignore */ }
  },
};

export class ApiError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(typeof detail === "string" ? detail : `HTTP ${status}`);
  }
}

type Opts = { method?: string; body?: unknown; form?: FormData; query?: Record<string, string | number | boolean | undefined> };

export async function api<T = any>(path: string, opts: Opts = {}, fetcher: typeof fetch = fetch): Promise<T> {
  if (identityCompromised) {
    // Refused before even attempting the fetch -- see the identityCompromised comment above. The
    // caller (ultimately Shell.tsx, via onIdentityCompromised) is responsible for the fail-closed UI;
    // this just guarantees no further request goes out (with or without a token attached) in the
    // meantime.
    throw new AppIdentityError(
      "refusing further API requests: this page could not confirm it is talking to Agentic Antivirus's own backend");
  }
  const qs = opts.query
    ? "?" + new URLSearchParams(Object.entries(opts.query).filter(([, v]) => v !== undefined && v !== "")
        .map(([k, v]) => [k, String(v)])).toString()
    : "";
  // Resolved and origin/path-checked before any Authorization header is attached below.
  const url = resolvedApiUrl(path, qs);
  const headers: Record<string, string> = {};
  const t = session.token();
  const tenant = session.tenant();
  if (t) headers.Authorization = `Bearer ${t}`;
  if (tenant) headers["X-Tenant-Id"] = tenant;
  let body: BodyInit | undefined;
  if (opts.form) body = opts.form;
  else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.body);
  }
  // redirect: "error" means a 3xx response makes fetch() itself reject rather than silently following
  // it -- the control plane's API never redirects, so this only ever fires on a misconfiguration, and
  // it is what makes "an unexpected redirect cannot forward the Authorization header to another
  // origin" true unconditionally rather than relying on browsers' own cross-origin-redirect stripping.
  const res = await fetcher(url.toString(),
    { method: opts.method ?? (body ? "POST" : "GET"), headers, body, redirect: "error" });
  const identity = res.headers.get(IDENTITY_HEADER);
  if (identity !== EXPECTED_SERVICE_IDENTITY) {
    markIdentityCompromised();
    throw new AppIdentityError(identity
      ? `the backend identified itself as "${identity}", not Agentic Antivirus's own control plane`
      : "the backend's response did not include an application-identity header");
  }
  const ct = res.headers.get("content-type") ?? "";
  const data = ct.includes("application/json") ? await res.json() : await res.text();
  if (!res.ok) throw new ApiError(res.status, (data as any)?.detail ?? data);
  return data as T;
}

export function describeError(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401 && e.detail === "invalid credentials")
      return "Sign-in failed. Check your email and password or use Forgot password.";
    if (e.status === 401) return "Your session has ended. Sign in again.";
    if (e.status === 402) return "Your trial has ended. Subscribe to keep using the console.";
    if (e.status === 403 && e.detail === "email not verified")
      return "Confirm your email address first: open the link we sent you, or sign out and sign in again to get a new link.";
    if (e.status === 403) return typeof e.detail === "string" ? `Not allowed: ${e.detail}` : "You do not have permission for this.";
    if (typeof e.detail === "string") return e.detail;
    if (Array.isArray(e.detail)) return describeValidation(e.detail);
    if (e.detail && typeof e.detail === "object" && typeof (e.detail as any).error === "string")
      return (e.detail as any).error;
    return `The request was refused (HTTP ${e.status}).`;
  }
  return "The server could not be reached. Check your connection and try again.";
}

const FIELD_NAMES: Record<string, string> = {
  artefact_digest: "Version or digest", evidence: "Evidence", reason: "Reason", device_ids: "Devices",
  name: "Name", endpoint: "Endpoint", secret_ref: "Secret reference", cron: "Schedule", value: "Value",
  allowed_management_hosts: "Management hosts", email: "Email", password: "Password",
};

/** FastAPI/pydantic validation errors (422) as one readable sentence per field, never raw JSON. */
export function describeValidation(items: unknown[]): string {
  const lines = items.map((it: any) => {
    const field = Array.isArray(it?.loc) ? String(it.loc[it.loc.length - 1]) : "";
    const label = FIELD_NAMES[field] ?? field.replace(/_/g, " ");
    const ctx = it?.ctx ?? {};
    switch (it?.type) {
      case "string_too_short": return `${label}: enter at least ${ctx.min_length} characters.`;
      case "string_too_long": return `${label}: use at most ${ctx.max_length} characters.`;
      case "too_short": return `${label}: choose at least ${ctx.min_length}.`;
      case "missing": return `${label} is required.`;
      case "string_pattern_mismatch": return `${label} is not in the expected format.`;
      default: return `${label}: ${String(it?.msg ?? "invalid value").replace(/^Value error, /, "")}.`;
    }
  });
  return lines.length ? lines.join(" ") : "Some values are not valid.";
}
