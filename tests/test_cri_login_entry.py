from __future__ import annotations

import pytest

from studentaid_monarch_sync.portal.client import PortalCredentials, ServicerPortalClient

BASE = "https://example.studentaid.gov"


def _client() -> ServicerPortalClient:
    return ServicerPortalClient(base_url=BASE, creds=PortalCredentials(username="u", password="p"))


# Trimmed from the real CRI /welcome (v2026.11.24-v3): a non-aria-modal u-dialog whose backdrop
# intercepts the "Log In" click until "Accept and Continue" is pressed.
WELCOME = """
<!doctype html><html><body>
  <button data-cy="login" onclick="location.href='/account/agreements'">Log In</button>
  <u-dialog role="presentation">
    <div role="dialog" style="position:relative;z-index:1001"><p>Before You Can Continue</p>
      <button data-cy="terms-of-use-accept-button"
              onclick="this.closest('u-dialog').remove()">Accept and Continue</button>
    </div>
    <div style="position:fixed;inset:0;z-index:1000" aria-hidden="true"></div>
  </u-dialog>
</body></html>
"""

# Trimmed from the real CRI /account/agreements: federal disclaimer, then redirect to the auth host.
AGREEMENTS = """
<!doctype html><html><body>
  <h1>Agreements</h1><p>Please Read Before Continuing</p>
  <button data-cy="decline-disclaimer">Decline</button>
  <button id="accept-disclaimer" data-cy="accept-disclaimer" onclick="location.href='/login'">Accept</button>
</body></html>
"""

LOGIN = '<!doctype html><html><body><input name="username"></body></html>'


def _page(p, pages: dict[str, str]):
    try:
        browser = p.chromium.launch()
    except Exception as e:  # browser binary not installed in this env
        pytest.skip(f"chromium unavailable: {e}")
    page = browser.new_page()
    page.route(
        f"{BASE}/**",
        lambda route: route.fulfill(
            status=200, content_type="text/html", body=pages.get(route.request.url[len(BASE):], "<html></html>")
        ),
    )
    return browser, page


def test_terms_of_use_dialog_then_agreements_reaches_username_form(tmp_path):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as p:
        browser, page = _page(p, {"/welcome": WELCOME, "/account/agreements": AGREEMENTS, "/login": LOGIN})
        page.goto(f"{BASE}/welcome")

        frame = _client()._ensure_login_form_visible(page, debug_dir=str(tmp_path))

        assert frame is not None
        assert page.url == f"{BASE}/login"
        # Debug artifacts are written after each click so a future site change isn't a blind failure.
        assert list(tmp_path.glob("login_entry_*_after_terms_of_use.png"))
        assert list(tmp_path.glob("login_entry_*_after_disclaimer.html"))
        browser.close()


def test_accept_terms_of_use_noop_when_absent():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as p:
        browser, page = _page(p, {})
        page.set_content("<html><body><p>nothing</p></body></html>")
        assert _client()._accept_terms_of_use(page) is False
        browser.close()
