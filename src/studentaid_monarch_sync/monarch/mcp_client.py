"""
Monarch client backed by Monarch's official MCP endpoint (OAuth), exposing the same methods as `client.MonarchClient`
so the sync logic does not change.

Sign convention notes (the MCP tools differ from the legacy GraphQL client):
- MCP reports/accepts liability balances as NEGATIVE numbers (e.g. -2780.35 owed).
- The legacy client reported `displayBalance` as a POSITIVE amount owed for loans, and the sync's heuristics were written
  against that. `list_accounts()` therefore normalizes loan-like accounts to `displayBalance = abs(balance)` and keeps the
  signed value under `currentBalance`.
- Payment transactions on a loan account are positive amounts (inflow), same as before.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests

from ..util.money import cents_to_money_str
from .client import _cents_to_dollars, _dollars_to_cents, _txn_merchant_name
from .oauth import (
    RESOURCE_URL,
    USER_AGENT,
    MonarchTransientAuthError,
    OAuthStore,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
TOOL_INTENT = "debt_management"
# Matched as substrings of the (lower-cased) account type/subtype label, so "Student", "Student Loans", "loan",
# "Credit Card", "Mortgage" ... all count. Unknown labels are resolved through GetAccountDetails when the balance is 0.
_LIABILITY_TOKENS = ("student", "loan", "mortgage", "credit", "debt")
_MAX_PAGE = 100
_MAX_PAGE_WITH_DETAILS = 20


class McpToolError(RuntimeError):
    """A Monarch MCP tool call failed (tool-level error or JSON-RPC error)."""


class McpTransientError(RuntimeError):
    """Network error / 429 / 5xx from the MCP endpoint. Safe to retry reads."""


# ---------------------------------------------------------------------------------------------------------------------
# Transport (blocking; called via asyncio.to_thread)
# ---------------------------------------------------------------------------------------------------------------------


def _parse_sse(text: str) -> List[Dict[str, Any]]:
    msgs: List[Dict[str, Any]] = []
    data_lines: List[str] = []

    def flush() -> None:
        if not data_lines:
            return
        try:
            obj = json.loads("\n".join(data_lines))
            if isinstance(obj, dict):
                msgs.append(obj)
        except ValueError:
            pass
        data_lines.clear()

    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            flush()
    flush()
    return msgs


def _decode_tool_result(result: Dict[str, Any]) -> Any:
    texts = [c.get("text", "") for c in (result.get("content") or []) if isinstance(c, dict) and c.get("type", "text") == "text"]
    text = "\n".join(t for t in texts if t)
    if result.get("isError"):
        raise McpToolError(text or "Monarch tool reported an error")

    payload: Any = result.get("structuredContent")
    if payload is None:
        if not text:
            return None
        try:
            payload = json.loads(text)
        except ValueError:
            if text.lstrip().upper().startswith("ERROR"):
                raise McpToolError(text)
            return text

    # Some servers wrap the real payload as {"result": "<json string>"}.
    if isinstance(payload, dict) and set(payload.keys()) == {"result"} and isinstance(payload["result"], str):
        inner = payload["result"]
        try:
            payload = json.loads(inner)
        except ValueError:
            if inner.lstrip().upper().startswith("ERROR"):
                raise McpToolError(inner)
            return inner
    if isinstance(payload, str) and payload.lstrip().upper().startswith("ERROR"):
        raise McpToolError(payload)
    return payload


class McpTransport:
    def __init__(
        self,
        store: OAuthStore,
        *,
        url: str = RESOURCE_URL,
        http: Optional[Any] = None,
        sleep: Any = time.sleep,
    ) -> None:
        self._store = store
        self._url = url
        self._http = http or requests
        self._sleep = sleep
        self._session_id: Optional[str] = None
        self._ready = False
        self._rpc_id = 0

    # -- low level -------------------------------------------------------------------------------------------------

    def _headers(self, token: str, *, with_session: bool) -> Dict[str, str]:
        h = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if with_session:
            h["MCP-Protocol-Version"] = PROTOCOL_VERSION
            if self._session_id:
                h["Mcp-Session-Id"] = self._session_id
        return h

    def _post(self, payload: Dict[str, Any], *, with_session: bool = True) -> Any:
        """POST once, transparently handling an expired access token (401) and an unknown session (404)."""
        force_refresh = False
        did_refresh = False
        reinitialized = False
        for _ in range(4):
            token = self._store.get_access_token(force_refresh=force_refresh)
            if force_refresh:
                did_refresh, force_refresh = True, False
            try:
                resp = self._http.post(
                    self._url, json=payload, headers=self._headers(token, with_session=with_session), timeout=60
                )
            except requests.RequestException as e:
                raise McpTransientError(f"Monarch MCP request failed: {e}") from e

            if resp.status_code == 401:
                if not did_refresh:
                    force_refresh = True  # rejected before processing; safe to retry with a new token
                    continue
                # A just-refreshed token being rejected does not prove the grant is dead (e.g. propagation delay), so
                # do not tell the user to re-authorize; let the caller's retry/backoff handle it.
                raise McpTransientError("Monarch MCP rejected a freshly refreshed access token (HTTP 401)")
            if resp.status_code == 404 and with_session and self._session_id and not reinitialized:
                self._ready = False
                self._session_id = None
                self._initialize()
                reinitialized = True
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                raise McpTransientError(f"Monarch MCP returned HTTP {resp.status_code}")
            return resp
        raise McpTransientError("Monarch MCP request kept failing during auth/session recovery")

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None, *, with_session: bool = True) -> Dict[str, Any]:
        self._rpc_id += 1
        rid = self._rpc_id
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        resp = self._post(payload, with_session=with_session)
        if resp.status_code >= 400:
            raise McpToolError(f"Monarch MCP HTTP {resp.status_code}: {(getattr(resp, 'text', '') or '')[:200]}")

        ctype = (resp.headers.get("Content-Type") or resp.headers.get("content-type") or "").lower()
        if method == "initialize":
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                self._session_id = sid
        if "text/event-stream" in ctype:
            msgs = _parse_sse(resp.text)
        else:
            try:
                body = resp.json()
            except ValueError as e:
                raise McpToolError(f"Monarch MCP returned non-JSON for {method}") from e
            msgs = body if isinstance(body, list) else [body]

        chosen = next((m for m in msgs if m.get("id") == rid), None) or (msgs[-1] if msgs else None)
        if not chosen:
            raise McpToolError(f"Monarch MCP returned no response for {method}")
        if "error" in chosen:
            err = chosen["error"] or {}
            raise McpToolError(f"Monarch MCP {method} error: {err.get('message') or err}")
        return chosen.get("result") or {}

    def _initialize(self) -> None:
        self._rpc(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "studentaid-monarch-sync", "version": "1"}},
            with_session=False,
        )
        # Notification: no response body expected.
        token = self._store.get_access_token()
        try:
            self._http.post(
                self._url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=self._headers(token, with_session=True),
                timeout=30,
            )
        except requests.RequestException:
            logger.debug("initialized notification failed", exc_info=True)
        self._ready = True

    # -- public ----------------------------------------------------------------------------------------------------

    def ensure_ready(self) -> None:
        if not self._ready:
            self._initialize()

    def call_tool(self, name: str, arguments: Dict[str, Any], *, retry: bool = True) -> Any:
        attempts = 3 if retry else 1
        delay = 0.5
        for attempt in range(1, attempts + 1):
            try:
                self.ensure_ready()
                result = self._rpc("tools/call", {"name": name, "arguments": arguments})
                return _decode_tool_result(result)
            except (McpTransientError, MonarchTransientAuthError) as e:
                if attempt >= attempts:
                    raise
                logger.warning("Monarch %s failed (attempt %d/%d); retrying in %.1fs. (%s)", name, attempt, attempts, delay, e)
                self._sleep(delay)
                delay = min(delay * 2, 4.0)
        raise AssertionError("unreachable")


# ---------------------------------------------------------------------------------------------------------------------
# Client (same surface as client.MonarchClient)
# ---------------------------------------------------------------------------------------------------------------------


def _is_liability_type(type_name: object) -> bool:
    label = str(type_name or "").strip().lower()
    return any(tok in label for tok in _LIABILITY_TOKENS)


def _parse_amount(value: Any) -> float:
    """MCP amounts are numbers today; tolerate formatted strings such as "$31.20", "-$1,234.50" or "($5.00)"."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("$", "").replace(",", "").replace(" ", "")
    try:
        n = float(s)
    except ValueError as e:
        raise McpToolError(f"Unparseable Monarch amount: {value!r}") from e
    return -abs(n) if neg else n


class McpMonarchClient:
    def __init__(self, *, oauth_file: str, http: Optional[Any] = None, sleep: Any = time.sleep) -> None:
        self._store = OAuthStore(oauth_file, http=http)
        self._transport = McpTransport(self._store, http=http, sleep=sleep)
        self._accounts_cache: Optional[List[Dict[str, Any]]] = None
        self._categories_cache: Optional[List[Dict[str, Any]]] = None
        self._merchant_ids: Dict[str, str] = {}
        self._transactions_cache: dict[tuple[str, str, str, int, int, str], List[Dict[str, Any]]] = {}

    # -- plumbing --------------------------------------------------------------------------------------------------

    async def _call(self, tool: str, args: Optional[Dict[str, Any]] = None, *, retry: bool = True) -> Any:
        arguments = {"intent": TOOL_INTENT, **(args or {})}
        return await asyncio.to_thread(self._transport.call_tool, tool, arguments, retry=retry)

    def _invalidate_transactions_cache(self, *, account_id: str = "") -> None:
        if not account_id:
            self._transactions_cache.clear()
            return
        for k in [k for k in self._transactions_cache if k and k[0] == account_id]:
            self._transactions_cache.pop(k, None)

    async def login(self) -> None:
        """Obtain a valid access token (refreshing + persisting the rotated refresh token) and open the MCP session."""
        info = self._store.describe()
        await asyncio.to_thread(self._store.get_access_token)
        await asyncio.to_thread(self._transport.ensure_ready)
        logger.info(
            "Monarch OAuth OK (grant_age_days=%s, refreshes=%s, days_since_last_refresh=%s)",
            info.get("grant_age_days"),
            info.get("refresh_count"),
            info.get("since_last_refresh_days"),
        )

    # -- accounts --------------------------------------------------------------------------------------------------

    @staticmethod
    def _normalize_account(a: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(a)
        balance = float(a.get("balance") or 0)
        raw_type = a.get("type")
        label = str(raw_type.get("name") or "") if isinstance(raw_type, dict) else str(raw_type or "")
        out["displayName"] = a.get("name") or ""
        out["isManual"] = bool(a.get("is_manual"))
        out["currentBalance"] = balance
        out["typeName"] = label
        # The legacy GraphQL client exposed `type` as {"name": ...}; cli.py (list-monarch-accounts) relies on that shape.
        out["type"] = {"name": label, "display": label}
        out["displayBalance"] = abs(balance) if _is_liability_type(label) else balance
        return out

    async def list_accounts(self) -> List[Dict[str, Any]]:
        if self._accounts_cache is None:
            resp = await self._call("GetAccounts")
            raw = (resp or {}).get("accounts") if isinstance(resp, dict) else None
            if raw is None:
                raise McpToolError(f"Unexpected GetAccounts response: {str(resp)[:200]}")
            self._accounts_cache = [self._normalize_account(a) for a in raw]
        return [dict(a) for a in self._accounts_cache]

    async def resolve_account_id(self, *, account_id: str, account_name: str) -> str:
        if account_id:
            return account_id
        if not account_name:
            raise ValueError("Either monarch_account_id or monarch_account_name must be set")
        accounts = await self.list_accounts()
        matches = [a for a in accounts if (a.get("displayName") or "").strip().lower() == account_name.strip().lower()]
        if not matches:
            raise ValueError(f"Could not find Monarch account named '{account_name}'")
        if len(matches) > 1:
            raise ValueError(f"Multiple Monarch accounts matched name '{account_name}'; use account_id instead")
        return str(matches[0]["id"])

    async def get_account_display_balance(self, account_id: str) -> float:
        for a in await self.list_accounts():
            if str(a.get("id")) == str(account_id):
                return float(a.get("displayBalance") or 0)
        raise ValueError(f"Account id not found: {account_id}")

    async def _account_is_liability(self, account_id: str) -> bool:
        for a in await self.list_accounts():
            if str(a.get("id")) == str(account_id):
                balance = float(a.get("currentBalance") or 0)
                if _is_liability_type(a.get("typeName")) or balance < 0:
                    return True
                if balance != 0:
                    return False  # positive balance on an unfamiliar type: an asset
                break  # balance 0: the sign tells us nothing, so ask for the account's real type
        details = await self._call("GetAccountDetails", {"account_id": str(account_id)}) or {}
        label = f"{details.get('type') or ''} {details.get('subtype') or ''}"
        return _is_liability_type(label) or float(str(details.get("current_balance") or 0)) < 0

    async def _current_balance(self, account_id: str) -> float:
        details = await self._call("GetAccountDetails", {"account_id": str(account_id)})
        return float(str((details or {}).get("current_balance")))

    async def update_account_balance(self, *, account_id: str, balance_cents: int) -> None:
        # The sync passes the amount owed (positive, or negative if it mirrored a negative display balance).
        # MCP wants liabilities as negative numbers, so normalize the sign here in one place.
        if await self._account_is_liability(account_id):
            signed = -_cents_to_dollars(abs(int(balance_cents)))
        else:
            signed = _cents_to_dollars(int(balance_cents))
        logger.info("Updating Monarch account %s balance -> %s", account_id, cents_to_money_str(abs(int(balance_cents))))
        await self._write_balance(account_id, signed)
        self._accounts_cache = None

    async def _write_balance(self, account_id: str, signed_balance: float) -> None:
        await self._call(
            "UpdateAccountBalanceHistory",
            {"account_id": str(account_id), "balances": json.dumps([{"date": date.today().isoformat(), "balance": signed_balance}])},
        )
        # Verify: a silent no-op here would make the sync "succeed" with stale balances.
        got = await self._current_balance(account_id)
        if abs(got - signed_balance) > 0.005:
            raise RuntimeError(
                f"Monarch balance write did not apply for account {account_id}: wrote {signed_balance} dated "
                f"{date.today().isoformat()} (container clock; set TZ in the environment if this is not your local date) "
                f"but the account reads {got}"
            )

    async def create_student_loan_manual_account(
        self, *, account_name: str, include_in_net_worth: bool = True, starting_balance_cents: int = 0
    ) -> str:
        resp = await self._call(
            "CreateManualAccount",
            {
                "name": str(account_name),
                "account_type": "loan",
                "subtype": "student",
                "initial_balance": abs(_cents_to_dollars(starting_balance_cents)),
                "include_in_net_worth": bool(include_in_net_worth),
            },
            retry=False,
        )
        acct_id = _first_id(resp, ("account_id", "id"), nested=("account",))
        if not acct_id:
            raise RuntimeError(f"Monarch CreateManualAccount returned no account id: {str(resp)[:200]}")
        self._accounts_cache = None
        return acct_id

    # -- categories / merchants ------------------------------------------------------------------------------------

    async def list_categories(self) -> List[Dict[str, Any]]:
        if self._categories_cache is None:
            resp = await self._call("GetCategories")
            cats: List[Dict[str, Any]] = []
            for g in (resp or {}).get("category_groups") or []:
                for c in g.get("categories") or []:
                    cats.append({**c, "group": g.get("name"), "group_id": g.get("id"), "group_type": g.get("type")})
            if not cats:
                raise McpToolError("GetCategories returned no categories")
            self._categories_cache = cats
        return [dict(c) for c in self._categories_cache]

    async def get_category_id_by_name(self, name: str) -> str:
        cats = await self.list_categories()
        matches = [c for c in cats if (c.get("name") or "").strip().lower() == name.strip().lower()]
        if len(matches) > 1:
            enabled = [c for c in matches if not c.get("is_disabled")]
            if len(enabled) == 1:
                matches = enabled
        if not matches:
            raise ValueError(f"Could not find Monarch category named '{name}'")
        if len(matches) > 1:
            raise ValueError(f"Multiple categories matched '{name}'; cannot disambiguate")
        return str(matches[0]["id"])

    async def _merchant_id(self, name: str) -> str:
        key = name.strip().lower()
        if key not in self._merchant_ids:
            resp = await self._call("CreateMerchant", {"name": name}, retry=False)  # returns the existing id for an exact name
            mid = _first_id(resp, ("merchant_id", "id"), nested=("merchant",))
            if not mid:
                raise RuntimeError(f"Monarch CreateMerchant returned no merchant id: {str(resp)[:200]}")
            self._merchant_ids[key] = mid
        return self._merchant_ids[key]

    # -- transactions ----------------------------------------------------------------------------------------------

    @staticmethod
    def _normalize_transaction(t: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(t)
        merchant = t.get("merchant")
        if isinstance(merchant, dict):
            name, mid = merchant.get("name") or "", merchant.get("id") or t.get("merchant_id")
        else:
            name, mid = merchant or t.get("merchant_name") or "", t.get("merchant_id")
        out["merchant"] = {"name": str(name), "id": mid}
        out["amount"] = _parse_amount(t.get("amount"))
        out.setdefault("plaidName", t.get("cleansed_description") or "")
        return out

    async def list_transactions(
        self,
        *,
        account_id: str,
        start_date_iso: str = "",
        end_date_iso: str = "",
        limit: int = 100,
        offset: int = 0,
        search: str = "",
    ) -> List[Dict[str, Any]]:
        cache_key = (account_id, start_date_iso or "", end_date_iso or "", int(limit), int(offset), search or "")
        if cache_key in self._transactions_cache:
            return [dict(t) for t in self._transactions_cache[cache_key]]

        want_details = bool(search)
        page_cap = _MAX_PAGE_WITH_DETAILS if want_details else _MAX_PAGE
        start = start_date_iso or "2000-01-01"
        end = end_date_iso or (date.today() + timedelta(days=366)).isoformat()
        needle = (search or "").strip().lower()

        out: List[Dict[str, Any]] = []
        cur = int(offset)
        while len(out) < limit:
            page = min(page_cap, int(limit) - len(out))
            resp = await self._call(
                "GetTransactions",
                {
                    "start_date": start,
                    "end_date": end,
                    "filters": json.dumps({"transaction_type": "All", "account_ids": [str(account_id)]}),
                    "limit": page,
                    "offset": cur,
                    "include_details": want_details,
                },
            )
            txns = (resp or {}).get("transactions") or []
            for t in txns:
                n = self._normalize_transaction(t)
                if needle:
                    hay = " ".join(str(n.get(k) or "") for k in ("notes", "plaidName", "merchant_name")) + " " + str((n.get("merchant") or {}).get("name") or "")
                    if needle not in hay.lower():
                        continue
                out.append(n)
            nxt = (resp or {}).get("next_offset")
            if len(txns) < page or nxt is None or int(nxt) <= cur:
                break  # last page, or a server that fails to advance (never loop forever)
            cur = int(nxt)

        out = out[: int(limit)]
        self._transactions_cache[cache_key] = out
        return [dict(t) for t in out]

    async def get_most_recent_transaction(self, *, account_id: str) -> Optional[Dict[str, Any]]:
        txns = await self.list_transactions(account_id=account_id, limit=1, offset=0)
        return txns[0] if txns else None

    async def find_duplicate_transaction(
        self,
        *,
        account_id: str,
        posted_date_iso: str,
        amount_cents: int,
        merchant_name: str,
        date_window_days: int = 0,
        max_pages: int = 5,
        search: str = "",
        loose_match: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Strict by default (date + amount + merchant). With ``loose_match`` a date + amount match with a different
        merchant is returned only if no strict match exists (mirrors `MonarchClient.find_duplicate_transaction`).
        """
        start_iso = (date.fromisoformat(posted_date_iso) - timedelta(days=date_window_days)).isoformat()
        end_iso = (date.fromisoformat(posted_date_iso) + timedelta(days=date_window_days)).isoformat()
        want_merchant = (merchant_name or "").strip().lower()
        page_size = _MAX_PAGE
        loose_candidate: Optional[Dict[str, Any]] = None
        for page in range(max(1, int(max_pages or 0))):
            txns = await self.list_transactions(
                account_id=account_id,
                start_date_iso=start_iso,
                end_date_iso=end_iso,
                limit=page_size,
                offset=page * page_size,
                search=(search or "").strip(),
            )
            for t in txns:
                if (t.get("date") or "") != posted_date_iso:
                    continue
                if _dollars_to_cents(t.get("amount")) != int(amount_cents):
                    continue
                if _txn_merchant_name(t).strip().lower() == want_merchant:
                    return t
                if loose_match and loose_candidate is None:
                    loose_candidate = t
            if len(txns) < page_size:
                break
        if loose_candidate is not None:
            logger.info(
                "Duplicate guard: no strict date+amount+merchant match; using LOOSE date+amount match "
                "txn id=%s (merchant differs: got %r want %r)",
                loose_candidate.get("id") or "",
                _txn_merchant_name(loose_candidate),
                merchant_name,
            )
            return loose_candidate
        return None

    async def create_payment_transaction(
        self,
        *,
        account_id: str,
        posted_date_iso: str,
        amount_cents: int,
        merchant_name: str,
        category_id: str,
        memo: str,
        update_balance: bool = False,
    ) -> str:
        amt = _cents_to_dollars(amount_cents)
        logger.info(
            "Creating Monarch payment txn account=%s date=%s amount=%s",
            account_id,
            posted_date_iso,
            cents_to_money_str(amount_cents),
        )
        # Monarch auto-adjusts a manual account's balance when a transaction is created. The sync sets the authoritative
        # balance separately (update_balance=False), so remember it and restore it afterwards.
        balance_before: Optional[float] = None
        if not update_balance:
            balance_before = await self._current_balance(account_id)

        try:
            merchant_id = await self._merchant_id(merchant_name)
            resp = await self._call(
                "CreateTransaction",
                {
                    "account_id": str(account_id),
                    "date": posted_date_iso,
                    "amount": amt,
                    "merchant_id": merchant_id,
                    "category_id": str(category_id),
                    "notes": memo,
                },
                retry=False,
            )
            txn_id = _first_id(resp, ("transaction_id", "id"), nested=("transaction",))
        except Exception as e:
            logger.warning(
                "Monarch CreateTransaction failed; checking for an already-created txn (date+amount+merchant) before raising. (%s)", e
            )
            try:
                self._invalidate_transactions_cache(account_id=account_id)
                dup = await self.find_duplicate_transaction(
                    account_id=account_id,
                    posted_date_iso=posted_date_iso,
                    amount_cents=amount_cents,
                    merchant_name=merchant_name,
                    date_window_days=0,
                )
                if dup:
                    await self._restore_balance(account_id, balance_before)
                    return str(dup.get("id") or "")
            except Exception:
                logger.debug("Failed to confirm txn existence after CreateTransaction error.", exc_info=True)
            raise

        self._invalidate_transactions_cache(account_id=account_id)
        await self._restore_balance(account_id, balance_before)
        if not txn_id:
            dup = await self.find_duplicate_transaction(
                account_id=account_id,
                posted_date_iso=posted_date_iso,
                amount_cents=amount_cents,
                merchant_name=merchant_name,
                date_window_days=0,
            )
            txn_id = str((dup or {}).get("id") or "")
        return txn_id

    async def _restore_balance(self, account_id: str, balance_before: Optional[float]) -> None:
        if balance_before is None:
            return
        now = await self._current_balance(account_id)
        if abs(now - balance_before) > 0.005:
            logger.info(
                "Monarch adjusted account %s balance on transaction create (%s -> %s); restoring %s",
                account_id,
                now,
                balance_before,
                balance_before,
            )
            await self._write_balance(account_id, balance_before)
            self._accounts_cache = None


def _first_id(resp: Any, keys: Tuple[str, ...], *, nested: Tuple[str, ...] = ()) -> str:
    if isinstance(resp, dict):
        for k in keys:
            v = resp.get(k)
            if v not in (None, ""):
                return str(v)
        for n in nested:
            sub = resp.get(n)
            if isinstance(sub, dict):
                got = _first_id(sub, keys)
                if got:
                    return got
    return ""
