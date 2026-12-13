import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  AppIdentityError, EXPECTED_SERVICE_IDENTITY, IDENTITY_HEADER, api, isIdentityCompromised,
  onIdentityCompromised, session, verifyAppIdentity,
} from "../lib/api";

// AAV and Business AI Manager (BAM) are co-hosted behind one shared reverse proxy on the same VM/domain.
// These tests cover the client-side half of the defense-in-depth identity gate added in components/Shell.tsx:
// verifyAppIdentity() must resolve true only when `${API_BASE}/health` both answers and names AAV's own
// service, and must fail closed (resolve false, never throw) on everything else -- a wrong backend, a
// network error, or a malformed/unexpected body. The server side (that /health reports
// "agentic-antivirus-control-plane", see app/main.py) and the Caddy-routing/build-config side are covered
// separately in control-plane/tests/test_aav_bam_isolation.py.
function fakeFetch(response: { ok: boolean; body?: unknown; throws?: boolean }): typeof fetch {
  return (async () => {
    if (response.throws) throw new Error("network error");
    return {
      ok: response.ok,
      json: async () => response.body,
    } as Response;
  }) as typeof fetch;
}

describe("verifyAppIdentity (client-side half of the AAV/BAM identity gate)", () => {
  it("resolves true when the backend confirms it is AAV's own control plane", async () => {
    const ok = await verifyAppIdentity(fakeFetch({ ok: true, body: { service: EXPECTED_SERVICE_IDENTITY } }));
    expect(ok).toBe(true);
  });

  it("fails closed when the backend identifies as a different service (e.g. BAM)", async () => {
    const ok = await verifyAppIdentity(fakeFetch({ ok: true, body: { service: "business-ai-manager-backend" } }));
    expect(ok).toBe(false);
  });

  it("fails closed when the response has no recognisable identity at all", async () => {
    const ok = await verifyAppIdentity(fakeFetch({ ok: true, body: {} }));
    expect(ok).toBe(false);
  });

  it("fails closed on a non-OK HTTP status", async () => {
    const ok = await verifyAppIdentity(fakeFetch({ ok: false, body: { service: EXPECTED_SERVICE_IDENTITY } }));
    expect(ok).toBe(false);
  });

  it("fails closed on a network error rather than throwing", async () => {
    await expect(verifyAppIdentity(fakeFetch({ ok: true, throws: true }))).resolves.toBe(false);
  });

  it("fails closed when the body isn't JSON at all", async () => {
    const fetcher = (async () => ({ ok: true, json: async () => { throw new Error("not json"); } } as unknown as Response)) as typeof fetch;
    await expect(verifyAppIdentity(fetcher)).resolves.toBe(false);
  });
});

// --- api()'s per-response identity gate ------------------------------------------------------------
//
// verifyAppIdentity() above only ever checks /health. These tests cover the gap that leaves open: a
// *different* endpoint answering with the wrong (or no) application-identity header, even though
// /health itself was fine -- the "correct health check, wrong downstream endpoint" partial-routing
// scenario. api() must refuse to return or render that response's body, clear the session, raise
// AppIdentityError (not the generic ApiError), and block every subsequent call until the identity is
// confirmed again via a fresh verifyAppIdentity() success.

function fakeApiFetch(opts: {
  ok?: boolean; status?: number; identity?: string | null; body?: unknown; throws?: boolean; redirect?: boolean;
}): typeof fetch {
  return (async () => {
    if (opts.throws) throw new TypeError("network error");
    if (opts.redirect) throw new TypeError("Failed to fetch"); // what fetch() throws for redirect: "error"
    const headers = new Map<string, string>();
    if (opts.identity !== null && opts.identity !== undefined) headers.set(IDENTITY_HEADER.toLowerCase(), opts.identity);
    headers.set("content-type", "application/json");
    return {
      ok: opts.ok ?? true,
      status: opts.status ?? 200,
      headers: { get: (name: string) => headers.get(name.toLowerCase()) ?? null },
      json: async () => opts.body ?? {},
      text: async () => JSON.stringify(opts.body ?? {}),
    } as unknown as Response;
  }) as typeof fetch;
}

describe("api() (per-response half of the AAV/BAM identity gate)", () => {
  beforeEach(async () => {
    // Clear any identityCompromised latch left over from a previous test, and seed a session token so
    // api() doesn't short-circuit for an unrelated reason.
    await verifyAppIdentity(fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { service: EXPECTED_SERVICE_IDENTITY } }));
    session.set("test-token", "11111111-1111-1111-1111-111111111111");
  });
  afterEach(() => {
    session.clear();
    vi.unstubAllGlobals();
  });

  it("returns the response body when the identity header matches", async () => {
    const data = await api("/v1/auth/me", {}, fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { email: "a@b.com" } }));
    expect(data).toEqual({ email: "a@b.com" });
  });

  it("throws AppIdentityError and does not return the body when the identity header names a different service", async () => {
    const fetcher = fakeApiFetch({ identity: "business-ai-manager-control-plane", body: { secret: "bam data" } });
    await expect(api("/v1/auth/me", {}, fetcher)).rejects.toBeInstanceOf(AppIdentityError);
  });

  it("throws AppIdentityError when the identity header is missing entirely", async () => {
    const fetcher = fakeApiFetch({ identity: null, body: { email: "a@b.com" } });
    await expect(api("/v1/auth/me", {}, fetcher)).rejects.toBeInstanceOf(AppIdentityError);
  });

  it("validates the identity header even on a non-OK (401/403/500) response", async () => {
    const fetcher = fakeApiFetch({ ok: false, status: 401, identity: "business-ai-manager-control-plane", body: { detail: "nope" } });
    await expect(api("/v1/auth/me", {}, fetcher)).rejects.toBeInstanceOf(AppIdentityError);
  });

  it("still raises the ordinary ApiError (not AppIdentityError) for a non-OK response with the correct identity", async () => {
    const fetcher = fakeApiFetch({ ok: false, status: 401, identity: EXPECTED_SERVICE_IDENTITY, body: { detail: "invalid or expired session" } });
    await expect(api("/v1/auth/me", {}, fetcher)).rejects.toMatchObject({ status: 401 });
  });

  it("clears the session when the identity check fails", async () => {
    session.set("should-be-cleared", "22222222-2222-2222-2222-222222222222");
    const fetcher = fakeApiFetch({ identity: "business-ai-manager-control-plane" });
    await expect(api("/v1/auth/me", {}, fetcher)).rejects.toBeInstanceOf(AppIdentityError);
    expect(session.token()).toBeNull();
  });

  it("blocks every subsequent call after one bad-identity response, without even attempting the fetch", async () => {
    const badFetch = fakeApiFetch({ identity: "business-ai-manager-control-plane" });
    await expect(api("/v1/auth/me", {}, badFetch)).rejects.toBeInstanceOf(AppIdentityError);
    expect(isIdentityCompromised()).toBe(true);

    const nextFetch = vi.fn(fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { ok: true } }));
    await expect(api("/v1/auth/me", {}, nextFetch)).rejects.toBeInstanceOf(AppIdentityError);
    expect(nextFetch).not.toHaveBeenCalled(); // refused before the fetch was ever made
  });

  it("re-opens api() calls once verifyAppIdentity() confirms the backend again", async () => {
    await expect(api("/v1/auth/me", {}, fakeApiFetch({ identity: "business-ai-manager-control-plane" })))
      .rejects.toBeInstanceOf(AppIdentityError);
    expect(isIdentityCompromised()).toBe(true);

    const ok = await verifyAppIdentity(fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { service: EXPECTED_SERVICE_IDENTITY } }));
    expect(ok).toBe(true);
    expect(isIdentityCompromised()).toBe(false);

    const data = await api("/v1/auth/me", {}, fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { email: "a@b.com" } }));
    expect(data).toEqual({ email: "a@b.com" });
  });

  it("a health check already in flight when a DIFFERENT call trips the gate must not reopen it on success", async () => {
    // Reproduces a real race: Shell's own /health check and a page's own useApi() call for some other
    // endpoint can be in flight concurrently. If the other call resolves first with a wrong identity
    // (tripping the gate and clearing the session) and the health check -- which started earlier, before
    // anything was wrong -- resolves afterwards with a perfectly correct identity, that stale "it's fine!"
    // must not be allowed to silently clear the newer compromise. Simulated here by starting the
    // verifyAppIdentity() call, letting a concurrent api() call fail first, and only then letting the
    // verifyAppIdentity() fetch resolve.
    let resolveHealthFetch!: (r: Response) => void;
    const healthFetcher = vi.fn(() => new Promise<Response>((resolve) => { resolveHealthFetch = resolve; }));
    const verifyPromise = verifyAppIdentity(healthFetcher as unknown as typeof fetch);

    await expect(api("/v1/incidents", {}, fakeApiFetch({ identity: "business-ai-manager-control-plane" })))
      .rejects.toBeInstanceOf(AppIdentityError);
    expect(isIdentityCompromised()).toBe(true);

    resolveHealthFetch({
      ok: true,
      json: async () => ({ service: EXPECTED_SERVICE_IDENTITY }),
    } as Response);
    const ok = await verifyPromise;
    expect(ok).toBe(true); // the health check itself genuinely was fine
    expect(isIdentityCompromised()).toBe(true); // but it must not have cleared the newer, still-live compromise

    // And the gate must still actually refuse calls, not just report itself as compromised.
    const nextFetch = vi.fn();
    await expect(api("/v1/auth/me", {}, nextFetch)).rejects.toBeInstanceOf(AppIdentityError);
    expect(nextFetch).not.toHaveBeenCalled();
  });

  it("notifies onIdentityCompromised listeners (what Shell.tsx uses to show the fail-closed screen)", async () => {
    const listener = vi.fn();
    const unsubscribe = onIdentityCompromised(listener);
    await expect(api("/v1/auth/me", {}, fakeApiFetch({ identity: "business-ai-manager-control-plane" })))
      .rejects.toBeInstanceOf(AppIdentityError);
    expect(listener).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it("does not notify an unsubscribed listener", async () => {
    const listener = vi.fn();
    const unsubscribe = onIdentityCompromised(listener);
    unsubscribe();
    await expect(api("/v1/auth/me", {}, fakeApiFetch({ identity: "business-ai-manager-control-plane" })))
      .rejects.toBeInstanceOf(AppIdentityError);
    expect(listener).not.toHaveBeenCalled();
  });

  it("refuses a resolved API destination outside the configured API_BASE path prefix", async () => {
    vi.stubGlobal("location", { origin: "https://example.test", href: "https://example.test/" });
    const fetcher = vi.fn(fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY }));
    await expect(api("/../outside", {}, fetcher)).rejects.toBeInstanceOf(AppIdentityError);
    expect(fetcher).not.toHaveBeenCalled(); // refused before any network call, so no token was ever attached
  });

  it("allows a same-origin call under the configured API_BASE path prefix", async () => {
    vi.stubGlobal("location", { origin: "https://example.test", href: "https://example.test/" });
    const data = await api("/v1/auth/me", {}, fakeApiFetch({ identity: EXPECTED_SERVICE_IDENTITY, body: { email: "a@b.com" } }));
    expect(data).toEqual({ email: "a@b.com" });
  });
});
