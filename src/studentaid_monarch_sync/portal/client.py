from __future__ import annotations

import logging
import json
import os
import random
import re
import shutil
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from playwright.sync_api import Frame, Page, sync_playwright

from ..models import LoanSnapshot, PaymentAllocation
from ..util.dates import parse_us_date
from ..util.money import money_to_cents
from ..util.debug_bundle import create_debug_bundle
from .selectors import PortalSelectors


logger = logging.getLogger(__name__)


class LoginFormNotFoundError(RuntimeError):
    """
    Raised when we cannot locate the portal login form (username field) after trying common entry points.
    """


class PortalAccessDeniedError(RuntimeError):
    """
    Raised when the servicer portal returns HTTP 403 / Access Denied.
    """


@dataclass(frozen=True)
class PortalCredentials:
    username: str
    password: str
    # Used to answer a new-device identity challenge (account number/SSN + DOB) shown by
    # some servicers (e.g. EdFinancial) on an unrecognized device instead of an email code.
    account_number: str = ""
    date_of_birth: str = ""  # MM/DD/YYYY (also accepts MM-DD-YYYY or YYYY-MM-DD)
    ssn: str = ""


class ServicerPortalClient:
    """
    StudentAid servicer portal automation (typically `https://{provider}.studentaid.gov`).
    """

    def __init__(
        self,
        *,
        base_url: str,
        creds: PortalCredentials,
        selectors: Optional[PortalSelectors] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.creds = creds
        self.selectors = selectors or PortalSelectors()

        parsed = urlparse(self.base_url)
        self._canonical_host = (parsed.netloc or "").strip().lower()
        self._dark_host = f"dark.{self._canonical_host}" if self._canonical_host else ""
        # Provider slug derived from host (e.g. "edfinancial" from edfinancial.studentaid.gov).
        # Used to gate provider-specific behavior so other servicers are unaffected.
        self.provider = self._canonical_host.split(".")[0] if self._canonical_host else ""

        # Step-by-step debug (screenshots) — configured per `extract()` call.
        self._step_log_enabled: bool = False
        self._step_debug_enabled: bool = False
        self._step_counter: int = 0
        self._step_delay_ms: int = 0

        # Tracks whether _launch_browser used a real Chrome channel (affects UA override logic).
        self._using_real_chrome_channel: bool = False

    # ------------------------------------------------------------------
    # Shared browser bootstrap helpers (browser-compatibility hardened)
    # ------------------------------------------------------------------

    _BROWSER_COMPAT_LAUNCH_ARGS = [
        "--disable-blink-features=AutomationControlled",
    ]

    _WINDOWS_CHROME_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )

    _LINUX_CHROME_USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )

    _BROWSER_COMPAT_INIT_SCRIPT_TEMPLATE = r"""
    (() => {
      // Mask navigator.webdriver
      try { Object.defineProperty(navigator, 'webdriver', { get: () => undefined }); } catch (_) {}

      // Realistic languages
      try {
        Object.defineProperty(navigator, 'languages', {
          get: () => ['en-US', 'en'],
        });
      } catch (_) {}

      // Keep platform aligned with the chosen runtime/user-agent.
      try {
        Object.defineProperty(navigator, 'platform', {
          get: () => __NAVIGATOR_PLATFORM__,
        });
      } catch (_) {}

      // Chrome runtime presence (headless Chrome often lacks this)
      try {
        if (!window.chrome) { window.chrome = {}; }
        if (!window.chrome.runtime) { window.chrome.runtime = {}; }
        if (!window.chrome.app) { window.chrome.app = {}; }
        if (!window.chrome.csi) { window.chrome.csi = () => ({ startE: Date.now() }); }
      } catch (_) {}

      // Permissions query normalization
      try {
        const originalQuery = window.navigator.permissions?.query;
        if (originalQuery) {
          window.navigator.permissions.query = (parameters) =>
            parameters.name === 'notifications'
              ? Promise.resolve({ state: Notification.permission })
              : originalQuery(parameters);
        }
      } catch (_) {}

      // Headless Chrome often reports empty plugins/mimeTypes.
      try {
        if (!navigator.plugins || navigator.plugins.length === 0) {
          const fake = [
            { name: 'Chrome PDF Plugin' },
            { name: 'Chrome PDF Viewer' },
            { name: 'Native Client' },
          ];
          Object.defineProperty(navigator, 'plugins', {
            get: () => fake,
          });
        }
      } catch (_) {}

      try {
        if (!navigator.mimeTypes || navigator.mimeTypes.length === 0) {
          const fake = [{ type: 'application/pdf' }, { type: 'text/pdf' }];
          Object.defineProperty(navigator, 'mimeTypes', {
            get: () => fake,
          });
        }
      } catch (_) {}

      // Avoid obvious SwiftShader renderer fingerprints in headless.
      try {
        const _getParameter = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function (parameter) {
          if (parameter === 37445) return 'Google Inc. (Intel)';
          if (parameter === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics, OpenGL 4.1)';
          return _getParameter.apply(this, [parameter]);
        };
      } catch (_) {}

      // Best-effort cleanup of commonly checked CDP leak globals.
      try {
        for (const k of Object.keys(window)) {
          if (k.startsWith('cdc_')) {
            try { delete window[k]; } catch (_) {}
          }
        }
      } catch (_) {}
    })();
    """

    _CONSENT_DISMISS_SCRIPT = """
    (() => {
      const dismiss = () => {
        try {
          const accept = Array.from(document.querySelectorAll('button'))
            .find(b => /accept\\s+all/i.test((b.textContent || '').trim()));
          if (accept && /this\\s+site\\s+uses\\s+cookies/i.test(document.body?.innerText || '')) {
            accept.click();
          }
        } catch (_) {}

        try {
          const host = document.getElementById('transcend-consent-manager');
          const root = host && host.shadowRoot;
          if (root) {
            const accept = Array.from(root.querySelectorAll('button'))
              .find(b => /accept\\s+all/i.test((b.textContent || '').trim()));
            if (accept) accept.click();
          }
        } catch (_) {}

        try {
          const host = document.getElementById('transcend-consent-manager');
          if (host) {
            host.style.setProperty('display', 'none', 'important');
            host.style.setProperty('pointer-events', 'none', 'important');
          }
        } catch (_) {}
      };

      try {
        dismiss();
        new MutationObserver(() => dismiss()).observe(document.documentElement, { childList: true, subtree: true });
      } catch (_) {}
    })();
    """

    def _browser_compat_runtime(self) -> str:
        runtime = (os.getenv("STUDENTAID_MONARCH_RUNTIME") or "").strip().lower()
        if runtime in {"docker", "native"}:
            return runtime
        return "docker" if Path("/.dockerenv").exists() else "native"

    def _browser_compat_user_agent(self) -> str:
        if self._browser_compat_runtime() == "docker":
            return self._LINUX_CHROME_USER_AGENT
        return self._WINDOWS_CHROME_USER_AGENT

    def _browser_compat_platform(self) -> str:
        if self._browser_compat_runtime() == "docker":
            return "Linux x86_64"
        return "Win32"

    def _browser_compat_init_script(self) -> str:
        return self._BROWSER_COMPAT_INIT_SCRIPT_TEMPLATE.replace(
            "__NAVIGATOR_PLATFORM__",
            json.dumps(self._browser_compat_platform()),
        )

    def _launch_browser(self, p, *, headless: bool, slow_mo: int):
        """
        Launch Chromium with anti-detection defaults.

        For headless runs, prefer Chromium's newer headless mode by passing
        `--headless=new` and using `headless=False` at Playwright level.
        """
        args = list(self._BROWSER_COMPAT_LAUNCH_ARGS)
        launch_headless = bool(headless)
        if headless:
            args.append("--headless=new")
            launch_headless = False

        launch_kwargs = dict(headless=launch_headless, slow_mo=slow_mo, args=args)

        if headless:
            for channel in ("chrome", "msedge", None):
                try:
                    kw = {**launch_kwargs}
                    if channel is not None:
                        kw["channel"] = channel
                    browser = p.chromium.launch(**kw)
                    self._using_real_chrome_channel = channel is not None
                    return browser
                except Exception:
                    continue
            raise RuntimeError("Could not launch any Chromium-based browser (tried chrome, msedge, bundled).")

        try:
            browser = p.chromium.launch(**launch_kwargs)
            self._using_real_chrome_channel = False
            return browser
        except Exception as e:
            msg = str(e)
            if "Executable doesn't exist" not in msg and "Executable doesn't exist at" not in msg:
                raise
            logger.warning("Playwright Chromium executable missing; falling back to system browser channel. (%s)", msg)
            for channel in ("chrome", "msedge"):
                try:
                    browser = p.chromium.launch(**{**launch_kwargs, "channel": channel})
                    self._using_real_chrome_channel = True
                    return browser
                except Exception:
                    continue
            raise

    def _create_browser_context(self, browser, *, storage_state: Optional[str] = None):
        """
        Create a browser context with realistic fingerprint settings.
        """
        ctx_kwargs: dict = {
            "user_agent": self._browser_compat_user_agent(),
            "color_scheme": "light",
            "viewport": {"width": 1920, "height": 1080},
            "locale": "en-US",
            "extra_http_headers": {"Accept-Language": "en-US,en;q=0.9"},
        }
        if storage_state:
            ctx_kwargs["storage_state"] = storage_state

        return browser.new_context(**ctx_kwargs)

    def _install_context_hooks(self, ctx) -> None:
        """
        Install route rewrites, browser compatibility patches, and consent-manager dismissal on a browser context.
        """
        # Rewrite the occasionally-seen "dark" host back to the canonical host.
        try:
            if self._dark_host and self._canonical_host:
                def _rewrite(route, request) -> None:
                    url = request.url
                    fixed = url.replace(f"://{self._dark_host}", f"://{self._canonical_host}")
                    route.continue_(url=fixed)

                ctx.route(
                    re.compile(rf".*://{re.escape(self._dark_host)}/.*", re.I),
                    _rewrite,
                )
        except Exception:
            logger.debug("Failed to install dark-host rewrite route.", exc_info=True)

        ctx.add_init_script(self._browser_compat_init_script())
        ctx.add_init_script(self._CONSENT_DISMISS_SCRIPT)

    def _human_delay(self, page: Page, min_ms: int = 80, max_ms: int = 250) -> None:
        """Inject a small randomized delay to mimic human interaction timing."""
        page.wait_for_timeout(random.randint(min_ms, max_ms))

    def extract(
        self,
        *,
        groups: list[str],
        skip_loans: bool = False,
        headless: bool = True,
        storage_state_path: str = "data/servicer_storage_state.json",
        debug_dir: str = "data/debug",
        max_payments_to_scan: int = 10,
        payments_since: Optional[date] = None,
        mfa_code_provider: Optional[Callable[[], str]] = None,
        mfa_method: str = "email",
        force_fresh_session: bool = False,
        slow_mo_ms: int = 0,
        step_debug: bool = False,
        log_steps: bool = False,
        step_delay_ms: int = 0,
        manual_mfa: bool = False,
        allow_empty_loans: bool = False,
    ) -> tuple[list[LoanSnapshot], list[PaymentAllocation]]:
        # Configure per-run step logging/debug behavior.
        self._step_log_enabled = bool(step_debug or log_steps)
        self._step_debug_enabled = bool(step_debug)
        self._step_counter = 0
        self._step_delay_ms = int(step_delay_ms or 0)

        state_path = Path(storage_state_path) if storage_state_path else None
        Path(debug_dir).mkdir(parents=True, exist_ok=True)

        def _install_context_hooks(ctx) -> None:
            # Keep local callsites unchanged while delegating to the shared implementation.
            self._install_context_hooks(ctx)

        with sync_playwright() as p:
            browser = self._launch_browser(p, headless=headless, slow_mo=int(slow_mo_ms or 0))
            try:
                # Attempt 1: reuse stored session (unless force_fresh_session).
                # Attempt 2: fresh session (no stored cookies) — helpful when stored state causes
                # weird redirects (e.g. `dark.<provider>.studentaid.gov`) or other edge cases.
                attempts = 1 if force_fresh_session else 2

                for attempt_idx in range(attempts):
                    use_storage = (
                        attempt_idx == 0
                        and not force_fresh_session
                        and state_path is not None
                        and state_path.exists()
                    )

                    # Self-heal: if the persisted Playwright storage_state JSON is corrupted, quarantine it and
                    # fall back to a fresh session (or restore from .bak if available).
                    if use_storage and state_path is not None:
                        use_storage = self._validate_or_restore_storage_state(state_path)

                    storage = str(state_path) if use_storage else None

                    ctx = None
                    try:
                        ctx = self._create_browser_context(browser, storage_state=storage)
                    except Exception as e:
                        # If storage_state is invalid/corrupt, Playwright can fail before we ever get a Page.
                        if use_storage and state_path is not None:
                            logger.warning(
                                "Failed to create browser context with stored session; falling back to fresh session. (%s)",
                                e,
                            )
                            self._quarantine_file(state_path, prefix="storage_state")
                            use_storage = False
                            ctx = self._create_browser_context(browser, storage_state=None)
                        else:
                            raise

                    _install_context_hooks(ctx)

                    page = ctx.new_page()
                    try:
                        self._step(page, debug_dir=debug_dir, name=f"start_attempt_{attempt_idx+1}")
                        self._login(
                            page,
                            mfa_code_provider=mfa_code_provider,
                            mfa_method=mfa_method,
                            debug_dir=debug_dir,
                            manual_mfa=manual_mfa,
                        )

                        # Persist session state to reduce MFA prompts (best-effort).
                        if state_path is not None:
                            state_path.parent.mkdir(parents=True, exist_ok=True)
                            ctx.storage_state(path=str(state_path))
                            self._backup_storage_state(state_path)

                        if skip_loans:
                            logger.info("Skipping loan details extraction (--skip-loans).")
                            loans: list[LoanSnapshot] = []
                        else:
                            loans = self._extract_loans(
                                page,
                                groups=groups,
                                debug_dir=debug_dir,
                                allow_empty_loans=bool(allow_empty_loans),
                            )
                        payments = self._extract_payment_allocations(
                            page,
                            groups=groups,
                            debug_dir=debug_dir,
                            max_payments_to_scan=max_payments_to_scan,
                            payments_since=payments_since,
                            expected_groups=set(groups) if groups else None,
                        )
                        return loans, payments
                    except Exception as e:
                        # If the first attempt fails, retry once with a fresh session.
                        #
                        # We always do this for browser/DNS error pages, and we also do it for the common
                        # "login form not found" scenario which can happen when a persisted storage_state
                        # lands us on an unexpected intermediate page.
                        if attempt_idx == 0 and not force_fresh_session:
                            retry_for_browser_error = self._looks_like_browser_error(page)
                            retry_for_login_form = (
                                use_storage
                                and isinstance(e, LoginFormNotFoundError)
                                and not self._looks_logged_in(page)
                            )
                            retry_for_access_denied = isinstance(e, PortalAccessDeniedError)
                            if retry_for_browser_error or retry_for_login_form or retry_for_access_denied:
                                logger.warning(
                                    "Portal navigation/login failed%s; retrying once with a fresh session (no stored cookies).",
                                    " (stored session)" if use_storage else "",
                                )
                                self._save_debug(page, debug_dir=debug_dir, name_prefix="retry_fresh_session")
                                continue
                        raise
                    finally:
                        ctx.close()
            finally:
                browser.close()

    def discover_loan_groups(
        self,
        *,
        headless: bool = True,
        storage_state_path: str = "data/servicer_storage_state.json",
        debug_dir: str = "data/debug",
        mfa_code_provider: Optional[Callable[[], str]] = None,
        mfa_method: str = "email",
        force_fresh_session: bool = False,
        slow_mo_ms: int = 0,
        step_debug: bool = False,
        step_delay_ms: int = 0,
        manual_mfa: bool = False,
    ) -> list[tuple[str, str]]:
        """
        Log into the servicer portal and return discovered loan groups.

        Returns: list of (group_token, group_label)
        - group_token: short ID suitable for LOAN_GROUPS (e.g. "AA", "1-01") when parseable
        - group_label: raw label after "Group:" (may include extra words)
        """
        # Configure per-run step debug behavior.
        self._step_debug_enabled = step_debug
        self._step_counter = 0
        self._step_delay_ms = int(step_delay_ms or 0)

        state_path = Path(storage_state_path) if storage_state_path else None
        Path(debug_dir).mkdir(parents=True, exist_ok=True)

        def _install_context_hooks(ctx) -> None:
            self._install_context_hooks(ctx)

        with sync_playwright() as p:
            browser = self._launch_browser(p, headless=headless, slow_mo=int(slow_mo_ms or 0))
            try:
                for attempt_idx in range(2):
                    use_storage = (
                        attempt_idx == 0 and not force_fresh_session and state_path is not None and state_path.exists()
                    )
                    if use_storage and state_path is not None:
                        use_storage = self._validate_or_restore_storage_state(state_path)

                    storage = str(state_path) if use_storage else None

                    ctx = None
                    try:
                        ctx = self._create_browser_context(browser, storage_state=storage)
                    except Exception as e:
                        if use_storage and state_path is not None:
                            logger.warning(
                                "Failed to create browser context with stored session; falling back to fresh session. (%s)",
                                e,
                            )
                            self._quarantine_file(state_path, prefix="storage_state")
                            use_storage = False
                            ctx = self._create_browser_context(browser, storage_state=None)
                        else:
                            raise

                    _install_context_hooks(ctx)

                    page = ctx.new_page()
                    try:
                        self._step(page, debug_dir=debug_dir, name=f"discover_start_attempt_{attempt_idx+1}")
                        self._login(
                            page,
                            mfa_code_provider=mfa_code_provider,
                            mfa_method=mfa_method,
                            debug_dir=debug_dir,
                            manual_mfa=manual_mfa,
                        )

                        if state_path is not None:
                            state_path.parent.mkdir(parents=True, exist_ok=True)
                            ctx.storage_state(path=str(state_path))
                            self._backup_storage_state(state_path)

                        # Navigate to loan details and parse "Group:" headers.
                        self._wait_for_post_login_ready(page, debug_dir=debug_dir, timeout_ms=90_000)
                        if self.provider == "edfinancial":
                            return self._edf_discover_loan_groups(page, debug_dir=debug_dir)
                        self._goto_section(page, self.selectors.nav_my_loans_text, debug_dir=debug_dir)

                        # Some portals render multiple "My Loans" targets (nav, dashboard cards, footer).
                        # We try to click the most likely navigation candidate first, but still keep a hard
                        # fallback: if clicks don't land us on the loan details view, go directly by URL.
                        if not self._wait_for_body_text_contains(page, "Group:", timeout_ms=15_000):
                            try:
                                page.goto(f"{self.base_url}/loan-details", wait_until="domcontentloaded")
                                self._wait_for_settle(page, timeout_ms=30_000)
                            except Exception:
                                # We'll validate below; if still not loaded, we'll raise with debug artifacts.
                                pass

                        if not self._wait_for_body_text_contains(page, "Group:", timeout_ms=30_000):
                            self._save_debug(page, debug_dir=debug_dir, name_prefix="discover_groups_not_loaded")
                            raise RuntimeError(
                                f"Loan details page did not load (missing 'Group:' sections). url={getattr(page, 'url', '')!r}"
                            )

                        body = page.inner_text("body")
                        sections = self._extract_all_group_sections(body)
                        groups: list[tuple[str, str]] = []
                        seen: set[str] = set()
                        for token, label, _ in sections:
                            key = token or label
                            if not key or key in seen:
                                continue
                            groups.append((token, label))
                            seen.add(key)
                        return groups
                    except Exception as e:
                        if attempt_idx == 0 and not force_fresh_session:
                            retry_for_browser_error = self._looks_like_browser_error(page)
                            retry_for_login_form = (
                                use_storage and isinstance(e, LoginFormNotFoundError) and not self._looks_logged_in(page)
                            )
                            retry_for_access_denied = isinstance(e, PortalAccessDeniedError)
                            if retry_for_browser_error or retry_for_login_form or retry_for_access_denied:
                                logger.warning(
                                    "Portal navigation/login failed%s; retrying once with a fresh session (no stored cookies).",
                                    " (stored session)" if use_storage else "",
                                )
                                self._save_debug(page, debug_dir=debug_dir, name_prefix="discover_retry_fresh_session")
                                continue
                        raise
                    finally:
                        ctx.close()
            finally:
                browser.close()

    def browse_and_capture(
        self,
        *,
        debug_dir: str,
        log_file: str,
        out_dir: str = "data/debug",
        headless: bool = False,
        storage_state_path: str = "data/servicer_storage_state.json",
        mfa_code_provider: Optional[Callable[[], str]] = None,
        mfa_method: str = "email",
        force_fresh_session: bool = False,
        slow_mo_ms: int = 0,
        manual_mfa: bool = False,
        no_login: bool = False,
    ) -> Path:
        """
        Open a browser for manual portal exploration while capturing HTML+screenshots on navigation.

        - If no_login=False, we attempt to authenticate first using the normal automation (and optional manual MFA).
        - Captures are written to debug_dir (auto-generated if empty), and then zipped into a debug bundle when the
          browser is closed.
        """
        provider = (self._canonical_host.split(".", 1)[0] if self._canonical_host else "").strip().lower()
        stamp = time.strftime("%Y%m%d_%H%M%S")
        cap_dir = Path(debug_dir) if debug_dir else Path(out_dir) / f"browse_capture_{provider or 'servicer'}_{stamp}"
        cap_dir.mkdir(parents=True, exist_ok=True)

        state_path = Path(storage_state_path) if storage_state_path else None

        def _sanitize(s: str) -> str:
            return re.sub(r"[^a-zA-Z0-9_-]+", "_", (s or "")).strip("_")[:80] or "page"

        capture_counter = {"n": 0}
        last_url_by_page: dict[int, str] = {}

        def _capture(page: Page, *, reason: str) -> None:
            try:
                url = getattr(page, "url", "") or ""
            except Exception:
                url = ""

            pid = id(page)
            prev = last_url_by_page.get(pid, "")
            if url and prev == url and reason != "manual":
                return
            last_url_by_page[pid] = url

            capture_counter["n"] += 1
            n = capture_counter["n"]
            name = _sanitize(url.split("?", 1)[0].split("#", 1)[0]) if url else "unknown"
            prefix = f"cap_{n:03d}_{_sanitize(reason)}_{name}"

            try:
                page.screenshot(path=str(cap_dir / f"{prefix}.png"), full_page=True)
            except Exception:
                pass
            try:
                (cap_dir / f"{prefix}.html").write_text(page.content(), encoding="utf-8")
            except Exception:
                pass
            try:
                (cap_dir / f"{prefix}.txt").write_text(page.inner_text("body"), encoding="utf-8")
            except Exception:
                pass

        def _install_context_hooks(ctx) -> None:
            self._install_context_hooks(ctx)

        bundle_path: Optional[Path] = None
        err: Optional[BaseException] = None
        try:
            with sync_playwright() as p:
                browser = self._launch_browser(p, headless=headless, slow_mo=int(slow_mo_ms or 0))
                try:
                    storage = None
                    if state_path and state_path.exists() and not force_fresh_session:
                        if self._validate_or_restore_storage_state(state_path):
                            storage = str(state_path)

                    ctx = self._create_browser_context(browser, storage_state=storage)
                    try:
                        _install_context_hooks(ctx)

                        page = ctx.new_page()

                        # Capture on URL changes (SPA navigations) + initial load.
                        def _on_nav(frame) -> None:
                            try:
                                if frame == page.main_frame:
                                    _capture(page, reason="navigate")
                            except Exception:
                                pass

                        page.on("framenavigated", _on_nav)

                        page.goto(self.base_url, wait_until="domcontentloaded")
                        self._wait_for_settle(page)
                        _capture(page, reason="start")

                        if not no_login:
                            self._login(
                                page,
                                mfa_code_provider=mfa_code_provider,
                                mfa_method=mfa_method,
                                debug_dir=str(cap_dir),
                                manual_mfa=manual_mfa,
                            )
                            if state_path is not None:
                                state_path.parent.mkdir(parents=True, exist_ok=True)
                                ctx.storage_state(path=str(state_path))
                                self._backup_storage_state(state_path)
                            _capture(page, reason="after_login")

                        print(
                            "Browser is open for manual navigation. When finished, either close the tab/window "
                            "or quit the browser. A debug bundle zip will be created on exit."
                        )

                        # Wait until either the page closes OR the browser disconnects.
                        # Some platforms keep the app alive after closing the last window; polling avoids hangs.
                        while True:
                            try:
                                if page.is_closed():
                                    break
                            except Exception:
                                break
                            try:
                                if not browser.is_connected():
                                    break
                            except Exception:
                                break
                            try:
                                page.wait_for_timeout(500)
                            except Exception:
                                break
                    finally:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except BaseException as e:
            # Still produce a bundle even if Playwright/browser exits unexpectedly or user Ctrl+C's.
            err = e
        finally:
            try:
                # Always write a bundle on exit (even if an exception occurred).
                bundle_path = create_debug_bundle(
                    debug_dir=str(cap_dir),
                    log_file=log_file,
                    out_dir=out_dir,
                    provider=provider,
                )
            except Exception:
                # If bundling fails, surface the original error if any.
                if err:
                    raise
                raise

        if err:
            # Preserve Ctrl+C semantics but still return the bundle path via message.
            if isinstance(err, KeyboardInterrupt):
                return bundle_path  # type: ignore[return-value]
            raise RuntimeError(f"browse-portal ended due to error: {err}. Debug bundle: {bundle_path}") from err

        return bundle_path  # type: ignore[return-value]
    def _storage_state_backup_path(self, state_path: Path) -> Path:
        # e.g. data/servicer_storage_state_nelnet.json -> data/servicer_storage_state_nelnet.json.bak
        return state_path.with_name(state_path.name + ".bak")

    def _validate_or_restore_storage_state(self, state_path: Path) -> bool:
        """
        Return True if we should use `state_path` as Playwright storage_state.

        If the JSON is corrupted, we quarantine it and attempt to restore from `<file>.bak`.
        If that fails, return False so the caller uses a fresh session.
        """
        try:
            raw = state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and ("cookies" in data or "origins" in data):
                return True
        except Exception:
            pass

        logger.warning("storage_state file is invalid JSON; ignoring and attempting restore from backup: %s", state_path)
        self._quarantine_file(state_path, prefix="storage_state")

        bak = self._storage_state_backup_path(state_path)
        if bak.exists():
            try:
                raw = bak.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict) and ("cookies" in data or "origins" in data):
                    shutil.copy2(bak, state_path)
                    logger.warning("Restored storage_state from backup: %s", bak)
                    return True
            except Exception:
                logger.debug("Failed to restore storage_state from backup.", exc_info=True)

        return False

    def _backup_storage_state(self, state_path: Path) -> None:
        """
        Best-effort: keep a last-known-good copy of Playwright storage_state so we can self-heal if the JSON corrupts.
        """
        try:
            bak = self._storage_state_backup_path(state_path)
            # Only write a backup if the JSON looks valid.
            if self._validate_or_restore_storage_state(state_path):
                shutil.copy2(state_path, bak)
        except Exception:
            logger.debug("Failed to write storage_state backup.", exc_info=True)

    def _quarantine_file(self, path: Path, *, prefix: str) -> None:
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path.replace(path.with_name(f"{prefix}.{path.name}.corrupt-{stamp}"))
        except Exception:
            logger.debug("Failed to quarantine file=%s", path, exc_info=True)

    def _login(
        self,
        page: Page,
        *,
        mfa_code_provider: Optional[Callable[[], str]],
        mfa_method: str,
        debug_dir: str,
        manual_mfa: bool = False,
    ) -> None:
        try:
            # Catch mid-session 403s as well (not just on the initial goto).
            # Some servicer portals return a bare 403 page with minimal body content.
            saw_403_document = {"value": False}
            def _on_response(resp) -> None:
                try:
                    if resp.status == 403:
                        # Only treat 403 as fatal when it is for the main document navigation.
                        # Some portals may return 403 for subresources; failing fast on those
                        # can create false positives.
                        try:
                            req = resp.request
                            if req.resource_type == "document" and req.frame == page.main_frame:
                                saw_403_document["value"] = True
                        except Exception:
                            pass
                        self._save_debug(page, debug_dir=debug_dir, name_prefix="access_denied_403_response")
                except Exception:
                    pass

            page.on("response", _on_response)

            page.goto(self.base_url, wait_until="domcontentloaded")
            self._wait_for_settle(page)
            if saw_403_document["value"]:
                # Prefer failing fast into the retry loop rather than continuing to parse a blocked session.
                self._raise_if_access_denied(page, debug_dir=debug_dir)
            self._raise_if_access_denied(page, debug_dir=debug_dir)
            self._step(page, debug_dir=debug_dir, name="after_goto")
            self._dismiss_cookie_banner(page)
            self._step(page, debug_dir=debug_dir, name="after_cookie_dismiss")

            # The portal sometimes routes through an OIDC callback loading page ("Please wait while we gather your data.")
            # before it finishes establishing the session. On slower machines (NAS), this can race our extraction.
            self._wait_for_post_login_ready(page, debug_dir=debug_dir, timeout_ms=60_000)
            self._step(page, debug_dir=debug_dir, name="after_post_login_ready")

            # The portal is a SPA; on slower machines the authenticated dashboard may render a few seconds
            # after DOMContentLoaded (even if storage_state is valid). Wait until we're sure we're either
            # logged in, on the login form, or on an MFA step.
            self._wait_for_auth_state_known(page, debug_dir=debug_dir, timeout_ms=25_000)
            self._step(page, debug_dir=debug_dir, name="after_auth_state_known")

            # If we already have a valid session (storage_state), the portal may land us directly on
            # /dashboard or /loan-details. In that case, skip credential + MFA flow entirely.
            if self._looks_logged_in(page):
                self._step(page, debug_dir=debug_dir, name="already_logged_in")
                return

            frame = self._ensure_login_form_visible(page, debug_dir=debug_dir)
            if frame is None:
                # The SPA may finish routing to the authenticated dashboard while we're trying to locate
                # the login form. Treat that as success.
                self._step(page, debug_dir=debug_dir, name="already_logged_in_after_waiting_for_form")
                return
            self._step(page, debug_dir=debug_dir, name="login_form_visible")

            def _first_visible(scope, selector: str):
                loc = scope.locator(selector)
                try:
                    n = min(int(loc.count()), 25)
                except Exception:
                    n = 0
                for i in range(n):
                    cand = loc.nth(i)
                    try:
                        if cand.is_visible():
                            return cand
                    except Exception:
                        continue
                return None

            user_input = _first_visible(frame, self.selectors.username_input)
            if user_input is None:
                # Common on portals that render hidden template inputs or gate the login UI behind a disclaimer.
                self._save_debug(page, debug_dir=debug_dir, name_prefix="login_username_not_visible")
                raise LoginFormNotFoundError("Login form username field found but none are visible.")

            user_input.fill(self.creds.username)
            self._step(page, debug_dir=debug_dir, name="username_filled")

            # Some logins are two-step (username -> next -> password)
            pwd_input = _first_visible(frame, self.selectors.password_input)
            if pwd_input is None:
                self._click_first_by_texts(frame, self.selectors.sign_in_submit_texts)
                self._wait_for_settle(page)
                pwd_input = _first_visible(frame, self.selectors.password_input)

            if pwd_input is None:
                self._save_debug(page, debug_dir=debug_dir, name_prefix="login_password_not_visible")
                raise LoginFormNotFoundError("Login form password field found but none are visible.")

            pwd_input.fill(self.creds.password)
            self._step(page, debug_dir=debug_dir, name="password_filled")
        except Exception:
            self._save_debug(page, debug_dir=debug_dir, name_prefix="login_failure")
            raise

        # Try common sign-in patterns by button text (button or link)
        self._click_first_by_texts(page, self.selectors.sign_in_submit_texts)

        page.wait_for_timeout(1500)

        # EdFinancial: on an unrecognized device the portal shows an identity challenge
        # (account number/SSN + DOB) before/instead of an email code. Handle it first.
        self._maybe_complete_device_verification(page, debug_dir=debug_dir, manual_mfa=manual_mfa)

        # Passing that challenge can land us on the authenticated dashboard, whose numeric
        # inputs (e.g. "Custom Pay") can look like a code field. Only treat the page as MFA
        # when not already logged in. Gated to edfinancial so other providers are unchanged.
        already_logged_in = self.provider == "edfinancial" and self._looks_logged_in(page)
        if not already_logged_in and self._looks_like_mfa(page):
            if mfa_method != "email":
                raise RuntimeError(f"Only email MFA is supported by this automation (got: {mfa_method})")
            self._step(page, debug_dir=debug_dir, name="mfa_detected")

            if manual_mfa:
                logger.info(
                    "Manual MFA mode: complete the MFA in the opened browser (enter the code + click Verify)."
                )
                # Wait until we are no longer on an MFA-looking page.
                deadline = time.time() + 180
                while time.time() < deadline:
                    if not self._looks_like_mfa(page):
                        break
                    page.wait_for_timeout(500)
                if self._looks_like_mfa(page):
                    self._save_debug(page, debug_dir=debug_dir, name_prefix="mfa_manual_timeout")
                    raise TimeoutError("Timed out waiting for manual MFA completion.")
            else:
                if not mfa_code_provider:
                    raise RuntimeError(
                        "The portal prompted for MFA but no mfa_code_provider was provided. "
                        "Provide Gmail IMAP config or re-run with --manual-mfa (headful)."
                    )
                try:
                    self._complete_email_mfa(page, mfa_code_provider, debug_dir=debug_dir)
                except Exception:
                    # MFA failures are common during early automation; capture exact screen state.
                    self._save_debug(page, debug_dir=debug_dir, name_prefix="mfa_failure")
                    raise

        # Give the app time to settle after login.
        self._wait_for_settle(page, timeout_ms=30_000)
        # After submitting credentials/MFA, the portal often shows a callback loading screen briefly.
        self._wait_for_post_login_ready(page, debug_dir=debug_dir, timeout_ms=90_000)

        # Ensure we truly ended in an authenticated session before proceeding.
        if not self._looks_logged_in(page):
            self._save_debug(page, debug_dir=debug_dir, name_prefix="login_not_completed")
            reason = self._best_effort_login_failure_reason(page)
            if reason:
                raise RuntimeError(reason)
            raise RuntimeError(
                "Portal login did not complete (not authenticated after credentials/MFA). "
                "This may indicate invalid credentials, a redirect loop, or a stuck post-login callback."
            )

        self._step(page, debug_dir=debug_dir, name="login_complete")

    def _best_effort_login_failure_reason(self, page: Page) -> Optional[str]:
        """
        Try to produce an actionable login failure message from the portal UI.

        This is intentionally conservative: if we can't find a clear message, return None and let the
        caller raise a generic error (with debug artifacts saved).
        """
        try:
            body = page.inner_text("body")
        except Exception:
            body = ""

        txt = (body or "").strip()
        if not txt:
            return None

        # Common invalid-credential wording observed on Aidvantage.
        if re.search(r"can\\s*'\\s*t\\s+find\\s+the\\s+user\\s+id\\s+and\\s+password\\s+combination", txt, re.I):
            attempts_left = None
            m = re.search(r"You\\s+have\\s+(\\d+)\\s+more\\s+attempts?", txt, re.I)
            if m:
                attempts_left = m.group(1)

            extra = f" (attempts left: {attempts_left})" if attempts_left else ""
            return (
                "Login failed: the servicer portal rejected your User ID / Password. "
                "Double-check SERVICER_USERNAME and SERVICER_PASSWORD and try again."
                f"{extra}"
            )

        # Generic invalid/incorrect password messages.
        if re.search(r"(invalid|incorrect).*(user\\s*id|username|password)", txt, re.I):
            return (
                "Login failed: the servicer portal reports your credentials are invalid/incorrect. "
                "Double-check SERVICER_USERNAME and SERVICER_PASSWORD and try again."
            )

        # Account lock / throttling hints.
        if re.search(r"account\\s+will\\s+be\\s+locked|account\\s+locked|too\\s+many\\s+attempts", txt, re.I):
            return (
                "Login failed: the portal indicates your account may be locked or you are out of attempts. "
                "Try logging in manually in a browser to confirm account status, then retry."
            )

        return None

    def _looks_logged_in(self, page: Page) -> bool:
        """
        Heuristic detection of an already-authenticated session.
        """
        # --- Strong "logged out" signals ---
        # The portal sometimes keeps you on `/welcome` even if storage_state exists; do NOT treat that as logged in
        # when the page clearly offers login/registration CTAs.
        try:
            login_btn = page.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I))
            if login_btn.count() > 0:
                # If the welcome/register CTAs are present alongside a Log In button, we're logged out.
                if (
                    page.get_by_text("Create Online Account", exact=False).count() > 0
                    or page.get_by_text("Create an Account", exact=False).count() > 0
                ):
                    return False
                if page.get_by_text("Previously logged in", exact=False).count() > 0:
                    return False
        except Exception:
            pass

        # If the login form is present, we're not authenticated.
        try:
            if self._find_frame_with_selector(page, self.selectors.username_input) is not None:
                return False
        except Exception:
            pass

        try:
            url = page.url or ""
            if (
                "/dashboard" in url
                or "/loan-details" in url
                or "/payments/" in url
                or "/payment-activity" in url
                or "/manage" in url
            ):
                return True
        except Exception:
            pass

        # Headings that only appear for authenticated users
        for txt in ("Manage My Account", "My Loans for Account", "Payment Activity"):
            try:
                if page.get_by_text(txt, exact=False).count() > 0:
                    return True
            except Exception:
                continue

        # EdFinancial Account Summary signals (gated so other providers are unaffected).
        if self.provider == "edfinancial":
            for txt in ("Total Current Balance", "Total Payment Due", "$0 Balance Loans"):
                try:
                    if page.get_by_text(txt, exact=False).count() > 0:
                        return True
                except Exception:
                    continue

        # Authenticated main navigation items (stable in HTML snapshots).
        try:
            # "My Loans" primary nav link points to /loan-details when authenticated.
            if page.locator('a[href="/loan-details"]').count() > 0:
                return True
        except Exception:
            pass
        try:
            # Payments dropdown button ("Payments") exists in authenticated nav.
            if page.locator('button#Payments').count() > 0:
                return True
        except Exception:
            pass
        try:
            # Profile dropdown button ("Matthew" in your screenshot) exists in authenticated nav.
            if page.locator("button#myProfileButton").count() > 0:
                return True
        except Exception:
            pass

        # Sign-out UI is a strong signal we are authenticated.
        for pat in (r"sign\s*out", r"log\s*out"):
            try:
                if page.get_by_role("link", name=re.compile(pat, re.I)).count() > 0:
                    return True
            except Exception:
                pass
            try:
                if page.get_by_role("button", name=re.compile(pat, re.I)).count() > 0:
                    return True
            except Exception:
                pass

        return False

    def _ensure_login_form_visible(self, page: Page, *, debug_dir: str) -> Optional[Frame]:
        """
        The portal may show a landing page with a "Sign in" button/link, or may render the form inside an iframe.
        This tries to get us to the actual login form and returns the frame containing it.
        """
        # Fail fast: a healthy flow reaches the form in well under a minute; don't burn ~25 min on a changed site.
        deadline = time.time() + 120
        click_timeout_ms = 5_000
        # Try a few times: click sign-in entry, then re-check for form.
        for i in range(8):
            # If the app finishes routing to an authenticated dashboard while we're hunting for the login form,
            # bail out and let the caller treat this as "already logged in".
            if self._looks_logged_in(page):
                return None

            frame = self._find_frame_with_selector(page, self.selectors.username_input, require_visible=True)
            if frame:
                return frame

            # Checked after the form lookups so a form that is already visible is never skipped by the deadline.
            if time.time() > deadline:
                break

            # Ensure consent UI isn't intercepting clicks.
            self._dismiss_cookie_banner(page, timeout_ms=3_000)

            # CRI Terms of Use dialog (not aria-modal, so the generic overlay dismisser misses it).
            if self._accept_terms_of_use(page):
                self._save_debug(page, debug_dir=debug_dir, name_prefix=f"login_entry_{i}_after_terms_of_use")

            # Clear any modal/dialog overlay whose backdrop would swallow the "Log In" click
            # (servicers pop announcement banners here; e.g. EdFinancial ~July 2026).
            self._dismiss_blocking_overlay(page)

            # Some portals gate the login form behind a federal usage disclaimer ("Accept / Decline").
            # Example: Aidvantage renders the inputs in HTML but hidden until clicking `button#Accept`.
            # CRI serves it on /account/agreements (button#accept-disclaimer) after clicking Log In.
            try:
                looks_like_disclaimer = (
                    page.get_by_text("Please Read Before Continuing", exact=False).count() > 0
                    or page.get_by_text("Unauthorized use of this information system", exact=False).count() > 0
                )
                accept = page.locator(self.selectors.federal_disclaimer_accept_selector)
                if looks_like_disclaimer and accept.count() > 0 and accept.first.is_visible():
                    accept.first.click(timeout=click_timeout_ms, no_wait_after=True)
                    self._wait_for_settle(page, timeout_ms=20_000)
                    self._step(page, debug_dir=debug_dir, name="after_accept_disclaimer")
                    self._save_debug(page, debug_dir=debug_dir, name_prefix=f"login_entry_{i}_after_disclaimer")
                    continue
            except Exception:
                pass

            # Some flows show a pre-login choice page (Access Your Account vs Make a Payment...).
            if self._maybe_complete_login_choice(page):
                self._wait_for_settle(page, timeout_ms=20_000)
                self._step(page, debug_dir=debug_dir, name="after_login_choice")
                self._save_debug(page, debug_dir=debug_dir, name_prefix=f"login_entry_{i}_after_login_choice")
                continue

            # Try clicking a "Sign in / Log in" entry point if present.
            self._click_first_by_texts(
                page, self.selectors.sign_in_entry_texts, ignore_missing=True, timeout_ms=click_timeout_ms
            )

            # Fallback: some entry points aren't exposed as semantic buttons/links.
            for t in self.selectors.sign_in_entry_texts:
                try:
                    cand = page.get_by_text(t, exact=False)
                    if cand.count() > 0:
                        cand.first.click(timeout=click_timeout_ms, no_wait_after=True)
                        break
                except Exception:
                    continue

            self._wait_for_settle(page)
            self._step(page, debug_dir=debug_dir, name="after_click_signin_entry")
            self._save_debug(page, debug_dir=debug_dir, name_prefix=f"login_entry_{i}_after_signin_click")

        self._save_debug(page, debug_dir=debug_dir, name_prefix="login_form_not_found")
        raise LoginFormNotFoundError("Could not find login form (username field) on page")

    def _accept_terms_of_use(self, page: Page) -> bool:
        """
        Accept the CRI "Before You Can Continue" Terms of Use dialog if shown. Returns True if clicked.
        """
        try:
            btn = page.locator(self.selectors.terms_of_use_accept_selector).first
            if not btn.is_visible():
                return False
            btn.click(timeout=5_000, no_wait_after=True)
        except Exception:
            return False
        try:
            btn.wait_for(state="hidden", timeout=5_000)
        except Exception:
            pass
        return True

    def _wait_for_auth_state_known(self, page: Page, *, debug_dir: str, timeout_ms: int = 25_000) -> None:
        """
        The portal is a SPA and sometimes renders the authenticated dashboard a few seconds after DOMContentLoaded,
        especially on slower machines. This waits until we can confidently classify the page as one of:
        - already authenticated
        - login form visible (username input present)
        - MFA flow visible

        This is intentionally best-effort (no exception) because portal pages vary; it just reduces race conditions.
        """
        deadline = time.time() + (timeout_ms / 1000)
        login_cta_re = re.compile(r"^\s*(sign\s*in|log\s*in|login)\s*$", re.I)
        while time.time() < deadline:
            # Keep overlays out of the way while we wait.
            self._dismiss_cookie_banner(page, timeout_ms=3_000)

            if self._looks_logged_in(page):
                return

            try:
                if self._find_frame_with_selector(page, self.selectors.username_input, require_visible=True) is not None:
                    return
            except Exception:
                pass

            if self._looks_like_mfa(page):
                return

            # If a login CTA is present, we already know we're in a "logged out" state.
            # No need to burn the full timeout just to classify this page.
            try:
                if page.get_by_role("button", name=login_cta_re).count() > 0:
                    return
            except Exception:
                pass
            try:
                if page.get_by_role("link", name=login_cta_re).count() > 0:
                    return
            except Exception:
                pass

            page.wait_for_timeout(500)

    def _maybe_complete_login_choice(self, page: Page) -> bool:
        """
        On the portal welcome/login flow, there's a page with radio choices:
        - Access Your Account (desired)
        - Make a Payment for Someone Else
        and a Continue button.
        """
        try:
            # Primary detection via stable attributes from the HTML snapshot.
            borrower_radio = page.locator(self.selectors.login_choice_borrower_radio_selector)
            continue_btn = page.locator(self.selectors.login_choice_continue_selector)
            if borrower_radio.count() > 0 and continue_btn.count() > 0:
                self._dismiss_cookie_banner(page)

                try:
                    borrower_radio.first.check()
                except Exception:
                    borrower_radio.first.click()

                continue_btn.first.click()

                # The portal shows a federal usage disclaimer dialog after clicking Continue.
                try:
                    accept = page.locator(self.selectors.federal_disclaimer_accept_selector).first
                    accept.wait_for(state="visible", timeout=10_000)
                    accept.click()
                except Exception:
                    # If no disclaimer appears (or it was already accepted), continue.
                    pass

                self._wait_for_settle(page, timeout_ms=20_000)
                return True

            # Detect by presence of the radio / label text.
            access_radio = page.get_by_role(
                "radio", name=re.compile(re.escape(self.selectors.login_choice_access_text), re.I)
            )
            if access_radio.count() == 0:
                # Sometimes the label isn't wired to radio role correctly; fall back to text.
                if page.get_by_text(self.selectors.login_choice_access_text, exact=False).count() == 0:
                    return False

            # Ensure cookie banner isn't blocking.
            self._dismiss_cookie_banner(page)

            # Select the desired option.
            if access_radio.count() > 0:
                try:
                    access_radio.first.check()
                except Exception:
                    access_radio.first.click()
            else:
                # Click the label text as fallback
                page.get_by_text(self.selectors.login_choice_access_text, exact=False).first.click()

            # Click Continue
            cont = page.get_by_role(
                "button", name=re.compile(re.escape(self.selectors.login_choice_continue_text), re.I)
            )
            if cont.count() > 0:
                cont.first.click()
                # Attempt to accept disclaimer if prompted
                try:
                    accept = page.locator(self.selectors.federal_disclaimer_accept_selector).first
                    accept.wait_for(state="visible", timeout=10_000)
                    accept.click()
                except Exception:
                    pass
                return True

            # Sometimes Continue is a link-styled button
            cont_link = page.get_by_role(
                "link", name=re.compile(re.escape(self.selectors.login_choice_continue_text), re.I)
            )
            if cont_link.count() > 0:
                cont_link.first.click()
                try:
                    accept = page.locator(self.selectors.federal_disclaimer_accept_selector).first
                    accept.wait_for(state="visible", timeout=10_000)
                    accept.click()
                except Exception:
                    pass
                return True

            return False
        except Exception:
            logger.debug("Failed while attempting login-choice step; continuing.", exc_info=True)
            return False

    def _find_frame_with_selector(self, page: Page, selector: str, *, require_visible: bool = False) -> Optional[Frame]:
        for frame in page.frames:
            try:
                loc = frame.locator(selector)
                if loc.count() <= 0:
                    continue
                if not require_visible:
                    return frame
                # Only consider the selector "present" if at least one match is visible.
                # Some portals render hidden template inputs behind a disclaimer gate.
                for i in range(min(int(loc.count()), 25)):
                    try:
                        if loc.nth(i).is_visible():
                            return frame
                    except Exception:
                        continue
            except Exception:
                continue
        return None

    def _click_first_by_texts(
        self, scope, texts: tuple[str, ...], *, ignore_missing: bool = False, timeout_ms: Optional[int] = None
    ) -> None:
        """
        Click the first matching button/link by accessible name. `scope` can be Page or Frame.
        """
        for t in texts:
            # button
            try:
                btn = scope.get_by_role("button", name=re.compile(re.escape(t), re.I))
                if btn.count() > 0:
                    btn.first.click(timeout=timeout_ms, no_wait_after=timeout_ms is not None)
                    return
            except Exception:
                pass
            # link
            try:
                link = scope.get_by_role("link", name=re.compile(re.escape(t), re.I))
                if link.count() > 0:
                    link.first.click(timeout=timeout_ms, no_wait_after=timeout_ms is not None)
                    return
            except Exception:
                pass

        if not ignore_missing:
            raise RuntimeError(f"Could not find clickable element for any of: {texts}")

    def _wait_for_settle(self, page: Page, *, timeout_ms: int = 10_000) -> None:
        """
        Avoid `networkidle` — many modern sites keep background requests running forever.
        """
        try:
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        except Exception:
            pass
        page.wait_for_timeout(500)
        # Consent banners are often injected after initial load; try to clear them quickly.
        self._dismiss_cookie_banner(page, timeout_ms=3_000)

    def _looks_like_post_login_loading(self, page: Page) -> bool:
        """
        Detect the portal's post-login OIDC callback loading view (seen as:
        "Loading... Please wait while we gather your data.").

        On slower machines this can last long enough that our extraction starts before the authenticated
        UI/navigation is available.
        """
        try:
            # Distinctive callback "loading card" (present in your debug HTML).
            if page.locator('[data-cy="loading-card"]').count() > 0:
                return True
        except Exception:
            pass

        try:
            if page.get_by_text("Please wait while we gather your data.", exact=False).count() > 0:
                return True
        except Exception:
            pass

        try:
            # Component tag present in HTML snapshots.
            if page.locator("app-callback").count() > 0:
                return True
        except Exception:
            pass

        return False

    def _wait_for_post_login_ready(self, page: Page, *, debug_dir: str, timeout_ms: int = 90_000) -> None:
        """
        If the portal is currently showing the post-login callback loading view, wait for it to disappear.
        """
        if not self._looks_like_post_login_loading(page):
            return

        logger.info("Portal is finalizing the login session (callback loading). Waiting up to %.1fs...", timeout_ms / 1000)
        deadline = time.time() + (timeout_ms / 1000)
        while time.time() < deadline:
            if not self._looks_like_post_login_loading(page):
                return

            # Consent banners can still pop in and block; keep them cleared.
            self._dismiss_cookie_banner(page, timeout_ms=3_000)
            page.wait_for_timeout(500)

        self._save_debug(page, debug_dir=debug_dir, name_prefix="post_login_loading_timeout")
        raise TimeoutError("Portal post-login loading did not finish in time (still showing callback spinner).")

    def _wait_for_body_text_contains(self, page: Page, needle: str, *, timeout_ms: int) -> bool:
        """
        Browser-side polling for a substring in `document.body.innerText`.
        Returns True if found within timeout, otherwise False.
        """
        try:
            page.wait_for_function(
                "(needle) => (document.body && (document.body.innerText || '')).includes(needle)",
                arg=needle,
                timeout=timeout_ms,
            )
            return True
        except Exception:
            return False

    def _dismiss_cookie_banner(self, page: Page, *, timeout_ms: int = 20_000) -> None:
        """
        Best-effort cookie banner dismissal (doesn't fail if not present).

        The portal uses a Transcend consent manager that may be injected late and/or inside an iframe,
        and sometimes isn't exposed via accessibility roles. We therefore search all frames and
        click by visible text.
        """
        # First, try to hide the Transcend host (works even if consent is rendered in a CLOSED shadow root).
        try:
            page.evaluate(
                """
                () => {
                  const host = document.getElementById('transcend-consent-manager');
                  if (!host) return false;
                  host.style.setProperty('display', 'none', 'important');
                  host.style.setProperty('pointer-events', 'none', 'important');
                  return true;
                }
                """
            )
        except Exception:
            pass

        # Poll briefly; the consent UI is often injected after DOMContentLoaded.
        attempts = max(1, int(timeout_ms / 250))
        for _ in range(attempts):
            try:
                frames = page.frames
            except Exception:
                frames = []

            for fr in frames:
                try:
                    # If the banner isn't present, don't spam clicks.
                    banner_present = fr.get_by_text("This site uses cookies", exact=False)
                    if banner_present.count() == 0:
                        continue

                    # Consent banner buttons: "Accept all" / "Reject all"
                    accept_btn = fr.locator('button:has-text("Accept all")')
                    if accept_btn.count() > 0:
                        accept_btn.first.click(timeout=2_000, force=True)
                        page.wait_for_timeout(300)
                        return

                    # Text fallback (sometimes the element isn't a <button>)
                    accept_all = fr.get_by_text("Accept all", exact=False)
                    if accept_all.count() > 0:
                        accept_all.first.click(timeout=2_000, force=True)
                        page.wait_for_timeout(300)
                        return

                    # Fallback: other common consent button phrasings
                    for txt in ("Accept", "I agree", "Agree", "Got it", "OK"):
                        cand = fr.get_by_text(txt, exact=False)
                        if cand.count() > 0:
                            cand.first.click(timeout=2_000, force=True)
                            page.wait_for_timeout(300)
                            return
                except Exception:
                    continue

            page.wait_for_timeout(250)

        # Final fallback: attempt to remove the host entirely (only affects consent UI).
        try:
            page.evaluate(
                """
                () => {
                  const host = document.getElementById('transcend-consent-manager');
                  if (!host) return;
                  host.remove();
                }
                """
            )
        except Exception:
            pass

    def _dismiss_blocking_overlay(self, page: Page) -> bool:
        """
        Best-effort dismissal of a modal/dialog overlaying the page whose backdrop intercepts clicks.

        The failure class (not one specific banner): a servicer pops an announcement/alert overlay
        and its backdrop swallows the "Log In" click, so the login form is never reached
        (LoginFormNotFoundError). EdFinancial began doing this ~July 2026 with Bootstrap modals
        (`.modal.fade.show`), but the studentaid.gov FSA/USWDS design system also ships `.usa-modal`
        and generic `role="dialog"` overlays. This is framework-agnostic on purpose: it matches by
        structure/ARIA, not by text, so new banners on any servicer are handled without code changes.
        Cookie/disclaimer handlers don't touch these. Returns True if a visible overlay was cleared.
        """
        cleared = False
        try:
            cleared = bool(
                page.evaluate(
                    """
                    () => {
                      const isVisible = el => el && (el.offsetParent !== null || getComputedStyle(el).display !== 'none');
                      // Match modal overlays by structure/ARIA across frameworks (Bootstrap, USWDS, generic).
                      const overlays = Array.from(document.querySelectorAll(
                        '.modal.show, .usa-modal, [role="dialog"][aria-modal="true"], [aria-modal="true"]'
                      )).filter(isVisible);
                      if (!overlays.length) return false;
                      const closeSel = [
                        '[data-bs-dismiss="modal"]', '[data-dismiss="modal"]', '[data-close-modal]',
                        '.btn-close', '.usa-modal__close', '.close', '[aria-label="Close" i]'
                      ].join(', ');
                      for (const o of overlays) {
                        const close = o.querySelector(closeSel);
                        if (close) { try { close.click(); } catch (_) {} }
                        // Force it out of the way in case the click didn't take or there's no close control.
                        o.classList.remove('show', 'is-visible');
                        o.style.setProperty('display', 'none', 'important');
                      }
                      // Remove backdrops and restore scroll/lock state the frameworks add to <body>.
                      document.querySelectorAll('.modal-backdrop, .usa-modal-overlay').forEach(b => b.remove());
                      document.body.classList.remove('modal-open', 'usa-js-modal--active');
                      document.body.style.removeProperty('overflow');
                      document.body.style.removeProperty('padding-right');
                      return true;
                    }
                    """
                )
            )
        except Exception:
            cleared = False

        # Belt: some custom modals only close via their own keydown handler. Cheap and harmless here.
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

        return cleared

    def _looks_like_mfa(self, page: Page) -> bool:
        # Heuristic: presence of a numeric code input and Email option.
        code_inputs = page.locator(self.selectors.mfa_code_input)
        if code_inputs.count() > 0:
            return True
        # Text hints
        for hint in ("verification code", "one-time", "MFA", "security code"):
            if page.get_by_text(hint, exact=False).count() > 0:
                return True
        return False

    def _type_into(self, page: Page, selector: str, value: str, *, timeout_ms: int = 8000) -> None:
        """Click + type one keystroke at a time (keystroke-masked fields need real key events)."""
        loc = page.locator(selector).first
        loc.wait_for(state="visible", timeout=timeout_ms)
        try:
            loc.click()
        except Exception:
            pass
        try:
            loc.fill("")
        except Exception:
            pass
        try:
            loc.press_sequentially(value, delay=70)
        except Exception:
            loc.type(value, delay=70)
        try:
            loc.blur()
        except Exception:
            pass

    @staticmethod
    def _parse_dob(value: str) -> tuple:
        """Parse a DOB string into (MM, DD, YYYY). Accepts MM/DD/YYYY, MM-DD-YYYY, YYYY-MM-DD."""
        groups = [g for g in re.split(r"[^0-9]+", (value or "").strip()) if g]
        if len(groups) != 3:
            return ("", "", "")
        a, b, c = groups
        if len(a) == 4:
            year, month, day = a, b, c
        else:
            month, day, year = a, b, c
        if len(year) == 2:
            year = ("19" if int(year) > 30 else "20") + year
        return (month.zfill(2), day.zfill(2), year.zfill(4))

    def _maybe_complete_device_verification(self, page: Page, *, debug_dir: str, manual_mfa: bool = False) -> None:
        """
        Handle EdFinancial's "we don't recognize this device" identity challenge.

        Only runs for the edfinancial provider. On an unrecognized device the portal asks for
        SSN (or Account Number) AND Date of Birth instead of emailing a code. If account_number/ssn
        + date_of_birth are configured, fill and submit so the run can proceed unattended.

        Fallback: when an account number is configured we try it first; if that does not clear the
        challenge and an SSN is configured, we automatically retry with the SSN. If nothing clears it
        (or the required values are missing) we fail fast with an actionable error.
        """
        if self.provider != "edfinancial":
            return
        sel = self.selectors
        try:
            page.locator(sel.device_verify_detect).first.wait_for(state="visible", timeout=8000)
        except Exception:
            return
        self._step(page, debug_dir=debug_dir, name="device_verify_detected")
        logger.info("Detected new-device identity challenge (account number/SSN + DOB).")
        acct = (self.creds.account_number or "").strip()
        ssn = re.sub(r"\D", "", self.creds.ssn or "")
        dob = (self.creds.date_of_birth or "").strip()
        if not dob or not (acct or ssn):
            if manual_mfa:
                logger.info("Manual mode: complete device verification (account number/SSN + DOB) in the browser.")
                deadline = time.time() + 180
                while time.time() < deadline:
                    try:
                        if not page.locator(sel.device_verify_detect).first.is_visible():
                            return
                    except Exception:
                        return
                    page.wait_for_timeout(500)
                self._save_debug(page, debug_dir=debug_dir, name_prefix="device_verify_manual_timeout")
                raise TimeoutError("Timed out waiting for manual device verification.")
            self._save_debug(page, debug_dir=debug_dir, name_prefix="device_verify_unconfigured")
            raise RuntimeError(
                "Portal requires new-device verification (account number/SSN + date of birth), but none are "
                "configured. Set SERVICER_ACCOUNT_NUMBER (or SERVICER_SSN) and SERVICER_DOB, or re-run with "
                "--headful --manual-mfa to complete it by hand."
            )
        month, day, year = self._parse_dob(dob)
        if not (month and day and year):
            raise RuntimeError(f"Could not parse SERVICER_DOB={dob!r}; expected MM/DD/YYYY.")
        self._complete_device_challenge_with_fallback(
            page, acct=acct, ssn=ssn, month=month, day=day, year=year, debug_dir=debug_dir
        )

    def _complete_device_challenge_with_fallback(
        self, page: Page, *, acct: str, ssn: str, month: str, day: str, year: str, debug_dir: str
    ) -> None:
        """
        Try account number + DOB first (if configured), then fall back to SSN + DOB if the challenge
        remains. Raise an actionable error if neither path clears it.
        """
        tried_account = False
        tried_ssn = False
        if acct:
            tried_account = True
            if self._edf_submit_device_challenge(
                page, mode="account", acct=acct, ssn=ssn, month=month, day=day, year=year, debug_dir=debug_dir
            ):
                logger.info("New-device identity challenge cleared using account number.")
                return
            logger.info("Account-number device verification did not clear the challenge; trying SSN if configured.")
        if ssn:
            tried_ssn = True
            if self._edf_submit_device_challenge(
                page, mode="ssn", acct=acct, ssn=ssn, month=month, day=day, year=year, debug_dir=debug_dir
            ):
                logger.info("New-device identity challenge cleared using SSN.")
                return
            logger.info("SSN device verification did not clear the challenge.")
        self._save_debug(page, debug_dir=debug_dir, name_prefix="device_verify_failure")
        if tried_account and tried_ssn:
            raise RuntimeError(
                "New-device verification failed with both account number and SSN. Verify SERVICER_ACCOUNT_NUMBER, "
                "SERVICER_SSN, and SERVICER_DOB are correct, or re-run with --headful --manual-mfa."
            )
        if tried_account:
            raise RuntimeError(
                "New-device verification with the account number failed and no SERVICER_SSN is configured to fall "
                "back to. Set SERVICER_SSN (and verify SERVICER_DOB), or re-run with --headful --manual-mfa."
            )
        raise RuntimeError(
            "New-device verification with SSN failed. Verify SERVICER_SSN and SERVICER_DOB are correct, or re-run "
            "with --headful --manual-mfa."
        )

    def _edf_submit_device_challenge(
        self, page: Page, *, mode: str, acct: str, ssn: str, month: str, day: str, year: str, debug_dir: str
    ) -> bool:
        """
        Fill and submit the device-verification form using ``mode`` ("account" or "ssn"), then report
        whether the challenge cleared (i.e. the detection form is no longer visible). An exception while
        filling/submitting is treated as "not cleared" so the caller can fall back to the other credential.
        """
        sel = self.selectors
        try:
            if mode == "account":
                self._type_into(page, sel.device_verify_account_input, acct)
            else:
                for selector, part in zip(sel.device_verify_ssn_inputs, (ssn[0:3], ssn[3:5], ssn[5:9])):
                    self._type_into(page, selector, part)
            self._type_into(page, sel.device_verify_dob_month, month)
            self._type_into(page, sel.device_verify_dob_day, day)
            self._type_into(page, sel.device_verify_dob_year, year)
            self._step(page, debug_dir=debug_dir, name=f"device_verify_filled_{mode}")
            page.locator(sel.device_verify_submit).first.click()
            self._wait_for_settle(page, timeout_ms=30_000)
            self._step(page, debug_dir=debug_dir, name=f"device_verify_submitted_{mode}")
            logger.info("Submitted new-device identity challenge via %s.", mode)
        except Exception:
            logger.warning("Device verification attempt via %s raised; treating as not cleared.", mode, exc_info=True)
            self._save_debug(page, debug_dir=debug_dir, name_prefix=f"device_verify_{mode}_error")
            return False
        # The challenge cleared if its detection form is no longer visible.
        try:
            page.locator(sel.device_verify_detect).first.wait_for(state="hidden", timeout=8000)
            return True
        except Exception:
            try:
                return not page.locator(sel.device_verify_detect).first.is_visible()
            except Exception:
                return True
    # ------------------------------------------------------------------
    # EdFinancial-specific parsing (server-rendered myaccount.* app)
    # ------------------------------------------------------------------

    def _edf_app_url(self, path: str) -> str:
        host = self._canonical_host or "edfinancial.studentaid.gov"
        return f"https://myaccount.{host}{path}"

    def _edf_goto(self, page: Page, path: str, *, wait_text=None, timeout_ms: int = 45000) -> None:
        page.goto(self._edf_app_url(path), wait_until="domcontentloaded", timeout=timeout_ms)
        self._wait_for_settle(page, timeout_ms=timeout_ms)
        if wait_text:
            self._wait_for_body_text_contains(page, wait_text, timeout_ms=timeout_ms)
        else:
            page.wait_for_timeout(1500)

    def _edf_read_only_table(self, page: Page) -> list:
        js = (
            "() => { const t = document.querySelector('table'); if (!t) return []; "
            "return Array.from(t.querySelectorAll('tr')).map(r => "
            "Array.from(r.querySelectorAll('th,td')).map(c => (c.innerText||'').trim())); }"
        )
        try:
            return page.evaluate(js) or []
        except Exception:
            return []

    @staticmethod
    def _edf_money_to_cents(s: str) -> int:
        s = s or ""
        neg = ("-" in s) or ("(" in s)
        digits = re.sub(r"[^0-9.]", "", s)
        if not digits:
            return 0
        val = int(round(float(digits) * 100))
        return -val if neg else val

    @staticmethod
    def _edf_group_token(loan_name: str) -> str:
        m = re.match(r"\s*(\d+-\d+)", loan_name or "")
        return m.group(1) if m else ""

    @staticmethod
    def _edf_parse_mdy(s: str):
        m = re.match(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})", s or "")
        if not m:
            return None
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))

    @staticmethod
    def _edf_header_index(header: list, needle: str) -> int:
        for i, h in enumerate(header):
            if needle in (h or "").lower():
                return i
        return -1

    def _edf_load_loan_rows(self, page: Page, *, debug_dir: str) -> list:
        self._edf_goto(page, "/Loans/AllLoanDetails", wait_text="Current Balance")
        self._step(page, debug_dir=debug_dir, name="edf_all_loan_details")
        matrix = self._edf_read_only_table(page)
        rows = []
        if not matrix:
            return rows
        header = matrix[0]
        ci_loan = self._edf_header_index(header, "loan")
        ci_bal = self._edf_header_index(header, "current balance")
        ci_rate = self._edf_header_index(header, "interest rate")
        ci_due = self._edf_header_index(header, "due")
        for r in matrix[1:]:
            if not r or all(not c for c in r):
                continue
            name = r[ci_loan] if 0 <= ci_loan < len(r) else (r[0] if r else "")
            token = self._edf_group_token(name)
            if not token:
                continue
            rows.append({
                "token": token,
                "label": (name or "").strip(),
                "balance_cents": self._edf_money_to_cents(r[ci_bal]) if 0 <= ci_bal < len(r) else 0,
                "rate": (r[ci_rate].strip() if 0 <= ci_rate < len(r) else None),
                "due": (r[ci_due].strip() if 0 <= ci_due < len(r) else ""),
            })
        return rows

    def _edf_discover_loan_groups(self, page: Page, *, debug_dir: str) -> list:
        rows = self._edf_load_loan_rows(page, debug_dir=debug_dir)
        out = []
        seen = set()
        for r in rows:
            if r["token"] in seen:
                continue
            out.append((r["token"], r["label"]))
            seen.add(r["token"])
        if not out:
            self._save_debug(page, debug_dir=debug_dir, name_prefix="edf_no_loans_found")
        return out

    def _edf_extract_loans(self, page: Page, *, groups: list, debug_dir: str, allow_empty_loans: bool = False) -> list:
        rows = self._edf_load_loan_rows(page, debug_dir=debug_dir)
        by_token = {r["token"]: r for r in rows}
        want = [g.strip() for g in (groups or []) if (g or "").strip()] or [r["token"] for r in rows]
        out = []
        for g in want:
            r = by_token.get(g)
            if not r:
                if allow_empty_loans:
                    continue
                raise RuntimeError(f"EdFinancial: loan group {g!r} not found on All Loan Details page.")
            bal = r["balance_cents"]
            out.append(LoanSnapshot(
                group=g,
                principal_balance_cents=bal,
                accrued_interest_cents=0,
                outstanding_balance_cents=bal,
                due_date=self._edf_parse_mdy(r["due"]),
                raw_effective_interest_rate=r["rate"],
            ))
        return out

    def _edf_select(self, page: Page, name: str, value: str) -> bool:
        try:
            page.select_option(f"select#{name}, select[name='{name}']", value, timeout=6000)
            self._wait_for_settle(page, timeout_ms=20000)
            page.wait_for_timeout(1000)
            return True
        except Exception as e:
            logger.warning("EdFinancial: could not select %s=%s (%s)", name, value, e)
            return False

    def _edf_ddl_value_for_group(self, page: Page, group: str):
        js = (
            "() => { const s=document.querySelector('select#ddl_Loan, select[name=ddl_Loan]'); "
            "if(!s) return []; return Array.from(s.options).map(o=>({v:o.value,t:(o.textContent||'').trim()})); }"
        )
        try:
            opts = page.evaluate(js) or []
        except Exception:
            opts = []
        for o in opts:
            if self._edf_group_token(o.get("t", "")) == group:
                return o.get("v")
        return None

    def _edf_parse_history_rows(self, matrix: list) -> list:
        if not matrix:
            return []
        header = matrix[0]
        h_date = self._edf_header_index(header, "date")
        h_desc = self._edf_header_index(header, "description")
        h_pr = self._edf_header_index(header, "principal")
        h_int = self._edf_header_index(header, "interest")
        h_tot = self._edf_header_index(header, "total")
        if h_date < 0:
            h_date = 0
        rows = []
        for r in matrix[1:]:
            if not r:
                continue
            # In the "By Loan" view each row carries a leading expand/disclosure cell, which
            # shifts every column right by a fixed offset versus the header. Locate the real
            # (standalone) date cell and map all columns relative to it. Detail/expansion rows
            # without a standalone date cell are naturally skipped (prevents double-counting).
            di = -1
            for i, cell in enumerate(r):
                if self._edf_parse_mdy(cell) is not None:
                    di = i
                    break
            if di < 0:
                continue
            offset = di - h_date

            def at(hi: int, _r=r, _off=offset) -> str:
                if hi < 0:
                    return ""
                j = hi + _off
                return _r[j] if 0 <= j < len(_r) else ""

            d = self._edf_parse_mdy(at(h_date))
            if not d:
                continue
            desc = at(h_desc).strip().lower()
            typ = "payment" if "payment" in desc else ("disbursement" if "disburse" in desc else "other")
            rows.append({
                "date": d,
                "type": typ,
                "principal_cents": self._edf_money_to_cents(at(h_pr)),
                "interest_cents": self._edf_money_to_cents(at(h_int)),
                "total_cents": self._edf_money_to_cents(at(h_tot)),
            })
        return rows

    def _edf_extract_payment_allocations(self, page: Page, *, groups: list, debug_dir: str, payments_since=None) -> list:
        want = [g.strip() for g in (groups or []) if (g or "").strip()]
        self._edf_goto(page, "/AccountHistory/ViewHistory", wait_text="History")
        self._step(page, debug_dir=debug_dir, name="edf_history_loaded")
        per_loan = {}
        date_totals = {}
        for g in want:
            # Per-loan, life-of-loan view. Re-assert each iteration in case a postback resets selects.
            self._edf_select(page, "SelctedHistType", "2")
            self._edf_select(page, "SelectedDateRange", "5")
            val = self._edf_ddl_value_for_group(page, g)
            if val is None:
                logger.warning("EdFinancial: no loan-history option for group %s; skipping.", g)
                continue
            self._edf_select(page, "ddl_Loan", val)
            rows = self._edf_parse_history_rows(self._edf_read_only_table(page))
            self._step(page, debug_dir=debug_dir, name=f"edf_history_{g}")
            per_loan[g] = rows
            for row in rows:
                if row["type"] == "payment":
                    date_totals[row["date"]] = date_totals.get(row["date"], 0) + abs(row["total_cents"])
        out = []
        for g, rows in per_loan.items():
            for row in rows:
                if row["type"] != "payment":
                    continue
                if payments_since and row["date"] < payments_since:
                    continue
                out.append(PaymentAllocation(
                    payment_date=row["date"],
                    group=g,
                    total_applied_cents=abs(row["total_cents"]),
                    principal_applied_cents=abs(row["principal_cents"]),
                    interest_applied_cents=abs(row["interest_cents"]),
                    payment_total_cents=date_totals.get(row["date"], abs(row["total_cents"])),
                ))
        return out

    def _complete_email_mfa(self, page: Page, mfa_code_provider: Callable[[], str], *, debug_dir: str) -> None:
        # Best-effort click Email option if present.
        try:
            email_choice = page.get_by_text(self.selectors.mfa_email_option_text, exact=False)
            if email_choice.count() > 0:
                email_choice.first.click()
        except Exception:
            logger.debug("Could not click Email MFA option (continuing).", exc_info=True)

        # Best-effort click Send/Continue.
        for t in (self.selectors.mfa_send_code_text, "Continue", "Next"):
            try:
                btn = page.get_by_role("button", name=t)
                if btn.count() > 0:
                    btn.first.click()
                    break
            except Exception:
                continue

        # Give the portal a moment to settle after clicking Send, then check if it has
        # already advanced past MFA without delivering an email
        # (EdFinancial sometimes skips email delivery when it recognises the device/credentials).
        page.wait_for_timeout(3000)
        if self._looks_logged_in(page) or not self._looks_like_mfa(page):
            logger.info("Portal advanced past MFA without an email code; skipping IMAP poll.")
            return
        # Still on MFA page — wait for code input, then poll IMAP.
        page.wait_for_timeout(1000)
        self._step(page, debug_dir=debug_dir, name="mfa_code_input_visible")

        # Best-effort: check "remember this device/client" so the portal may skip MFA for ~90 days.
        # If the portal sets a trust cookie, our storage_state persistence will carry it between runs.
        for pat in (r"remember.*90", r"remember", r"90\s*days"):
            try:
                cb = page.get_by_role("checkbox", name=re.compile(pat, re.I))
                if cb.count() > 0:
                    cb.first.check()
                    logger.info("Checked 'remember device' option during MFA.")
                    break
            except Exception:
                continue

        code = mfa_code_provider()

        # Capture before typing the code (avoid saving the actual code in screenshots).
        self._step(page, debug_dir=debug_dir, name="mfa_before_code_entry")
        code_input = page.locator(self.selectors.mfa_code_input).first
        code_input.fill(code)

        # Verify
        try:
            page.get_by_role("button", name=self.selectors.mfa_verify_text).click()
        except Exception:
            # Some flows use "Submit"
            page.get_by_role("button", name=re.compile(r"verify|submit|continue", re.I)).click()

        self._wait_for_settle(page)
        self._step(page, debug_dir=debug_dir, name="mfa_after_submit")
        page.wait_for_timeout(750)

        # If the code was rejected, stop immediately (otherwise later steps fail confusingly).
        if page.get_by_text("Invalid code entered", exact=False).count() > 0:
            raise RuntimeError("Portal rejected the MFA code as invalid (likely stale/incorrect email parsed).")

        # If we're still on an MFA-looking page, also stop.
        if self._looks_like_mfa(page):
            raise RuntimeError("Portal MFA did not complete (still showing MFA prompt after submitting code).")

    def _looks_like_browser_error(self, page: Page) -> bool:
        """
        Detect Chrome/Chromium "This site can't be reached" style error pages.
        These often surface as `chrome-error://...` and can happen if the portal redirects to
        `dark.<servicer>.studentaid.gov` which may not resolve for some users.
        """
        try:
            url = page.url or ""
            if url.startswith("chrome-error://"):
                return True
        except Exception:
            pass

        try:
            title = page.title() or ""
            if self._dark_host and self._dark_host in title.lower():
                return True
        except Exception:
            pass

        try:
            body = page.inner_text("body")
            if "DNS_PROBE_FINISHED_NXDOMAIN" in body:
                return True
            if "This site can’t be reached" in body or "This site can't be reached" in body:
                return True
        except Exception:
            pass

        return False

    def _looks_like_access_denied(self, page: Page) -> bool:
        """
        Detect HTTP 403 / Access Denied responses that some servicer portals return
        when anti-automation detection fires (especially in headless mode).
        """
        try:
            body = (page.inner_text("body") or "").strip()
            if not body or len(body) > 500:
                return False
            low = body.lower()
            if "403" in low and "access denied" in low:
                return True
            if "access denied" in low and len(body) < 100:
                return True
        except Exception:
            pass
        return False

    def _raise_if_access_denied(self, page: Page, *, debug_dir: str) -> None:
        if self._looks_like_access_denied(page):
            self._save_debug(page, debug_dir=debug_dir, name_prefix="access_denied_403")
            raise PortalAccessDeniedError(
                "The servicer portal returned HTTP 403 (Access Denied). This is typically caused by "
                "anti-automation detection in headless mode. Remediation steps:\n"
                "  1. Try running with --headful --manual-mfa to establish a trusted session first.\n"
                "  2. If the issue persists, try --fresh-session to clear stale cookies.\n"
                "  3. Ensure you are not running from a datacenter IP with poor reputation.\n"
                "See https://github.com/mattebad/monarch-studentaid-sync/issues/9 for discussion."
            )

    def _extract_loans(
        self,
        page: Page,
        *,
        groups: list[str],
        debug_dir: str,
        allow_empty_loans: bool = False,
    ) -> list[LoanSnapshot]:
        self._step(page, debug_dir=debug_dir, name="loans_before_nav_my_loans")
        # Race-condition guard: on slower machines the app may still be on the post-login callback screen.
        self._wait_for_post_login_ready(page, debug_dir=debug_dir, timeout_ms=90_000)

        if self.provider == "edfinancial":
            return self._edf_extract_loans(
                page, groups=groups, debug_dir=debug_dir, allow_empty_loans=allow_empty_loans
            )

        # Try nav first (best-effort), but fall back to direct navigation if nav isn't ready/available.
        self._goto_section(page, self.selectors.nav_my_loans_text, debug_dir=debug_dir)

        # Wait for the loan details content to actually render before parsing.
        if not self._wait_for_body_text_contains(page, "Group:", timeout_ms=15_000):
            try:
                page.goto(f"{self.base_url}/loan-details", wait_until="domcontentloaded")
                self._wait_for_settle(page, timeout_ms=30_000)
            except Exception:
                # We'll validate below; if still not loaded, we'll raise with debug artifacts.
                pass

        if not self._wait_for_body_text_contains(page, "Group:", timeout_ms=30_000):
            self._save_debug(page, debug_dir=debug_dir, name_prefix="loan_details_not_loaded")
            body_text = page.inner_text("body")
            if allow_empty_loans and self._looks_like_empty_loans_summary(body_text):
                logger.warning(
                    "Loan details page shows no active loans (zero balance); skipping loan snapshot extraction."
                )
                return []
            raise RuntimeError("Loan details page did not load (missing 'Group:' sections).")

        self._step(page, debug_dir=debug_dir, name="loans_after_nav_my_loans")

        # The "My Loans" page lists all groups on a single page. Our earlier approach of
        # parsing the entire page for each group caused every group to pick the *first* match.
        # Instead, slice the page text per-group and parse within that slice.
        full_text = page.inner_text("body")

        sections = self._extract_all_group_sections(full_text)
        if not sections:
            self._save_debug(page, debug_dir=debug_dir, name_prefix="loan_details_no_groups_found")
            raise RuntimeError("Could not find any 'Group:' sections on the loan details page.")

        out: list[LoanSnapshot] = []
        for group in groups:
            try:
                self._step(page, debug_dir=debug_dir, name=f"loans_before_parse_group_{group}")
                group_text = self._match_group_section_text(sections, group=group)
                out.append(self._parse_loan_snapshot(group=group, body_text=group_text))
            except Exception:
                self._save_debug(page, debug_dir=debug_dir, name_prefix=f"loan_{group}_error")
                raise
        return out

    def _extract_all_group_sections(self, full_text: str) -> list[tuple[str, str, str]]:
        """
        Return a list of discovered group sections from the loan-details page.

        Each item is a tuple: (group_token, group_label, section_text)
        - group_label: the raw text after "Group:" on the header line
        - group_token: a short ID parsed from the start of group_label (e.g. "AA", "1-01") when possible

        Notes:
        - Servicers are not consistent about group label formats. We avoid hardcoding AA/AB assumptions.
        - group_token is best-effort and may be empty if we can't parse a token.
        """
        # Find every "Group:" header and slice to the next header (or end of text).
        matches = list(re.finditer(r"Group:\s*([^\n\r]+)", full_text, flags=re.I))
        if not matches:
            return []

        out: list[tuple[str, str, str]] = []
        for i, m in enumerate(matches):
            start = m.start()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
            section_text = full_text[start:end]

            label = (m.group(1) or "").strip()
            tok_m = re.match(r"([A-Z0-9][A-Z0-9-]{1,31})", label, flags=re.I)
            token = tok_m.group(1).upper() if tok_m else ""

            out.append((token, label, section_text))
        return out

    def _looks_like_empty_loans_summary(self, body_text: str) -> bool:
        """
        Detect a "no active loans" summary page (no Group sections, zero balance).
        """
        t = (body_text or "").casefold()
        if "group and loan summary" not in t:
            return False
        if not re.search(r"current balance\s*:\s*\$?\s*0\.00", t):
            return False
        if not re.search(r"current amount due\s*:\s*\$?\s*0\.00", t):
            return False
        return True

    def _looks_like_no_recent_payments(self, body_text: str) -> bool:
        t = (body_text or "").casefold()
        return "no payments have been made in the last 12 months" in t

    def _looks_like_no_payment_history(self, body_text: str) -> bool:
        t = (body_text or "").casefold()
        if "no payments have been made" in t:
            return True
        if "no payment history" in t or "no payments found" in t:
            return True
        return False

    def _looks_like_payment_history_list(self, body_text: str) -> bool:
        """
        Detect the Payment Activity list/table view (not a payment detail breakdown).
        """
        t = (body_text or "").casefold()
        if "payment history" not in t:
            return False
        if "payment date" in t and "payment amount" in t and "applied to principal" in t:
            return True
        return False

    def _looks_like_payment_detail_context(
        self, body_text: str, *, expected_groups: Optional[set[str]] = None
    ) -> bool:
        """
        Detect whether page text appears to be a payment detail context with group-level allocations.

        We intentionally avoid relying on generic labels like "Applied to Principal" because
        those also appear in informational side panels on the list page.
        """
        text = body_text or ""
        if not text.strip():
            return False

        # Strong signal: expected group token appears in detail text.
        expected = {g.strip().upper() for g in (expected_groups or set()) if (g or "").strip()}
        if expected:
            token_re = re.compile(r"\b(" + "|".join(map(re.escape, sorted(expected, key=len, reverse=True))) + r")\b")
            if token_re.search(text):
                return True

        # Generic fallback when expected groups are unavailable.
        if re.search(r"\b(?:Loan\s+Group|Group)\b", text, re.I):
            if re.search(r"\$\s*[\d,]+\.\d{2}", text):
                return True
        return False

    def _click_payment_history_all(self, page: Page) -> bool:
        try:
            selects = page.locator("select")
            n = min(int(selects.count()), 10)
            for i in range(n):
                sel = selects.nth(i)
                try:
                    options = [o.strip() for o in sel.locator("option").all_inner_texts()]
                except Exception:
                    options = []
                if any(o.casefold() == "all" for o in options):
                    sel.select_option(label="All")
                    self._wait_for_settle(page)
                    return True
        except Exception:
            pass

        for loc in (
            page.get_by_role("button", name=re.compile(r"Last\s+12\s+Months", re.I)),
            page.get_by_text("Last 12 Months", exact=True),
        ):
            try:
                n = min(int(loc.count()), 10)
            except Exception:
                n = 0
            for i in range(n):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    el.scroll_into_view_if_needed(timeout=2_000)
                    el.click(timeout=5_000)
                    self._wait_for_settle(page)
                    break
                except Exception:
                    continue

        targets = (
            page.get_by_role("button", name=re.compile(r"^All$", re.I)),
            page.get_by_role("link", name=re.compile(r"^All$", re.I)),
            page.get_by_text("All", exact=True),
        )
        for loc in targets:
            try:
                n = min(int(loc.count()), 10)
            except Exception:
                n = 0
            for i in range(n):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    el.scroll_into_view_if_needed(timeout=2_000)
                    el.click(timeout=5_000)
                    self._wait_for_settle(page)
                    return True
                except Exception:
                    continue
        return False

    def _click_payment_date_entry(self, page: Page, dt_str: str, *, details_link_first: bool = False) -> None:
        """
        Click a Payment History date entry using multiple strategies.

        `details_link_first=True` prioritizes the known CRI table anchor selector.
        """
        esc_dt = re.escape(dt_str)
        details_link = page.locator("a.detailsLink").filter(has_text=re.compile(rf"^\s*{esc_dt}\s*$"))
        role_link = page.get_by_role("link", name=re.compile(rf"^\s*{esc_dt}\s*$"))
        role_button = page.get_by_role("button", name=re.compile(rf"^\s*{esc_dt}\s*$"))
        exact_text = page.get_by_text(dt_str, exact=True)

        candidates = (
            (details_link, role_link, role_button, exact_text)
            if details_link_first
            else (role_link, role_button, details_link, exact_text)
        )

        for loc in candidates:
            try:
                if loc.count() == 0:
                    continue
                el = loc.first
                try:
                    el.scroll_into_view_if_needed(timeout=2_000)
                except Exception:
                    pass
                el.click(timeout=5_000)
                return
            except Exception:
                continue

        raise RuntimeError(f"Could not click payment date entry: {dt_str}")

    def _wait_for_payment_detail_context(
        self,
        page: Page,
        *,
        expected_groups: Optional[set[str]] = None,
        timeout_ms: int = 6_000,
    ) -> str:
        """
        Poll briefly for payment detail content to appear after clicking a payment date.
        Returns the latest body text (detail or list).
        """
        deadline = time.time() + (timeout_ms / 1000.0)
        latest = ""
        while time.time() < deadline:
            try:
                latest = page.inner_text("body")
            except Exception:
                latest = ""

            if self._looks_like_payment_detail_context(latest, expected_groups=expected_groups):
                return latest

            page.wait_for_timeout(250)
        return latest

    def _match_group_section_text(self, sections: list[tuple[str, str, str]], *, group: str) -> str:
        """
        Resolve a configured group ID to a discovered section_text.

        Matching strategy:
        1) token match (configured group == parsed token)
        2) prefix match (group_label startswith configured group)
        3) raw label match (configured group == group_label)
        """
        g = (group or "").strip()
        if not g:
            raise RuntimeError("Empty loan group provided.")

        g_up = g.upper()

        # 1) exact token match
        for token, label, section_text in sections:
            if token and token.upper() == g_up:
                return section_text

        # 2) label prefix match (covers cases like "Group: 1-01 Direct Loan - Subsidized" with group="1-01")
        for token, label, section_text in sections:
            if (label or "").strip().upper().startswith(g_up):
                return section_text

        # 3) raw label match (fallback)
        for token, label, section_text in sections:
            if (label or "").strip().upper() == g_up:
                return section_text

        # Not found: build a helpful error with discovered groups.
        discovered_tokens = [t for (t, _, _) in sections if t]
        # De-dupe but preserve order
        seen: set[str] = set()
        tokens = []
        for t in discovered_tokens:
            if t in seen:
                continue
            tokens.append(t)
            seen.add(t)

        labels = [lbl for (_, lbl, _) in sections if (lbl or "").strip()]
        labels = labels[:12]  # keep error readable

        hint = ""
        if tokens:
            hint = f" Discovered group IDs: {', '.join(tokens)}."
        elif labels:
            hint = f" Discovered group labels: {', '.join(labels)}."

        raise RuntimeError(
            f"Could not locate a loan group section for group={group!r}.{hint} "
            "Tip: run `studentaid_monarch_sync list-loan-groups` to print a copy/paste LOAN_GROUPS value."
        )

    def _extract_group_section_text(self, full_text: str, *, group: str) -> str:
        """
        Extract the text for a single loan group from the "My Loans" page.

        The UI renders each group section with a header like "Group: AA" (some servicers
        include longer identifiers, e.g. "Group: 1-01 Direct Loan - Subsidized").
        We slice from that header to the next "Group:" header (or end of text).
        """
        # Case-insensitive: some portals may render labels with mixed case, while config/env
        # normalization may uppercase tokens.
        start_match = re.search(rf"Group:\s*{re.escape(group)}\b", full_text, flags=re.I)
        if not start_match:
            raise RuntimeError(f"Could not locate group section header for group={group}")

        start = start_match.start()
        remainder = full_text[start_match.end() :]

        # Find the next group header. Do not assume a specific ID format; servicers vary.
        next_match = re.search(r"\n\s*Group:\s*", remainder, flags=re.I)
        end = start_match.end() + next_match.start() if next_match else len(full_text)

        return full_text[start:end]

    def _open_group(self, page: Page, *, group: str, debug_dir: str) -> None:
        # Best-effort click into a group details view.
        patterns = [
            f"Group: {group}",
            f"Group {group}",
            group,
        ]
        clicked = False
        for pat in patterns:
            try:
                loc = page.get_by_text(pat, exact=False)
                if loc.count() > 0:
                    loc.first.click()
                    clicked = True
                    break
            except Exception:
                continue

        if not clicked:
            self._save_debug(page, debug_dir=debug_dir, name_prefix=f"loan_{group}_not_found")
            raise RuntimeError(f"Could not find clickable element for loan group {group}")

        # Wait for group header/text
        page.wait_for_timeout(750)
        if page.get_by_text(f"Group: {group}", exact=False).count() == 0:
            # Not fatal; some pages only show group code.
            logger.debug("Group header text not found after click (group=%s).", group)

    def _parse_loan_snapshot(self, *, group: str, body_text: str) -> LoanSnapshot:
        # Money fields
        principal = self._money_after(r"Principal Balance:\s*", body_text)
        outstanding = self._money_after(r"Outstanding Balance:\s*", body_text)
        daily_interest = self._money_after(r"Total Daily Interest Accrual:\s*", body_text, default=0)

        # Unpaid accrued interest line includes an \"as-of\" date embedded; ignore the date for now.
        accrued_interest = self._money_after(r"Unpaid Accrued Interest.*?:\s*", body_text)

        # Dates
        due_date = self._date_after(r"Due Date:\s*", body_text, default=None)

        last_payment_amount, last_payment_date = self._last_payment(body_text)

        eff_rate = self._text_after(r"Effective Interest Rate:\s*", body_text, default=None)
        reg_rate = self._text_after(r"Regulatory Interest Rate:\s*", body_text, default=None)

        return LoanSnapshot(
            group=group,
            principal_balance_cents=principal,
            accrued_interest_cents=accrued_interest,
            outstanding_balance_cents=outstanding,
            daily_interest_accrual_cents=daily_interest,
            due_date=due_date,
            last_payment_date=last_payment_date,
            last_payment_amount_cents=last_payment_amount,
            raw_effective_interest_rate=eff_rate,
            raw_regulatory_interest_rate=reg_rate,
        )

    def _last_payment(self, body_text: str) -> tuple[Optional[int], Optional[date]]:
        m = re.search(
            r"Last Payment Received:\s*(\$?[\d,]+\.\d{2})\s+on\s+(\d{1,2}/\d{1,2}/\d{4})",
            body_text,
        )
        if not m:
            return None, None
        return money_to_cents(m.group(1)), parse_us_date(m.group(2))

    def _money_after(self, label_pattern: str, text: str, *, default: Optional[int] = None) -> int:
        m = re.search(label_pattern + r"(\$?[\d,]+\.\d{2})", text)
        if not m:
            if default is None:
                raise RuntimeError(f"Could not find money for pattern: {label_pattern}")
            return default
        return money_to_cents(m.group(1))

    def _date_after(self, label_pattern: str, text: str, *, default: Optional[date]) -> Optional[date]:
        m = re.search(label_pattern + r"(\d{1,2}/\d{1,2}/\d{4})", text)
        if not m:
            return default
        return parse_us_date(m.group(1))

    def _text_after(self, label_pattern: str, text: str, *, default: Optional[str]) -> Optional[str]:
        m = re.search(label_pattern + r"([^\n\r]+)", text)
        if not m:
            return default
        return m.group(1).strip()

    def _extract_payment_allocations(
        self,
        page: Page,
        *,
        groups: list[str],
        debug_dir: str,
        max_payments_to_scan: int,
        payments_since: Optional[date] = None,
        expected_groups: Optional[set[str]] = None,
    ) -> list[PaymentAllocation]:
        expected_groups = {g.strip().upper() for g in (groups or []) if (g or "").strip()}

        # Best-effort: navigate to payment activity and open the first N payment details.
        self._wait_for_post_login_ready(page, debug_dir=debug_dir, timeout_ms=90_000)

        if self.provider == "edfinancial":
            return self._edf_extract_payment_allocations(
                page, groups=groups, debug_dir=debug_dir, payments_since=payments_since
            )
        self._step(page, debug_dir=debug_dir, name="payments_before_nav_payment_activity")
        self._goto_section(page, self.selectors.nav_payment_activity_text, debug_dir=debug_dir)
        self._step(page, debug_dir=debug_dir, name="payments_after_nav_payment_activity")

        # Best-effort: switch the history filter from "Last 12 Months" to "All" so older payments
        # are visible when scanning. If this fails, we proceed with the default selection.
        self._try_select_payment_activity_show_all(page)
        non_posted_dates: dict[date, str] = {}
        try:
            non_posted_dates = self._non_posted_payment_dates_from_payment_activity_text(page.inner_text("body"))
        except Exception:
            non_posted_dates = {}
        if non_posted_dates:
            logger.info("Detected %d non-posted payment entries; skipping them.", len(non_posted_dates))

        # Primary strategy: click the Payment Date links in the history table (they are the most stable entry point).
        # These appear as links like "11/26/2025".
        # Payment date entries may be links, buttons, or plain clickable cells depending on UI changes.
        date_re = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{4}\s*$")
        def _collect_date_texts() -> list[str]:
            for loc in (
                page.get_by_role("link", name=date_re),
                page.get_by_role("button", name=date_re),
                page.get_by_text(date_re),
            ):
                try:
                    date_texts = [t.strip() for t in loc.all_inner_texts() if t.strip()]
                except Exception:
                    date_texts = []
                if date_texts:
                    return date_texts
            return []

        date_texts = _collect_date_texts()
        if not date_texts:
            body_text = page.inner_text("body")
            if self._looks_like_no_recent_payments(body_text):
                if self._click_payment_history_all(page):
                    date_texts = _collect_date_texts()
                    if not date_texts:
                        body_text = page.inner_text("body")

            if not date_texts and self._looks_like_no_payment_history(body_text):
                logger.warning("No payment history entries found; skipping payment allocation extraction.")
                self._save_debug(page, debug_dir=debug_dir, name_prefix="payment_activity_no_history")
                return []

        if date_texts:
            # Keep order but drop duplicates.
            seen: set[str] = set()
            ordered_dates: list[str] = []
            for t in date_texts:
                if t in seen:
                    continue
                seen.add(t)
                ordered_dates.append(t)

            allocations: list[PaymentAllocation] = []
            opened_rows = 0
            parsed_rows = 0
            for raw_idx, dt_str in enumerate(ordered_dates):
                payment_dt = parse_us_date(dt_str)
                if payments_since and payment_dt < payments_since:
                    # The Payment Activity list is typically newest-first. Stop scanning once we hit
                    # entries older than the cutoff to avoid opening lots of historical detail pages.
                    logger.info(
                        "Stopping payment scan at %s (older than cutoff %s).",
                        payment_dt.isoformat(),
                        payments_since.isoformat(),
                    )
                    break

                if payment_dt in non_posted_dates:
                    logger.info(
                        "Skipping non-posted payment entry dated %s (status=%s).",
                        payment_dt.isoformat(),
                        non_posted_dates[payment_dt],
                    )
                    continue

                if opened_rows >= max_payments_to_scan:
                    break

                idx = opened_rows
                opened_rows += 1
                try:
                    # Ensure we're on the Payment Activity list before each click.
                    self._goto_section(page, self.selectors.nav_payment_activity_text, debug_dir=debug_dir)
                    self._step(page, debug_dir=debug_dir, name=f"payments_before_open_{idx}_{dt_str}")

                    # First attempt: role/text-driven click.
                    self._click_payment_date_entry(page, dt_str, details_link_first=False)
                    self._wait_for_settle(page)
                    body_text = self._wait_for_payment_detail_context(
                        page,
                        expected_groups=expected_groups or None,
                    )

                    # Retry once with explicit table-anchor selector when detail content didn't appear.
                    if not self._looks_like_payment_detail_context(body_text, expected_groups=expected_groups or None):
                        logger.warning(
                            "Payment detail did not open for date %s on first click; retrying via detailsLink.",
                            dt_str,
                        )
                        self._click_payment_date_entry(page, dt_str, details_link_first=True)
                        self._wait_for_settle(page)
                        body_text = self._wait_for_payment_detail_context(
                            page,
                            expected_groups=expected_groups or None,
                        )

                    if not self._looks_like_payment_detail_context(body_text, expected_groups=expected_groups or None):
                        self._save_debug(page, debug_dir=debug_dir, name_prefix=f"payment_detail_{idx}_not_opened")
                        logger.warning(
                            "Payment detail never reached parseable state for date %s (idx=%d); skipping row.",
                            dt_str,
                            idx,
                        )
                        continue

                    parsed_rows += 1
                    self._step(page, debug_dir=debug_dir, name=f"payments_after_open_{idx}_{dt_str}")
                    allocations.extend(
                        self._parse_payment_allocations(
                            body_text,
                            payment_date=payment_dt,
                            expected_groups=expected_groups or None,
                        )
                    )
                except Exception:
                    self._save_debug(page, debug_dir=debug_dir, name_prefix=f"payment_detail_{idx}_error")
                    logger.warning(
                        "Failed to parse payment detail for date %s (idx=%d); skipping row.",
                        dt_str, idx, exc_info=True,
                    )
                finally:
                    # Return to Payment Activity list without relying on browser history.
                    self._close_payment_detail(page)

            if not allocations and parsed_rows > 0:
                raise RuntimeError(
                    f"All {parsed_rows} parseable payment detail rows failed to parse; aborting. "
                    "Check debug artifacts (payment_detail_*_error) for details."
                )
            if not allocations and opened_rows > 0 and parsed_rows == 0:
                logger.warning(
                    "Opened %d payment rows but none reached a parseable detail view; "
                    "continuing without payment allocations for this run.",
                    opened_rows,
                )
            return allocations

        # Gather clickable \"View/Details\" elements.
        openers = None
        for open_text in self.selectors.payment_detail_open_texts:
            try:
                candidate = page.get_by_role("link", name=re.compile(open_text, re.I))
                if candidate.count() == 0:
                    candidate = page.get_by_role("button", name=re.compile(open_text, re.I))
                if candidate.count() > 0:
                    openers = candidate
                    break
            except Exception:
                continue

        if openers is None or openers.count() == 0:
            logger.warning("Could not find payment detail openers; skipping payment allocation extraction.")
            self._save_debug(page, debug_dir=debug_dir, name_prefix="payment_activity_no_openers")
            return []

        allocations: list[PaymentAllocation] = []
        count = min(openers.count(), max_payments_to_scan)
        opened_rows = 0
        parsed_rows = 0
        for idx in range(count):
            try:
                openers.nth(idx).click()
                opened_rows += 1
                page.wait_for_timeout(750)

                # Wait for details page to contain expected text.
                for ready_text in self.selectors.payment_detail_ready_texts:
                    if page.get_by_text(ready_text, exact=False).count() > 0:
                        break

                body_text = self._wait_for_payment_detail_context(
                    page,
                    expected_groups=expected_groups or None,
                )
                if not self._looks_like_payment_detail_context(body_text, expected_groups=expected_groups or None):
                    self._save_debug(page, debug_dir=debug_dir, name_prefix=f"payment_detail_{idx}_not_opened")
                    logger.warning(
                        "Fallback opener did not reach parseable payment detail state (idx=%d); skipping row.",
                        idx,
                    )
                    continue

                parsed_rows += 1
                parsed = self._parse_payment_allocations(body_text, expected_groups=expected_groups or None)
                if payments_since and parsed and parsed[0].payment_date < payments_since:
                    logger.info(
                        "Stopping payment scan at %s (older than cutoff %s).",
                        parsed[0].payment_date.isoformat(),
                        payments_since.isoformat(),
                    )
                    break
                allocations.extend(parsed)
            except Exception:
                self._save_debug(page, debug_dir=debug_dir, name_prefix=f"payment_detail_{idx}_error")
                logger.warning(
                    "Failed to parse payment detail from fallback opener (idx=%d); skipping row.",
                    idx,
                    exc_info=True,
                )
            finally:
                self._close_payment_detail(page)

        if not allocations and parsed_rows > 0:
            raise RuntimeError(
                f"All {parsed_rows} parseable payment detail rows failed to parse; aborting. "
                "Check debug artifacts (payment_detail_*_error) for details."
            )
        if not allocations and opened_rows > 0 and parsed_rows == 0:
            logger.warning(
                "Fallback opener clicked %d rows but none reached parseable detail view; "
                "continuing without payment allocations for this run.",
                opened_rows,
            )
        return allocations

    def _try_select_payment_activity_show_all(self, page: Page) -> None:
        """
        Nelnet's Payment Activity page can default to showing only the last 12 months.
        Try to switch it to "All" so the date scan sees all available history.

        This is intentionally best-effort and should never raise.
        """
        try:
            # If the page uses a native <select>, this is the most reliable.
            selects = page.locator("select")
            for i in range(selects.count()):
                try:
                    sel = selects.nth(i)
                    sel.select_option(label="All")
                    page.wait_for_timeout(500)
                    return
                except Exception:
                    continue
        except Exception:
            pass

        # Fallback: try clicking an "All" control directly (some UIs render this as a segmented control).
        for role in ("button", "option", "link"):
            try:
                loc = page.get_by_role(role, name=re.compile(r"^All$", re.I))
                if loc.count() > 0:
                    loc.first.click()
                    page.wait_for_timeout(500)
                    return
            except Exception:
                continue

        try:
            # Last resort: click by exact text. Avoid non-exact matches (e.g. "All Rights Reserved").
            loc = page.get_by_text("All", exact=True)
            if loc.count() > 0:
                loc.first.click()
                page.wait_for_timeout(500)
        except Exception:
            pass

    _NON_POSTED_STATUS_RE = re.compile(
        r"\b(cancel+l?ed|pending|scheduled|processing)\b", re.I
    )

    def _non_posted_payment_dates_from_payment_activity_text(
        self, body_text: str
    ) -> dict[date, str]:
        """
        Parse the Payment Activity list view and find payment dates whose status is non-posted
        (cancelled, pending, scheduled, processing).

        Returns a dict mapping each non-posted date to the matched status keyword so callers
        can log which status caused the skip.
        """
        lines = [ln.strip() for ln in (body_text or "").splitlines() if ln.strip()]

        date_start_re = re.compile(r"^(\d{1,2}/\d{1,2}/\d{4})\b")

        def _non_posted_status(block_lines: list[str]) -> Optional[str]:
            for ln in block_lines:
                m = self._NON_POSTED_STATUS_RE.search(ln)
                if m:
                    return m.group(1).lower()
            return None

        out: dict[date, str] = {}
        current_date: Optional[str] = None
        current_block: list[str] = []

        for ln in lines:
            m = date_start_re.match(ln)
            if m:
                if current_date:
                    status = _non_posted_status(current_block)
                    if status:
                        try:
                            out[parse_us_date(current_date)] = status
                        except Exception:
                            pass
                current_date = m.group(1)
                current_block = [ln]
                continue

            if current_date is not None:
                current_block.append(ln)

        if current_date:
            status = _non_posted_status(current_block)
            if status:
                try:
                    out[parse_us_date(current_date)] = status
                except Exception:
                    pass

        return out

    def _parse_payment_allocations(
        self,
        body_text: str,
        payment_date: Optional[date] = None,
        *,
        expected_groups: Optional[set[str]] = None,
    ) -> list[PaymentAllocation]:
        # Payment date (prefer caller-provided date from the clicked row to avoid ambiguity)
        if payment_date is None:
            payment_date = self._find_payment_date(body_text)

        # Payment reference (optional)
        ref = None
        for pat in (
            r"Confirmation\s*Number:\s*([A-Z0-9-]+)",
            r"Payment\s*ID:\s*([A-Z0-9-]+)",
            r"Reference:\s*([A-Z0-9-]+)",
        ):
            m = re.search(pat, body_text, re.I)
            if m:
                ref = m.group(1)
                break

        lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
        expected = {g.upper() for g in (expected_groups or set())}

        group_rows: list[tuple[str, int, int, int]] = []
        total_payment_cents: Optional[int] = None
        seen_groups: set[str] = set()

        money_re = re.compile(r"[-+]?\$?\s*[\d,]+\.\d{2}")
        expected_group_re: Optional[re.Pattern[str]] = None
        if expected_groups:
            # Prefer longer tokens first (defensive; groups are usually 2 chars like "AA").
            parts = sorted({g.strip().upper() for g in expected_groups if (g or "").strip()}, key=len, reverse=True)
            if parts:
                expected_group_re = re.compile(r"\b(" + "|".join(map(re.escape, parts)) + r")\b")

        def _money_amounts(s: str) -> list[int]:
            vals = money_re.findall(s or "")
            out: list[int] = []
            for v in vals:
                try:
                    out.append(money_to_cents(v))
                except Exception:
                    continue
            return out

        def _infer_total_principal_interest(amounts: list[int]) -> Optional[tuple[int, int, int]]:
            """
            Interpret a list of cents values as (total, principal, interest).

            Supports a few common layouts:
            - [total, principal, interest]
            - [principal, interest, total]
            - [principal, interest]  -> total = principal + interest
            """
            amts = [int(a) for a in amounts if a is not None]
            if not amts:
                return None

            if len(amts) == 1:
                return None

            if len(amts) == 2:
                a, b = amts
                principal, interest = (a, b)
                # Heuristic: principal is usually the larger component.
                if abs(interest) > abs(principal):
                    principal, interest = interest, principal
                total = principal + interest
                return total, principal, interest

            # Use first 3 values by default, but try to infer which one is the total by sum-matching.
            a, b, c = amts[0], amts[1], amts[2]
            if a == b + c:
                return a, b, c
            if b == a + c:
                return b, a, c
            if c == a + b:
                return c, a, b

            # Fallback: pick the largest as the total, and the remaining as principal/interest.
            trip = [a, b, c]
            idx_total = max(range(3), key=lambda i: abs(trip[i]))
            total = trip[idx_total]
            rest = [trip[i] for i in range(3) if i != idx_total]
            principal, interest = rest[0], rest[1]
            if abs(interest) > abs(principal):
                principal, interest = interest, principal
            return total, principal, interest

        def _extract_group_inline_row(ln: str) -> Optional[tuple[str, int, int, int]]:
            """
            Parse a single-line allocation row.
            Accepts formats like:
              - "AA  $31.20  $20.22  $10.98"
              - "Loan Group AA  $31.20  $20.22  $10.98"
              - "Group: AA  $31.20  $20.22  $10.98"
            """
            raw = (ln or "").strip()
            if not raw:
                return None

            # Group IDs are usually 2-char tokens like "AA", but some servicers render hyphenated IDs
            # like "1-01". Accept hyphens as long as the token starts with an alphanumeric.
            group_token_re = r"[A-Z0-9](?:[A-Z0-9-]{1,15})"

            # Extract group
            group: Optional[str] = None
            if expected_group_re is not None:
                # Some layouts include other text before the group (e.g. a "Details" toggle),
                # so search for an expected group token anywhere in the row.
                mg = expected_group_re.search(raw)
                if mg:
                    group = mg.group(1).upper()
            m = re.match(rf"^(?:Loan\s+Group|Group)\s*:?\s*({group_token_re})\b", raw, re.I)
            if m:
                group = m.group(1).upper()
            else:
                first = raw.split()[0] if raw.split() else ""
                if re.fullmatch(group_token_re, first):
                    group = first.upper()

            if not group or group == "TOTAL":
                return None
            if expected_groups is not None and group not in expected_groups:
                return None

            amts = _money_amounts(raw)
            inferred = _infer_total_principal_interest(amts)
            if not inferred:
                return None
            total, principal, interest = inferred
            return group, total, principal, interest

        def _is_group_code_only(ln: str) -> Optional[str]:
            raw = (ln or "").strip()
            if not raw:
                return None

            group_token_re = r"[A-Z0-9](?:[A-Z0-9-]{1,15})"

            # "Loan Group: AA" or "Group AA"
            m = re.match(rf"^(?:Loan\s+Group|Group)\s*:?\s*({group_token_re})\s*$", raw, re.I)
            if m:
                g = m.group(1).upper()
                if g != "TOTAL" and (expected_groups is None or g in expected_groups):
                    return g
                return None

            # Pure group code line (common when the portal renders tables responsively)
            if re.fullmatch(group_token_re, raw):
                g = raw.upper()
                if g != "TOTAL" and (expected_groups is None or g in expected_groups):
                    return g
            return None

        # Pass 1: parse any obvious inline rows + total row (single line or label+values split across lines).
        for idx, ln in enumerate(lines):
            # Total row: "Total $278.52 $184.12 $94.40"
            m2 = re.match(
                r"^Total\s+\$?([\d,]+\.\d{2})\s+\$?([\d,]+\.\d{2})\s+\$?([\d,]+\.\d{2})\s*$",
                ln,
                re.I,
            )
            if m2 and total_payment_cents is None:
                total_payment_cents = money_to_cents(m2.group(1))
                continue

            # Total label on its own, followed by values on subsequent lines:
            if total_payment_cents is None and re.fullmatch(r"Total", ln, re.I):
                for j in range(idx + 1, min(idx + 6, len(lines))):
                    nxt = lines[j]
                    amts = _money_amounts(nxt)
                    if amts:
                        total_payment_cents = amts[0]
                        break

            row = _extract_group_inline_row(ln)
            if row:
                group_rows.append(row)

        # Pass 2: handle responsive layouts where each cell renders on its own line (group code, then amounts/labels).
        #
        # Example:
        #   AA
        #   $31.20
        #   $20.22
        #   $10.98
        #
        # Or:
        #   Loan Group: AA
        #   Total Applied
        #   $31.20
        #   Principal
        #   $20.22
        #   Interest
        #   $10.98
        seen_groups: set[str] = {g for (g, _, _, _) in group_rows}
        i = 0
        while i < len(lines):
            g = _is_group_code_only(lines[i])
            if not g or g in seen_groups:
                i += 1
                continue

            # Gather a small block after the group label, stopping if we hit the next group or a Total row.
            block = []
            j = i + 1
            max_lookahead = min(len(lines), i + 18)
            while j < max_lookahead:
                ln = lines[j]
                if _is_group_code_only(ln):
                    break
                if re.match(r"^Total\b", ln, re.I):
                    break
                block.append(ln)
                j += 1

            pending_label: Optional[str] = None
            total_applied: Optional[int] = None
            principal: Optional[int] = None
            interest: Optional[int] = None
            loose_amounts: list[int] = []

            def _label_from_line(s: str) -> Optional[str]:
                low = (s or "").lower()
                if "principal" in low:
                    return "principal"
                if "interest" in low:
                    return "interest"
                if "total" in low and ("applied" in low or "amount" in low or "payment" in low):
                    return "total"
                if "total applied" in low:
                    return "total"
                return None

            for ln in block:
                label = _label_from_line(ln)
                amts = _money_amounts(ln)

                if not amts:
                    if label:
                        pending_label = label
                    continue

                loose_amounts.extend(amts)

                # If the label is in the same line (e.g. "Principal $20.22"), or we saw a label on a prior line.
                use_label = label or pending_label
                if use_label and len(amts) == 1:
                    if use_label == "total" and total_applied is None:
                        total_applied = amts[0]
                    elif use_label == "principal" and principal is None:
                        principal = amts[0]
                    elif use_label == "interest" and interest is None:
                        interest = amts[0]
                    pending_label = None

            # Fallback: infer from the first few amounts found in the block.
            inferred = _infer_total_principal_interest(loose_amounts)
            if inferred:
                inf_total, inf_principal, inf_interest = inferred
                if total_applied is None:
                    total_applied = inf_total
                if principal is None:
                    principal = inf_principal
                if interest is None:
                    interest = inf_interest

            if total_applied is not None and principal is not None and interest is not None:
                group_rows.append((g, total_applied, principal, interest))
                seen_groups.add(g)

            i = j if j > i else i + 1

        if not group_rows:
            raise RuntimeError("Could not parse any group allocation rows from payment detail page")

        if total_payment_cents is None:
            # Fallback: sum the group totals (should equal payment total)
            total_payment_cents = sum(r[1] for r in group_rows)

        return [
            PaymentAllocation(
                payment_date=payment_date,
                group=group,
                total_applied_cents=total_applied,
                principal_applied_cents=principal,
                interest_applied_cents=interest,
                payment_total_cents=total_payment_cents,
                payment_reference=ref,
            )
            for (group, total_applied, principal, interest) in group_rows
        ]

    def _find_payment_date(self, body_text: str) -> date:
        m = re.search(r"(Payment\s*Date|Date)\s*:\s*(\d{1,2}/\d{1,2}/\d{4})", body_text, re.I)
        if m:
            return parse_us_date(m.group(2))
        # Fallback: if there is exactly one date in the details view, use it.
        dates = re.findall(r"\b\d{1,2}/\d{1,2}/\d{4}\b", body_text)
        uniq = list(dict.fromkeys(dates))
        if len(uniq) == 1:
            return parse_us_date(uniq[0])
        raise RuntimeError(f"Could not reliably determine payment date from detail page (found {len(uniq)} dates)")

    def _close_payment_detail(self, page: Page) -> None:
        # Best-effort: close modal/detail view without relying on browser history (SPA).
        for t in self.selectors.payment_detail_close_texts:
            try:
                btn = page.get_by_role("button", name=t)
                if btn.count() > 0:
                    btn.first.click()
                    page.wait_for_timeout(500)
                    return
            except Exception:
                pass

            try:
                link = page.get_by_role("link", name=t)
                if link.count() > 0:
                    link.first.click()
                    page.wait_for_timeout(500)
                    return
            except Exception:
                pass

            if len(t) >= 7 or " " in t:
                try:
                    txt = page.get_by_text(t, exact=False)
                    if txt.count() > 0:
                        txt.first.click()
                        page.wait_for_timeout(500)
                        return
                except Exception:
                    pass

        # Try navigating back to Payment Activity explicitly.
        try:
            self._goto_section(page, self.selectors.nav_payment_activity_text, debug_dir="data/debug")
            page.wait_for_timeout(500)
            return
        except Exception:
            pass

        # Fallback: browser back.
        try:
            page.go_back()
            page.wait_for_timeout(500)
            return
        except Exception:
            pass

        # Last resort: ESC
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
        except Exception:
            pass

    def _goto_section(self, page: Page, nav_texts: tuple[str, ...], *, debug_dir: str) -> None:
        """
        Best-effort navigation helper for a SPA.

        Notes:
        - Portals often render multiple matching elements (header nav, dashboard cards, footer).
          Clicking `.first` is brittle; we instead try all candidates.
        - We prefer candidates that look like real navigation targets:
          elements with `href` or `routerlink` attributes, and ones whose URL contains words
          from the nav label (e.g. "payment-activity" for "Payment Activity").
        - Some labels (e.g. "Payments") may be dropdown toggles (no href/routerlink). We'll click them
          to expand menus, then re-scan for the real destination links.
        """

        def _label_words(label: str) -> list[str]:
            # Keep alphanumerics, split on spaces/punct. Drop very short/common words.
            raw = re.findall(r"[a-z0-9]+", (label or "").casefold())
            stop = {"the", "and", "or", "my", "a", "an", "to", "of"}
            return [w for w in raw if len(w) >= 3 and w not in stop]

        def _candidate_score(*, label: str, href: str, routerlink: str, visible: bool) -> int:
            target = (href or routerlink or "").strip().casefold()
            score = 0
            if href:
                score += 50
            if routerlink:
                score += 50
            if target:
                for w in _label_words(label):
                    if w in target:
                        score += 10
            if visible:
                score += 5
            else:
                score -= 100
            return score

        def _try_locator_group(label: str, loc) -> tuple[bool, bool]:
            """
            Try clicking all candidates in a locator group.
            Returns (navigated, clicked_non_nav):
            - navigated=True if we successfully clicked a candidate with href/routerlink
            - clicked_non_nav=True if we clicked something without href/routerlink (likely a menu toggle)
            """
            try:
                n = loc.count()
            except Exception:
                return False, False

            # Cap to avoid pathological matches in case a label is too generic.
            n = min(int(n), 25)
            if n <= 0:
                return False, False

            candidates: list[tuple[int, object, str, str]] = []
            for i in range(n):
                el = loc.nth(i)
                href = ""
                routerlink = ""
                visible = False
                try:
                    visible = bool(el.is_visible())
                except Exception:
                    visible = False
                try:
                    href = (el.get_attribute("href") or "").strip()
                except Exception:
                    href = ""
                try:
                    # Angular uses `routerlink` (lowercase in HTML), but keep this defensive.
                    routerlink = (el.get_attribute("routerlink") or el.get_attribute("routerLink") or "").strip()
                except Exception:
                    routerlink = ""

                score = _candidate_score(label=label, href=href, routerlink=routerlink, visible=visible)
                candidates.append((score, el, href, routerlink))

            # Highest score first.
            candidates.sort(key=lambda x: x[0], reverse=True)

            clicked_non_nav = False
            for score, el, href, routerlink in candidates:
                try:
                    if not el.is_visible():
                        continue
                    el.scroll_into_view_if_needed(timeout=2_000)
                    el.click(timeout=5_000)
                    self._wait_for_settle(page)
                    if href or routerlink:
                        logger.debug(
                            "Navigation click succeeded (label=%r href=%r routerlink=%r score=%s)",
                            label,
                            href,
                            routerlink,
                            score,
                        )
                        return True, False
                    # Likely a toggle; allow a rescan so newly visible menu items can be clicked.
                    logger.debug(
                        "Clicked non-nav candidate (label=%r; no href/routerlink; score=%s) - will rescan.",
                        label,
                        score,
                    )
                    clicked_non_nav = True
                    return False, True
                except Exception:
                    continue

            return False, clicked_non_nav

        # Do a few rounds to allow "toggle then click submenu" patterns.
        for _round in range(3):
            expanded_menu = False
            for t in nav_texts:
                pat = re.compile(re.escape(t), re.I)

                navigated, clicked_non_nav = _try_locator_group(t, page.get_by_role("link", name=pat))
                if navigated:
                    return
                expanded_menu = expanded_menu or clicked_non_nav

                navigated, clicked_non_nav = _try_locator_group(t, page.get_by_role("button", name=pat))
                if navigated:
                    return
                expanded_menu = expanded_menu or clicked_non_nav

                # Fallback: for longer labels, try clicking by visible text (can match custom elements).
                # We keep this low-impact by still prioritizing candidates with href/routerlink.
                if len(t) >= 7 or " " in t:
                    navigated, clicked_non_nav = _try_locator_group(t, page.get_by_text(t, exact=False))
                    if navigated:
                        return
                    expanded_menu = expanded_menu or clicked_non_nav

            if not expanded_menu:
                break

        # If we cannot navigate, dump debug and keep going (caller may still be on correct page).
        logger.warning("Could not navigate using texts=%s; continuing.", nav_texts)
        self._save_debug(page, debug_dir=debug_dir, name_prefix="nav_failed")

    def _save_debug(self, page: Page, *, debug_dir: str, name_prefix: str) -> None:
        try:
            out_dir = Path(debug_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / f"{name_prefix}.png"), full_page=True)
            (out_dir / f"{name_prefix}.html").write_text(page.content(), encoding="utf-8")
            # Also save the rendered body text so parsing can be debugged offline without DOM tooling.
            try:
                (out_dir / f"{name_prefix}.txt").write_text(page.inner_text("body"), encoding="utf-8")
            except Exception:
                pass
        except Exception:
            logger.debug("Failed to save debug artifacts.", exc_info=True)

    def _step(self, page: Page, *, debug_dir: str, name: str) -> None:
        """
        If enabled, log step-by-step progress and optionally save screenshots.
        """
        if not self._step_log_enabled and not self._step_debug_enabled:
            return

        self._step_counter += 1
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_")[:60] or "step"
        prefix = f"step_{self._step_counter:02d}_{safe}"

        try:
            logger.info("Step %02d %s (url=%s)", self._step_counter, name, getattr(page, "url", ""))
        except Exception:
            pass

        if not self._step_debug_enabled:
            return

        try:
            out_dir = Path(debug_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out_dir / f"{prefix}.png"), full_page=True)
        except Exception:
            logger.debug("Failed to save step screenshot (name=%s).", name, exc_info=True)

        if self._step_delay_ms > 0:
            try:
                page.wait_for_timeout(self._step_delay_ms)
            except Exception:
                pass


