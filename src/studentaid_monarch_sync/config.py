from __future__ import annotations

import logging
import os
import re
import json
from pathlib import Path
from typing import Literal
from typing import Union
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, model_validator


logger = logging.getLogger(__name__)

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")
_PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9-]+$")
# Loan "group" identifiers are not standardized across servicers. Many use AA/AB/etc,
# but some use numeric/hyphen formats like "1-01".
#
# We intentionally keep this:
# - strict enough to avoid accidental junk tokens from `.env`
# - permissive enough to support common real-world formats
_LOAN_GROUP_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{1,31}$")


def _expand_env_vars(value: object) -> object:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            var = match.group(1)
            return os.getenv(var, "")

        return _ENV_VAR_PATTERN.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env_vars(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env_vars(v) for k, v in value.items()}
    return value


def _derive_provider_from_base_url(base_url: str) -> str:
    parsed = urlparse(base_url)
    host = (parsed.netloc or parsed.path or "").strip().lower()
    if ":" in host:
        host = host.split(":", 1)[0]
    # e.g. "nelnet.studentaid.gov" -> "nelnet"
    if "." in host:
        return host.split(".", 1)[0]
    return host


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return bool(default)
    return raw in {"1", "true", "t", "yes", "y", "on"}


def _deep_merge(base: object, override: object) -> object:
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for k, v in override.items():
            if k in out:
                out[k] = _deep_merge(out[k], v)
            else:
                out[k] = v
        return out
    return override


def _parse_loan_groups_env(value: str) -> list[str]:
    s = (value or "").strip()
    if not s:
        return []

    # Support JSON list syntax for power users: ["AA","AB"]
    if s.startswith("["):
        try:
            data = json.loads(s)
            if isinstance(data, list):
                items = [str(x) for x in data]
            else:
                items = [s]
        except Exception:
            items = [s]
    else:
        # Comma and/or whitespace separated
        items = re.split(r"[,\s]+", s)

    out: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for item in items:
        raw = (item or "").strip()
        if not raw:
            continue
        g = raw.upper()
        if not _LOAN_GROUP_RE.match(g):
            # Keep it permissive but predictable: skip junk tokens rather than crashing.
            invalid.append(raw)
            continue
        if g in seen:
            continue
        out.append(g)
        seen.add(g)

    if invalid:
        logger.warning(
            "Ignoring invalid LOAN_GROUPS tokens: %s (expected group IDs like 'AA' or '1-01' matching %s)",
            ", ".join(invalid),
            _LOAN_GROUP_RE.pattern,
        )
    return out


def _default_config_from_env() -> dict:
    """
    Provide a sensible env-only config so most users only need `.env`.

    This is intentionally redundant with `config.example.yaml`; YAML remains an optional advanced override.
    """
    return {
        "servicer": {
            "provider": os.getenv("SERVICER_PROVIDER", ""),
            "base_url": os.getenv("SERVICER_BASE_URL", ""),
            "username": os.getenv("SERVICER_USERNAME", ""),
            "password": os.getenv("SERVICER_PASSWORD", ""),
            "mfa_method": os.getenv("SERVICER_MFA_METHOD", "email"),
            # New-device identity challenge (account number/SSN + DOB) for servicers like EdFinancial.
            "account_number": os.getenv("SERVICER_ACCOUNT_NUMBER", ""),
            "date_of_birth": os.getenv("SERVICER_DOB", ""),
            "ssn": os.getenv("SERVICER_SSN", ""),
        },
        "gmail_imap": {
            "user": os.getenv("GMAIL_IMAP_USER", ""),
            "app_password": os.getenv("GMAIL_IMAP_APP_PASSWORD", ""),
            "folder": os.getenv("GMAIL_IMAP_FOLDER", "INBOX"),
            "sender_hint": os.getenv("GMAIL_IMAP_SENDER_HINT", ""),
            "subject_hint": os.getenv("GMAIL_IMAP_SUBJECT_HINT", ""),
            "code_regex": os.getenv("GMAIL_IMAP_CODE_REGEX", r"\b(\d{6})\b"),
            "mfa_timeout_seconds": int(os.getenv("GMAIL_IMAP_TIMEOUT_SECONDS", "300")),
        },
        "monarch": {
            "email": os.getenv("MONARCH_EMAIL", ""),
            "password": os.getenv("MONARCH_PASSWORD", ""),
            "cookie_string": os.getenv("MONARCH_COOKIE_STRING", ""),
            "cookie_session_id": os.getenv("MONARCH_COOKIE_SESSION_ID", ""),
            "cookie_csrftoken": os.getenv("MONARCH_COOKIE_CSRFTOKEN", ""),
            "token": os.getenv("MONARCH_TOKEN", ""),
            "mfa_secret": os.getenv("MONARCH_MFA_SECRET", ""),
            "transfer_category_name": os.getenv("MONARCH_TRANSFER_CATEGORY_NAME", "Transfer"),
            "payment_merchant_name": os.getenv("MONARCH_PAYMENT_MERCHANT_NAME", "Student Loan Payment"),
            "session_file": os.getenv("MONARCH_SESSION_FILE", "data/monarch_session.pickle"),
            "oauth_file": os.getenv("MONARCH_OAUTH_FILE", "data/monarch_oauth.json"),
            "loan_account_name_template": os.getenv("MONARCH_LOAN_ACCOUNT_NAME_TEMPLATE", "{provider}-{group}"),
            "auto_create_loan_accounts": _env_bool("MONARCH_AUTO_CREATE_LOAN_ACCOUNTS", default=False),
            # Optional: refine the Monarch-side duplicate guard by using the portal's payment reference
            # (confirmation number) as a search term. Off by default because it relies on Monarch search semantics.
            "duplicate_guard_use_reference": _env_bool("MONARCH_DUPLICATE_GUARD_USE_REFERENCE", default=False),
            # Optional: opt-in loose duplicate matching (strict date+amount+merchant by default; loose falls
            # back to date+amount only when strict misses). See MonarchConfig.duplicate_guard_loose_match.
            "duplicate_guard_loose_match": _env_bool("MONARCH_DUPLICATE_GUARD_LOOSE_MATCH", default=False),
        },
        "state": {
            "db_path": os.getenv("STATE_DB_PATH", "data/state.db"),
        },
        "logging": {
            "level": os.getenv("LOG_LEVEL", "INFO"),
            "file_path": os.getenv("LOG_FILE", "data/sync.log"),
        },
    }


class ServicerConfig(BaseModel):
    """
    Configuration for a StudentAid servicer portal.

    Many federal loan servicers use a `https://{provider}.studentaid.gov` subdomain (e.g. `nelnet`, `mohela`).
    If yours differs, set `base_url` explicitly.
    """

    provider: str = ""
    base_url: str = ""
    username: str
    password: str
    mfa_method: Literal["email"] = "email"
    # New-device identity challenge (account number/SSN + DOB) for servicers like EdFinancial.
    # repr-hidden so secrets do not leak into logs.
    account_number: str = Field(default="", repr=False)
    date_of_birth: str = Field(default="", repr=False)
    ssn: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def _fill_defaults_and_validate(self) -> "ServicerConfig":
        provider = (self.provider or "").strip().lower()
        base_url = (self.base_url or "").strip()

        # If provider is missing but base_url is present, derive it from host.
        if not provider and base_url:
            provider = _derive_provider_from_base_url(base_url)

        if not provider:
            raise ValueError("servicer.provider is required (e.g. 'nelnet', 'mohela', 'aidvantage')")
        if not _PROVIDER_SLUG_RE.match(provider):
            raise ValueError(
                "servicer.provider must be a slug like 'nelnet' (lowercase letters, numbers, hyphen only)"
            )

        if not base_url:
            base_url = f"https://{provider}.studentaid.gov"

        # Normalize base_url so other components can depend on it.
        base_url = base_url.rstrip("/")
        parsed = urlparse(base_url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"servicer.base_url must be a full URL like 'https://{provider}.studentaid.gov'")

        # Validate optional SSN: if provided, must be exactly 9 digits (ignoring separators
        # like dashes/spaces). Fail fast at config load instead of mid-run on the portal so a
        # fat-fingered extra/missing digit doesn't waste a full automation run.
        ssn_digits = re.sub(r"\D", "", self.ssn or "")
        if self.ssn and len(ssn_digits) != 9:
            raise ValueError(
                "servicer.ssn must be a 9-digit Social Security Number "
                "(dashes/spaces allowed, e.g. '123-45-6789')"
            )

        self.provider = provider
        self.base_url = base_url
        return self


class GmailImapConfig(BaseModel):
    user: str
    app_password: str = Field(repr=False)
    folder: str = "INBOX"
    sender_hint: str = ""
    subject_hint: str = ""
    code_regex: str = r"\b(\d{6})\b"
    mfa_timeout_seconds: int = 300


class MonarchConfig(BaseModel):
    # Preferred Monarch auth now: full browser cookie string copied from DevTools.
    cookie_string: str = Field(default="", repr=False)
    # Split vars for users who prefer to paste session_id and csrftoken separately.
    cookie_session_id: str = Field(default="", repr=False)
    cookie_csrftoken: str = Field(default="", repr=False)

    # Compatibility token path for installs that still work with token auth.
    token: str = Field(default="", repr=False)

    # Email/password auth for Monarch accounts that still use password login.
    email: str = ""
    password: str = Field(default="", repr=False)
    mfa_secret: str = Field(default="", repr=False)
    transfer_category_name: str = "Transfer"
    payment_merchant_name: str = "Student Loan Payment"
    session_file: str = "data/monarch_session.pickle"

    # Preferred auth: Monarch's official OAuth (self-renewing refresh token). If this file exists it is used instead of
    # the cookie/session paths above. Create it with `bootstrap-monarch-oauth`.
    oauth_file: str = "data/monarch_oauth.json"

    # Loan-group account setup / naming (used for auto-mapping + optional auto-creation).
    # Placeholders: {provider}, {provider_upper}, {provider_display}, {group}
    loan_account_name_template: str = "{provider}-{group}"

    # If enabled, `sync --auto-setup-accounts` (or future automation) can create missing manual accounts.
    # We keep this default False to avoid surprising writes to Monarch without explicit intent.
    auto_create_loan_accounts: bool = False
    # Optional: when the portal provides a confirmation/reference for a payment, use it as a search term
    # for Monarch duplicate detection to reduce false positives when two payments share date+amount+merchant.
    duplicate_guard_use_reference: bool = False
    # Optional: opt-in loose duplicate matching. Default is strict (date + amount + merchant). When enabled,
    # the guard tries a strict match first and only falls back to date + amount (ignoring merchant) if strict
    # misses — useful when manually-entered transactions use a different merchant name than sync-created ones.
    duplicate_guard_loose_match: bool = False

    @model_validator(mode="after")
    def _validate_auth(self) -> "MonarchConfig":
        # NOTE: We intentionally do NOT hard-fail config loading if Monarch auth is missing.
        # Some commands (e.g. `list-loan-groups`) only need portal access.
        #
        # Commands that require Monarch will validate auth explicitly and raise a clear error.
        has_session = bool((self.cookie_session_id or "").strip())
        has_csrf = bool((self.cookie_csrftoken or "").strip())
        if not self.cookie_string and has_session and has_csrf:
            self.cookie_string = f"session_id={self.cookie_session_id.strip()}; csrftoken={self.cookie_csrftoken.strip()}"
        return self


class StateConfig(BaseModel):
    db_path: str = "data/state.db"


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file_path: str = "data/sync.log"


class LoanMapping(BaseModel):
    group: str
    monarch_account_id: str = ""
    monarch_account_name: str = ""


class AppConfig(BaseModel):
    servicer: ServicerConfig
    gmail_imap: GmailImapConfig
    monarch: MonarchConfig
    state: StateConfig = StateConfig()
    logging: LoggingConfig = LoggingConfig()
    loans: list[LoanMapping] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_keys(cls, data: object) -> object:
        # No legacy migrations currently; keep hook for future compatibility if needed.
        return data

def load_config(path: Union[str, Path]) -> AppConfig:
    p = Path(path)
    raw: dict = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        raw = _expand_env_vars(raw)  # supports ${ENV_VAR} in YAML

    merged = _deep_merge(_default_config_from_env(), raw)
    cfg = AppConfig.model_validate(merged)

    # Convenience: allow loan groups to be provided via environment (so most users only edit `.env`).
    if not cfg.loans:
        env_groups = _parse_loan_groups_env(os.getenv("LOAN_GROUPS", ""))
        if env_groups:
            cfg = cfg.model_copy(update={"loans": [LoanMapping(group=g) for g in env_groups]})

    return cfg


