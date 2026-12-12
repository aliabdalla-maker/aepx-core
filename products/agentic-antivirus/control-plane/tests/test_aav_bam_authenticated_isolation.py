"""Design for the authenticated AAV/BAM isolation test that the static checks in
test_aav_bam_isolation.py cannot cover.

Every test below is a placeholder, skipped deliberately, not a fabricated pass. The reported
symptom under investigation ("AAV login succeeds but the authenticated session shows BAM content")
can only be checked by actually logging in and looking at what comes back -- no static/config check
can substitute for that, and nothing here claims to. These stay skipped until a dedicated AAV test
account exists (never fabricated or auto-created by test code -- see the project's standing rule
against creating production accounts or using exposed credentials) and a fixture can supply its
session token to these tests without ever hardcoding or logging it.

When unblocked, wire a `aav_authenticated_session` fixture (token obtained out-of-band, e.g. from a
CI secret holding a pre-provisioned non-production test account) and remove the skip marks one at a
time, in the order below -- each depends on the one before it having already established a clean
baseline.
"""
import pytest

pytestmark = pytest.mark.skip(
    reason="requires a dedicated, pre-provisioned AAV test account/session token; not fabricated or "
           "auto-created here -- see module docstring")


def test_aav_login_redirects_to_the_aav_dashboard_not_bam():
    """POST valid AAV test-account credentials to /v1/auth/login (or complete the OIDC flow), then
    confirm the client-side post-login destination is AAV's own dashboard route, not a BAM URL or
    a BAM-branded page served under the same path."""


def test_authenticated_dashboard_markup_identifies_as_aav():
    """Fetch the authenticated dashboard HTML/DOM and assert it contains AAV's own branding/app
    identity markers (e.g. the "Agentic Antivirus" title, nav labels, _next/agentic-antivirus asset
    paths) and none of BAM's equivalents."""


def test_authenticated_api_requests_resolve_to_the_aav_backend():
    """With the session token, call a representative set of authenticated API endpoints the
    dashboard actually uses and confirm each request's resolved URL stays under
    /apps/agentic-antivirus/api and the response payload's shape/identity matches AAV's schema."""


def test_authenticated_api_responses_contain_no_unexpected_bam_data():
    """Inspect authenticated API response bodies for any BAM-specific field names, tenant
    identifiers, or data that would indicate the backend serving the request is not AAV's."""


def test_bam_session_remains_independently_operational():
    """In the same browser/session context (to specifically test for cross-app session bleed), log
    into BAM with a separate BAM test account and confirm BAM's own login/dashboard/API continue to
    work normally and show no AAV content, immediately before and after the AAV checks above."""


def test_logging_out_of_one_app_does_not_affect_the_other():
    """Log out of AAV and confirm the BAM session (if one was established) remains authenticated,
    and vice versa -- sessions must not be coupled."""
