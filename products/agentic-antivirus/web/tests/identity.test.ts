import { describe, expect, it } from "vitest";
import { EXPECTED_SERVICE_IDENTITY, verifyAppIdentity } from "../lib/api";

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
