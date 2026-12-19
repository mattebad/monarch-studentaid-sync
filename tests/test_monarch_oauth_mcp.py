from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

import pytest

from studentaid_monarch_sync.monarch import oauth
from studentaid_monarch_sync.monarch.mcp_client import (
    McpMonarchClient,
    McpToolError,
    McpTransientError,
    McpTransport,
    _parse_amount,
)
from studentaid_monarch_sync.monarch.oauth import MonarchAuthError, MonarchTransientAuthError, OAuthStore


class FakeResp:
    def __init__(self, status: int = 200, body: Any = None, headers: Optional[Dict[str, str]] = None, text: str = "") -> None:
        self.status_code = status
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}
        self.text = text or (json.dumps(body) if body is not None else "")

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeMonarch:
    """Stands in for `requests`: a token endpoint plus a tiny MCP server with loan accounts."""

    def __init__(self) -> None:
        self.refresh_calls: List[str] = []
        self.token_counter = 0
        self.valid_access = "access-0"
        self.valid_refresh = "refresh-0"
        self.token_status = 200
        self.token_error: Dict[str, Any] = {"error": "invalid_grant"}
        self.tool_calls: List[tuple[str, Dict[str, Any]]] = []
        self.session_id = "sess-1"
        self.reject_next_mcp_with: Optional[int] = None
        self.sse = False
        self.auto_adjust_balance_on_create = True
        self.balances: Dict[str, float] = {"A1": -100.0, "A2": 250.0, "A3": 0.0}
        self.always_401 = False
        self.envelope = "text"  # text | structured | wrapped
        self.transactions: List[Dict[str, Any]] = []

    # requests-like
    def post(self, url: str, json: Any = None, data: Any = None, headers: Any = None, timeout: Any = None) -> FakeResp:
        if url == oauth.TOKEN_URL:
            return self._token(data)
        if url == oauth.RESOURCE_URL:
            return self._mcp(json, headers or {})
        raise AssertionError(f"unexpected url {url}")

    def _token(self, data: Dict[str, str]) -> FakeResp:
        assert data["grant_type"] == "refresh_token"
        self.refresh_calls.append(data["refresh_token"])
        if self.token_status != 200:
            return FakeResp(self.token_status, self.token_error)
        if data["refresh_token"] != self.valid_refresh:
            return FakeResp(400, {"error": "invalid_grant"})
        self.token_counter += 1
        self.valid_access = f"access-{self.token_counter}"
        self.valid_refresh = f"refresh-{self.token_counter}"
        return FakeResp(200, {"access_token": self.valid_access, "refresh_token": self.valid_refresh, "expires_in": 3600, "token_type": "Bearer"})

    def _mcp(self, payload: Dict[str, Any], headers: Dict[str, str]) -> FakeResp:
        if self.always_401:
            return FakeResp(401, None, text="unauthorized")
        if self.reject_next_mcp_with:
            code, self.reject_next_mcp_with = self.reject_next_mcp_with, None
            return FakeResp(code, None, text="nope")
        if headers.get("Authorization") != f"Bearer {self.valid_access}":
            return FakeResp(401, None, text="unauthorized")
        method = payload.get("method")
        if method == "initialize":
            return FakeResp(200, {"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-06-18"}}, headers={"Content-Type": "application/json", "Mcp-Session-Id": self.session_id})
        if method == "notifications/initialized":
            return FakeResp(202, None)
        if method == "tools/call":
            name = payload["params"]["name"]
            args = payload["params"]["arguments"]
            self.tool_calls.append((name, args))
            result = self._tool(name, args)
            body = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
            if self.sse:
                return FakeResp(200, None, headers={"Content-Type": "text/event-stream"}, text=f"event: message\ndata: {json_dumps(body)}\n\n")
            return FakeResp(200, body)
        raise AssertionError(method)

    def _tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        def ok(obj: Any) -> Dict[str, Any]:
            if self.envelope == "structured":
                return {"content": [], "structuredContent": obj, "isError": False}
            if self.envelope == "wrapped":
                return {"content": [{"type": "text", "text": json_dumps({"result": json_dumps(obj)})}], "isError": False}
            return {"content": [{"type": "text", "text": json_dumps(obj)}], "isError": False}

        if name == "GetAccounts":
            return ok(
                {
                    "accounts": [
                        {"id": "A1", "name": "Federal-AA", "type": "Student", "balance": self.balances["A1"], "is_manual": True},
                        {"id": "A2", "name": "Savings", "type": "Savings", "balance": self.balances["A2"], "is_manual": False},
                        {"id": "A3", "name": "New loan", "type": "Obligation", "balance": self.balances["A3"], "is_manual": True},
                    ]
                }
            )
        if name == "GetAccountDetails":
            kind = {"A3": ("loan", "student")}.get(args["account_id"], ("depository", "checking"))
            return ok({"account_id": args["account_id"], "type": kind[0], "subtype": kind[1], "current_balance": str(self.balances[args["account_id"]])})
        if name == "GetCategories":
            return ok({"category_groups": [{"id": "g", "name": "Transfers", "type": "transfer", "categories": [{"id": "C1", "name": "Transfer", "is_disabled": False}]}]})
        if name == "CreateMerchant":
            return ok({"merchant_id": "M1", "name": args["name"]})
        if name == "UpdateAccountBalanceHistory":
            self.balances[args["account_id"]] = json.loads(args["balances"])[-1]["balance"]
            return ok({"ok": True})
        if name == "CreateTransaction":
            if self.auto_adjust_balance_on_create:
                self.balances[args["account_id"]] += args["amount"]
            self.transactions.append(
                {"id": f"T{len(self.transactions) + 1}", "date": args["date"], "amount": args["amount"], "merchant": "US Department of Education",
                 "merchant_id": args["merchant_id"], "account_id": args["account_id"], "notes": args.get("notes", "")}
            )
            return ok({"transaction_id": self.transactions[-1]["id"]})
        if name == "GetTransactions":
            flt = json.loads(args["filters"])
            rows = [t for t in self.transactions if t["account_id"] in flt["account_ids"] and args["start_date"] <= t["date"] <= args["end_date"]]
            page = rows[args["offset"] : args["offset"] + args["limit"]]
            nxt = args["offset"] + len(page) if args["offset"] + len(page) < len(rows) else None
            return ok({"transactions": page, "next_offset": nxt})
        if name == "Boom":
            return {"content": [{"type": "text", "text": "ERROR: nope"}], "isError": True}
        raise AssertionError(name)


def json_dumps(o: Any) -> str:
    return json.dumps(o)


def make_store(tmp_path, fake: FakeMonarch, *, expires_in: float = 3600, now: float = 1_000_000.0) -> OAuthStore:
    store = OAuthStore(tmp_path / "oauth.json", http=fake, now=lambda: now)
    store.save(
        {
            "client_id": "cid",
            "access_token": fake.valid_access,
            "refresh_token": fake.valid_refresh,
            "expires_at": now + expires_in,
            "created_at": now - 86400 * 10,
            "last_refresh_at": now - 3600,
            "refresh_count": 0,
        }
    )
    return store


# ---- token store ---------------------------------------------------------------------------------------------------


def test_fresh_token_is_not_refreshed(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake)
    assert store.get_access_token() == "access-0"
    assert fake.refresh_calls == []


def test_expired_token_refreshes_and_persists_rotated_refresh_token(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)  # inside the skew window
    assert store.get_access_token() == "access-1"
    saved = store.load()
    assert saved["refresh_token"] == "refresh-1"  # rotated token was written to disk
    assert saved["refresh_count"] == 1
    assert fake.refresh_calls == ["refresh-0"]
    # A second store instance (next run) continues the chain from disk.
    fake2_store = OAuthStore(tmp_path / "oauth.json", http=fake, now=lambda: 1_000_000.0 + 7200)
    assert fake2_store.get_access_token() == "access-2"
    assert fake.refresh_calls == ["refresh-0", "refresh-1"]


def test_rejected_refresh_token_requires_rebootstrap_and_keeps_file(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)
    fake.token_status = 400
    with pytest.raises(MonarchAuthError, match="bootstrap-monarch-oauth"):
        store.get_access_token()
    assert store.load()["refresh_token"] == "refresh-0"


def test_server_error_is_transient_and_does_not_touch_store(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)
    fake.token_status = 503
    with pytest.raises(MonarchTransientAuthError):
        store.get_access_token()
    assert store.load()["refresh_token"] == "refresh-0"


def test_missing_file_is_auth_error(tmp_path):
    store = OAuthStore(tmp_path / "missing.json", http=FakeMonarch())
    with pytest.raises(MonarchAuthError, match="bootstrap-monarch-oauth"):
        store.get_access_token()


def test_atomic_save_leaves_no_temp_files(tmp_path):
    store = OAuthStore(tmp_path / "oauth.json")
    store.save({"a": 1})
    assert [p.name for p in tmp_path.iterdir()] == ["oauth.json"]


# ---- transport -----------------------------------------------------------------------------------------------------


def test_transport_recovers_from_401_by_refreshing(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake)  # looks fresh locally...
    fake.valid_access = "server-rotated"  # ...but the server no longer accepts it
    t = McpTransport(store, http=fake, sleep=lambda _s: None)
    out = t.call_tool("GetCategories", {"intent": "debt_management"})
    assert out["category_groups"][0]["categories"][0]["name"] == "Transfer"
    assert len(fake.refresh_calls) == 1


def test_transport_parses_sse_and_unwraps_result_envelope(tmp_path):
    fake = FakeMonarch()
    fake.sse = True
    t = McpTransport(make_store(tmp_path, fake), http=fake)
    assert t.call_tool("GetCategories", {})["category_groups"]


def test_transport_surfaces_tool_errors(tmp_path):
    fake = FakeMonarch()
    t = McpTransport(make_store(tmp_path, fake), http=fake)
    with pytest.raises(McpToolError, match="nope"):
        t.call_tool("Boom", {})


def test_transport_retries_transient_failures_for_reads_only(tmp_path):
    fake = FakeMonarch()
    t = McpTransport(make_store(tmp_path, fake), http=fake, sleep=lambda _s: None)
    t.ensure_ready()
    fake.reject_next_mcp_with = 503
    assert t.call_tool("GetCategories", {}, retry=True)["category_groups"]

    fake.reject_next_mcp_with = 503
    with pytest.raises(McpTransientError):
        t.call_tool("GetCategories", {}, retry=False)


# ---- client --------------------------------------------------------------------------------------------------------


def make_client(tmp_path, fake: FakeMonarch) -> McpMonarchClient:
    make_store(tmp_path, fake)
    return McpMonarchClient(oauth_file=str(tmp_path / "oauth.json"), http=fake, sleep=lambda _s: None)


def test_accounts_are_normalized_to_legacy_shape(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        accts = await c.list_accounts()
        by_name = {a["displayName"]: a for a in accts}
        assert by_name["Federal-AA"]["displayBalance"] == 100.0  # legacy: positive amount owed
        assert by_name["Federal-AA"]["currentBalance"] == -100.0
        assert by_name["Federal-AA"]["isManual"] is True
        assert by_name["Savings"]["displayBalance"] == 250.0
        assert await c.resolve_account_id(account_id="", account_name="federal-aa") == "A1"
        assert await c.get_category_id_by_name("Transfer") == "C1"

    asyncio.run(go())


@pytest.mark.parametrize("cents", [123456, -123456])
def test_loan_balance_is_written_as_negative_amount_owed(tmp_path, cents):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        await c.update_account_balance(account_id="A1", balance_cents=cents)

    asyncio.run(go())
    assert fake.balances["A1"] == -1234.56


def test_asset_balance_keeps_its_sign(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        await c.update_account_balance(account_id="A2", balance_cents=50000)

    asyncio.run(go())
    assert fake.balances["A2"] == 500.0


def test_unapplied_balance_write_fails_loudly(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)
    real = fake._tool

    def noop_write(name, args):
        if name == "UpdateAccountBalanceHistory":
            return {"content": [{"type": "text", "text": "{}"}], "isError": False}
        return real(name, args)

    fake._tool = noop_write  # type: ignore[method-assign]

    async def go():
        await c.login()
        await c.update_account_balance(account_id="A1", balance_cents=999)

    with pytest.raises(RuntimeError, match="did not apply"):
        asyncio.run(go())


def test_payment_creation_restores_the_balance_monarch_auto_adjusts(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go() -> str:
        await c.login()
        await c.update_account_balance(account_id="A1", balance_cents=100_00)  # target: owe $100.00 -> -100.0
        return await c.create_payment_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education",
            category_id="C1", memo="Ref=ABC", update_balance=False,
        )

    txn_id = asyncio.run(go())
    assert txn_id == "T1"
    assert fake.balances["A1"] == -100.0  # not -68.80
    created = [a for n, a in fake.tool_calls if n == "CreateTransaction"][0]
    assert created["amount"] == 31.2 and created["merchant_id"] == "M1" and created["category_id"] == "C1"


def test_loose_duplicate_match_only_when_enabled(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        await c.create_payment_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education",
            category_id="C1", memo="", update_balance=False,
        )
        kw = dict(account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="Student Loan Payment")
        assert await c.find_duplicate_transaction(**kw) is None
        assert (await c.find_duplicate_transaction(**kw, loose_match=True))["id"] == "T1"

    asyncio.run(go())


def test_duplicate_guard_finds_existing_transaction_and_search_filters_notes(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        await c.create_payment_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education",
            category_id="C1", memo="Ref=ABC", update_balance=False,
        )
        dup = await c.find_duplicate_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education"
        )
        assert dup and dup["id"] == "T1"
        assert await c.find_duplicate_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=99_00, merchant_name="US Department of Education"
        ) is None
        assert await c.find_duplicate_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education", search="Ref=ABC"
        )
        assert await c.find_duplicate_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education", search="Ref=ZZZ"
        ) is None
        recent = await c.get_most_recent_transaction(account_id="A1")
        assert recent and recent["merchant"]["name"] == "US Department of Education"

    asyncio.run(go())


# ---- review follow-ups ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status,body", [(403, {"error": "access_denied"}), (408, {}), (400, {"error": "temporarily_unavailable"}), (404, {})])
def test_non_grant_errors_are_transient_not_revoked(tmp_path, status, body):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)
    fake.token_status, fake.token_error = status, body
    with pytest.raises(MonarchTransientAuthError):
        store.get_access_token()
    assert store.load()["refresh_token"] == "refresh-0"


def test_unparseable_token_response_is_transient(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)
    real_post = fake.post
    fake.post = lambda url, **kw: FakeResp(200, None, text="<html>captive portal</html>") if url == oauth.TOKEN_URL else real_post(url, **kw)  # type: ignore[method-assign]
    with pytest.raises(MonarchTransientAuthError):
        store.get_access_token()


def test_failed_save_after_rotation_keeps_the_new_token_via_sidecar(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)
    real_save = store.save
    calls = {"n": 0}

    def flaky_save(data):
        calls["n"] += 1
        if calls["n"] == 1:  # the post-rotation write fails (disk full / locked file)
            raise OSError("disk full")
        return real_save(data)

    store.save = flaky_save  # type: ignore[method-assign]
    assert store.get_access_token() == "access-1"  # the run is not aborted
    assert (tmp_path / "oauth.json.pending").is_file()

    # Next run (fresh process): the sidecar is adopted and promoted, so the chain continues from refresh-1.
    fresh = OAuthStore(tmp_path / "oauth.json", http=fake, now=lambda: 1_000_000.0 + 7200)
    assert fresh.get_access_token() == "access-2"
    assert fake.refresh_calls == ["refresh-0", "refresh-1"]
    assert not (tmp_path / "oauth.json.pending").exists()
    assert fresh.load()["refresh_token"] == "refresh-2"


def test_if_nothing_can_be_written_the_new_token_still_works_for_the_rest_of_the_run(tmp_path):
    fake = FakeMonarch()
    store = make_store(tmp_path, fake, expires_in=10)

    def broken(*_a, **_k):
        raise OSError("read-only filesystem")

    store.save = broken  # type: ignore[method-assign]
    store._write_pending = broken  # type: ignore[method-assign]
    assert store.get_access_token() == "access-1"
    assert store.get_access_token(force_refresh=True) == "access-2"  # used refresh-1, not the dead refresh-0
    assert fake.refresh_calls == ["refresh-0", "refresh-1"]


def test_lock_wait_times_out_even_with_a_frozen_clock(tmp_path):
    store = OAuthStore(tmp_path / "oauth.json", now=lambda: 1_000_000.0)
    (tmp_path / "oauth.json.lock").write_text("held")
    with pytest.raises(MonarchTransientAuthError, match="lock"):
        with store._lock(timeout_s=0.3, stale_s=3600):
            pass


def test_transport_session_404_reinitializes_without_rotating_the_token(tmp_path):
    fake = FakeMonarch()
    t = McpTransport(make_store(tmp_path, fake), http=fake, sleep=lambda _s: None)
    t.ensure_ready()
    fake.reject_next_mcp_with = 404
    assert t.call_tool("GetCategories", {}, retry=False)["category_groups"]
    assert fake.refresh_calls == []


def test_persistent_401_after_refresh_is_transient_not_a_revoked_grant(tmp_path):
    fake = FakeMonarch()
    t = McpTransport(make_store(tmp_path, fake), http=fake, sleep=lambda _s: None)
    fake.always_401 = True
    with pytest.raises(McpTransientError):
        t.call_tool("GetCategories", {}, retry=False)


@pytest.mark.parametrize("envelope", ["wrapped", "structured"])
def test_result_envelopes_are_unwrapped(tmp_path, envelope):
    fake = FakeMonarch()
    fake.envelope = envelope
    t = McpTransport(make_store(tmp_path, fake), http=fake)
    assert t.call_tool("GetCategories", {})["category_groups"][0]["categories"][0]["id"] == "C1"


def test_accounts_keep_the_legacy_type_shape_used_by_list_monarch_accounts(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        for a in await c.list_accounts():
            # exact expression from cli._list_monarch_accounts
            assert isinstance((a.get("type") or {}).get("name"), str)
        by = {a["displayName"]: a for a in await c.list_accounts()}
        assert by["Federal-AA"]["type"]["name"] == "Student" and by["Federal-AA"]["typeName"] == "Student"

    asyncio.run(go())


def test_zero_balance_loan_with_unfamiliar_label_is_still_written_as_a_liability(tmp_path):
    fake = FakeMonarch()
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        await c.update_account_balance(account_id="A3", balance_cents=50_000)
        await c.update_account_balance(account_id="A3", balance_cents=50_000)  # next day's run must not flip it

    asyncio.run(go())
    assert fake.balances["A3"] == -500.0


@pytest.mark.parametrize("raw,expected", [("$31.20", 31.2), ("-$1,234.50", -1234.5), ("($5.00)", -5.0), (12, 12.0), (None, 0.0), ("7", 7.0)])
def test_amount_parsing_is_tolerant(raw, expected):
    assert _parse_amount(raw) == expected
    with pytest.raises(McpToolError):
        _parse_amount("n/a")


def test_duplicate_guard_tolerates_merchant_name_key_and_formatted_amounts(tmp_path):
    fake = FakeMonarch()
    fake.transactions.append(
        {"id": "T9", "date": "2026-11-26", "amount": "$31.20", "merchant_name": "US Department of Education", "account_id": "A1", "notes": ""}
    )
    c = make_client(tmp_path, fake)

    async def go():
        await c.login()
        dup = await c.find_duplicate_transaction(
            account_id="A1", posted_date_iso="2026-11-26", amount_cents=31_20, merchant_name="US Department of Education"
        )
        assert dup and dup["id"] == "T9"

    asyncio.run(go())


def test_paging_stops_when_the_server_does_not_advance(tmp_path):
    c = make_client(tmp_path, FakeMonarch())
    calls = {"n": 0}

    async def stuck(tool, args=None, **_kw):
        calls["n"] += 1
        return {"transactions": [{"id": str(i), "date": "2026-01-01", "amount": 1.0, "merchant": "x"} for i in range(100)], "next_offset": 0}

    c._call = stuck  # type: ignore[method-assign]

    async def go():
        return await c.list_transactions(account_id="A1", limit=500)

    out = asyncio.run(asyncio.wait_for(go(), timeout=5))
    assert len(out) == 100 and calls["n"] == 1
