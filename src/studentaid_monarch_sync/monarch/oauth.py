"""
OAuth 2.1 (PKCE) login for Monarch's official MCP endpoint.

Why this exists
---------------
Browser-cookie sessions (`MONARCH_COOKIE_STRING`) have a fixed lifetime (~30-50 days observed) and cannot be renewed
without a human copying a new cookie out of DevTools. Monarch's official MCP server uses standard OAuth with a
`refresh_token` grant, so an unattended job can renew itself.

Important behavior (verified against api.monarch.com):
- access tokens last 1 hour (`expires_in=3600`)
- every refresh ROTATES the refresh token, so the new one must be persisted before anything else happens
- the refresh-token lifetime is not published; `last_refresh_at`/`created_at` are stored so it can be measured

The token file is the only state. Keep exactly one live copy (the NAS `data/` folder): a second copy that also refreshes
would invalidate the first.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://api.monarch.com"
RESOURCE_URL = f"{BASE_URL}/mcp"
REGISTER_URL = f"{BASE_URL}/oauth/register"
AUTHORIZE_URL = f"{BASE_URL}/oauth/authorize/"
TOKEN_URL = f"{BASE_URL}/oauth/token/"
REVOKE_URL = f"{BASE_URL}/oauth/revoke/"
SCOPE = "mcp:read mcp:write"
USER_AGENT = "studentaid-monarch-sync/oauth"
DEFAULT_LOOPBACK_PORT = 8765

# Refresh the access token when it has less than this many seconds left.
EXPIRY_SKEW_SECONDS = 120


class MonarchAuthError(RuntimeError):
    """The saved OAuth grant is missing or was rejected. A human must run `bootstrap-monarch-oauth` again."""


# OAuth error codes that mean "this grant is dead; a human must re-authorize".
_GRANT_REJECTED_CODES = {"invalid_grant", "invalid_client", "unauthorized_client", "invalid_token"}
# Codes that mean "try again later" even though they arrive as a 4xx.
_TRANSIENT_CODES = {"temporarily_unavailable", "server_error"}


class MonarchTransientAuthError(RuntimeError):
    """Token endpoint was unreachable or returned a server error. The saved grant is untouched; retrying is safe."""


def _now() -> float:
    return time.time()


class OAuthStore:
    """JSON token file with atomic writes and a small cross-process lock."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        http: Optional[Any] = None,
        now: Callable[[], float] = _now,
    ) -> None:
        self.path = Path(path)
        self._http = http or requests
        self._now = now
        self._thread_lock = threading.Lock()
        # Newest record we obtained in this process. Used only if persisting it to disk failed, so the current run can
        # still finish with the rotated token instead of discarding it.
        self._mem: Optional[Dict[str, Any]] = None

    @property
    def _pending_path(self) -> Path:
        return Path(str(self.path) + ".pending")

    # ---- persistence -------------------------------------------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    @staticmethod
    def _read_json(path: Path) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise MonarchAuthError(f"Monarch OAuth file {path} is unreadable ({e}). Re-run bootstrap-monarch-oauth.") from e
        return data if isinstance(data, dict) else None

    def load(self) -> Optional[Dict[str, Any]]:
        data = self._read_json(self.path)

        # A `.pending` sidecar exists only when saving the main file failed right after Monarch rotated the refresh
        # token, so it is newer than the main file by construction. Adopt it and try to promote it.
        try:
            pending = self._read_json(self._pending_path)
        except MonarchAuthError:
            pending = None
        if pending and pending.get("refresh_token"):
            data = pending
            try:
                self.save(pending)
                self._pending_path.unlink()
                logger.warning("Recovered Monarch OAuth grant from %s", self._pending_path.name)
            except OSError:
                logger.debug("Could not promote pending Monarch OAuth grant yet", exc_info=True)

        mem = self._mem
        if mem and (not data or float(mem.get("last_refresh_at") or 0) > float(data.get("last_refresh_at") or 0)):
            data = mem
        return data

    def save(self, data: Dict[str, Any]) -> None:
        """Atomic replace so a crash can never leave a half-written (and therefore lost) refresh token."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            self._replace_with_retry(tmp, self.path)
            self._fsync_dir(self.path.parent)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _replace_with_retry(src: str | os.PathLike[str], dst: Path, attempts: int = 5) -> None:
        # On Windows os.replace raises PermissionError while another handle has the target open (e.g. a concurrent read).
        for i in range(attempts):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if i == attempts - 1:
                    raise
                time.sleep(0.2 * (i + 1))

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        """Make the rename itself durable (POSIX). A power cut right after a refresh must not resurrect the old file."""
        if os.name != "posix":
            return
        try:
            fd = os.open(str(directory), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    @contextmanager
    def _lock(self, *, timeout_s: float = 60.0, stale_s: float = 180.0) -> Iterator[None]:
        lock_path = Path(str(self.path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout_s
        with self._thread_lock:
            while True:
                try:
                    fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.close(fd)
                    break
                except FileExistsError:
                    try:
                        if time.time() - lock_path.stat().st_mtime > stale_s:
                            lock_path.unlink()
                            continue
                    except OSError:
                        pass
                    if time.monotonic() > deadline:
                        raise MonarchTransientAuthError(f"Timed out waiting for token lock {lock_path}")
                    time.sleep(0.2)
            try:
                yield
            finally:
                try:
                    lock_path.unlink()
                except OSError:
                    pass

    # ---- token lifecycle ---------------------------------------------------------------------------------------

    def describe(self) -> Dict[str, Any]:
        """Non-secret summary for logs/preflight."""
        data = self.load() or {}
        now = self._now()
        created = float(data.get("created_at") or 0) or None
        last = float(data.get("last_refresh_at") or 0) or None
        exp = float(data.get("expires_at") or 0) or None
        return {
            "grant_age_days": round((now - created) / 86400, 1) if created else None,
            "since_last_refresh_days": round((now - last) / 86400, 2) if last else None,
            "access_token_valid_s": int(exp - now) if exp else None,
            "refresh_count": int(data.get("refresh_count") or 0),
        }

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        data = self.load()
        if not data or not data.get("refresh_token") or not data.get("client_id"):
            raise MonarchAuthError(
                f"No Monarch OAuth grant at {self.path}. Run `bootstrap-monarch-oauth` on a machine with a browser "
                "and copy the file into the sync's data/ folder."
            )
        if not force_refresh and self._is_fresh(data):
            return str(data["access_token"])

        with self._lock():
            # Another process/thread may have refreshed while we waited for the lock.
            data = self.load() or data
            if not force_refresh and self._is_fresh(data):
                return str(data["access_token"])
            data = self._refresh_locked(data)
            return str(data["access_token"])

    def _is_fresh(self, data: Dict[str, Any]) -> bool:
        if not data.get("access_token"):
            return False
        return float(data.get("expires_at") or 0) - self._now() > EXPIRY_SKEW_SECONDS

    def _refresh_locked(self, data: Dict[str, Any]) -> Dict[str, Any]:
        try:
            resp = self._http.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": data["refresh_token"],
                    "client_id": data["client_id"],
                    "resource": RESOURCE_URL,
                },
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=30,
            )
        except requests.RequestException as e:
            raise MonarchTransientAuthError(f"Monarch token endpoint unreachable: {e}") from e

        status = resp.status_code
        if status >= 400:
            code = _error_code(resp)
            detail = _safe_error(resp)
            # Only an explicit "this grant is no good" answer should tell a human to re-authorize. WAF/edge blocks (403),
            # timeouts, rate limits and 5xx say nothing about the grant, so they are retryable and leave the file alone.
            if status in (400, 401) and code not in _TRANSIENT_CODES:
                if code in _GRANT_REJECTED_CODES or not code:
                    raise MonarchAuthError(
                        f"Monarch rejected the saved OAuth refresh token (HTTP {status}: {detail}). "
                        "The grant expired or was revoked; run `bootstrap-monarch-oauth` again."
                    )
            raise MonarchTransientAuthError(f"Monarch token endpoint returned HTTP {status} ({detail})")

        try:
            tok = resp.json()
            access = tok["access_token"]
        except (ValueError, KeyError, TypeError) as e:
            raise MonarchTransientAuthError("Monarch token endpoint returned an unexpected response") from e
        now = self._now()
        new = dict(data)
        new["access_token"] = access
        # Rotation: persist the NEW refresh token. Keep the old only if the server did not send one.
        new["refresh_token"] = tok.get("refresh_token") or data["refresh_token"]
        new["expires_at"] = now + float(tok.get("expires_in") or 3600)
        new["last_refresh_at"] = now
        new["refresh_count"] = int(data.get("refresh_count") or 0) + 1
        new["scope"] = tok.get("scope", data.get("scope", SCOPE))
        # Monarch has now invalidated the old refresh token, so `new` is the only copy of the grant that works.
        # Persist it BEFORE returning the access token to the caller, and never let a failed write discard it.
        self._mem = new
        try:
            self.save(new)
        except Exception:
            logger.critical(
                "Could not save the rotated Monarch OAuth refresh token to %s. Trying a sidecar copy; "
                "if that also fails the grant is lost after this run and bootstrap-monarch-oauth must be rerun.",
                self.path,
                exc_info=True,
            )
            try:
                self._write_pending(new)
            except Exception:
                logger.critical("Could not write %s either; the new refresh token exists only in memory.", self._pending_path, exc_info=True)
        logger.info("Monarch OAuth access token refreshed (refresh_count=%d)", new["refresh_count"])
        return new

    def _write_pending(self, data: Dict[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._pending_path)

    def revoke(self) -> None:
        data = self.load()
        if not data:
            return
        try:
            self._http.post(
                REVOKE_URL,
                data={"token": data.get("refresh_token", ""), "token_type_hint": "refresh_token", "client_id": data.get("client_id", "")},
                headers={"User-Agent": USER_AGENT},
                timeout=30,
            )
        except requests.RequestException:
            logger.debug("Monarch OAuth revoke failed", exc_info=True)


def _error_code(resp: Any) -> str:
    try:
        return str((resp.json() or {}).get("error") or "").strip().lower()
    except Exception:
        return ""


def _safe_error(resp: Any) -> str:
    try:
        j = resp.json()
        return str(j.get("error_description") or j.get("error") or j)[:200]
    except Exception:
        return (getattr(resp, "text", "") or "")[:200]


# ---- one-time interactive bootstrap (needs a browser; run on the desktop, not the NAS) ----------------------------


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def bootstrap(
    out_path: str | os.PathLike[str],
    *,
    port: int = DEFAULT_LOOPBACK_PORT,
    open_browser: bool = True,
    new_client: bool = False,
    timeout_s: int = 600,
    http: Optional[Any] = None,
    say: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """
    Register (or reuse) an OAuth client, send the user to Monarch's consent screen, and save the resulting tokens.
    Returns the saved record. The user approves the consent screen themselves in their own browser.
    """
    http = http or requests
    store = OAuthStore(out_path, http=http)
    existing = None if new_client else store.load()
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    client_id = (existing or {}).get("client_id")
    if not client_id or (existing or {}).get("redirect_uri") != redirect_uri:
        r = http.post(
            REGISTER_URL,
            json={
                "client_name": "Student loan sync",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": SCOPE,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        )
        if r.status_code >= 300:
            raise RuntimeError(f"Monarch OAuth client registration failed: HTTP {r.status_code} {_safe_error(r)}")
        client_id = r.json()["client_id"]

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    auth_url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": SCOPE,
            "state": state,
            "resource": RESOURCE_URL,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )

    got: Dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:  # silence request logging
            pass

        def do_GET(self) -> None:  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            if u.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<h3>Monarch connected. You can close this tab.</h3>")

    server = HTTPServer(("127.0.0.1", port), _Handler)
    server.timeout = 1
    try:
        say("Opening Monarch's consent screen in your browser. Approve it there (Sign in with Apple works).")
        say(f"If no browser opens, visit:\n{auth_url}")
        if open_browser:
            webbrowser.open(auth_url)
        deadline = time.time() + timeout_s
        while not got and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if not got:
        raise RuntimeError("Timed out waiting for Monarch approval.")
    if got.get("state") != state or "code" not in got:
        raise RuntimeError(f"Monarch approval failed: {got.get('error_description') or got.get('error') or 'bad callback'}")

    resp = http.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": got["code"],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": RESOURCE_URL,
        },
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=30,
    )
    if resp.status_code >= 300:
        raise RuntimeError(f"Monarch token exchange failed: HTTP {resp.status_code} {_safe_error(resp)}")
    tok = resp.json()
    if not tok.get("refresh_token"):
        raise RuntimeError("Monarch returned no refresh token; auto-renewal is not possible with this grant.")

    now = time.time()
    record = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "access_token": tok["access_token"],
        "refresh_token": tok["refresh_token"],
        "expires_at": now + float(tok.get("expires_in") or 3600),
        "scope": tok.get("scope", SCOPE),
        "created_at": now,
        "last_refresh_at": now,
        "refresh_count": 0,
    }
    store.save(record)
    return record
