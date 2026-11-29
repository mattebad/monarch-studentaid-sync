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


def test_terms_of_use_dialog_then_agreements_reaches_username_form(tmp_path, monkeypatch):
    # Cookie-banner polling (3 s per call) is irrelevant to this flow; skip it to keep the test fast.
    monkeypatch.setattr(ServicerPortalClient, "_dismiss_cookie_banner", lambda *a, **k: None)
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


def test_visible_form_is_returned_even_when_deadline_has_passed(tmp_path, monkeypatch):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    import time as real_time
    from types import SimpleNamespace

    from studentaid_monarch_sync.portal import client as client_mod

    # Every clock read jumps 1000 s, so the 120 s deadline is already blown on the first check.
    ticks = iter(range(0, 10**9, 1000))
    fake_time = SimpleNamespace(time=lambda: float(next(ticks)), sleep=real_time.sleep, monotonic=real_time.monotonic)
    monkeypatch.setattr(client_mod, "time", fake_time)

    with sync_playwright() as p:
        browser, page = _page(p, {})
        page.set_content(LOGIN)
        assert _client()._ensure_login_form_visible(page, debug_dir=str(tmp_path)) is not None
        browser.close()
