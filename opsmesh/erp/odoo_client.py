"""Small XML-RPC client for the local Odoo, with a policy that decides which calls may run.

Used by scripts/seed_odoo.py (as the admin, any call allowed) and by the MCP server
in opsmesh/mcp/odoo_server.py (as the OpsMesh Agent user, under AGENT_POLICY).

AGENT_POLICY is the guardrail that keeps agents from changing the books. It allows
read calls on the purchasing, stock and accounting models, plus exactly one kind of
write: `create` on account.move, only for vendor bills (move_type "in_invoice"), and
never with a status, auto-post or payment field. Everything else (post, confirm,
validate, write, delete, register payment, any other model) is refused before the
request leaves this process.

Errors are raised as OdooError subclasses with a plain-English message, so callers
can show them as they are.
"""

from __future__ import annotations

import os
import time
import xmlrpc.client
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv

from opsmesh.config import ROOT


# --- errors ---------------------------------------------------------------------------------------

class OdooError(Exception):
    """Base class. The message is written to be shown to a person or an agent as is."""


class OdooUnavailable(OdooError):
    pass


class OdooAuthError(OdooError):
    pass


class OdooRefused(OdooError):
    """Odoo answered with an error (an XML-RPC fault)."""


class CallNotAllowed(OdooError):
    """The call policy refused the call; nothing was sent to Odoo."""


class NotFound(OdooError):
    pass


# --- settings -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class OdooSettings:
    url: str
    db: str
    user: str
    password: str

    @classmethod
    def from_env(cls, *, agent: bool = False) -> "OdooSettings":
        """Read .env. agent=True uses ODOO_AGENT_USER / ODOO_AGENT_PASSWORD instead of the admin login."""
        load_dotenv(ROOT / ".env")
        user_key, pw_key = ("ODOO_AGENT_USER", "ODOO_AGENT_PASSWORD") if agent else ("ODOO_USER", "ODOO_PASSWORD")
        keys = ("ODOO_URL", "ODOO_DB", user_key, pw_key)
        missing = [k for k in keys if not os.environ.get(k)]
        if missing:
            raise OdooError(f"Set {', '.join(missing)} in .env (see .env.example).")
        return cls(os.environ["ODOO_URL"].rstrip("/"), os.environ["ODOO_DB"], os.environ[user_key], os.environ[pw_key])


# --- call policies --------------------------------------------------------------------------------

Policy = Callable[[str, str, tuple, dict], None]  # raises CallNotAllowed to refuse

READ_METHODS = frozenset({"search", "search_read", "search_count", "read", "fields_get"})

AGENT_READ_MODELS = frozenset({
    "purchase.order", "purchase.order.line", "stock.picking", "stock.move",
    "account.move", "account.move.line", "res.partner", "product.product", "account.tax",
})

# Fields an agent may never set on a new bill: they control posting, payment or numbering.
AGENT_FORBIDDEN_BILL_FIELDS = frozenset({
    "state", "auto_post", "auto_post_until", "posted_before", "payment_state", "name", "payment_id",
    "statement_line_id", "reversed_entry_id", "checked",
})


def allow_all(model: str, method: str, args: tuple, kwargs: dict) -> None:
    """The admin seed script: anything goes."""


def agent_policy(model: str, method: str, args: tuple, kwargs: dict) -> None:
    """Reads on purchasing/stock/accounting models, and draft vendor bills. Nothing else."""
    if method in READ_METHODS:
        if model not in AGENT_READ_MODELS:
            raise CallNotAllowed(f"Reading {model} isn't allowed for the agent.")
        return
    if model == "account.move" and method == "create":
        records = args[0] if args else kwargs.get("vals_list")
        records = [records] if isinstance(records, dict) else records
        if not records or not all(isinstance(r, dict) for r in records):
            raise CallNotAllowed("create on account.move needs the bill's values.")
        for vals in records:
            if vals.get("move_type") != "in_invoice":
                raise CallNotAllowed(
                    f"The agent may only create vendor bills (move_type 'in_invoice'), not {vals.get('move_type')!r}.")
            bad = sorted(AGENT_FORBIDDEN_BILL_FIELDS & vals.keys())
            if bad:
                raise CallNotAllowed(f"The agent may not set {', '.join(bad)} on a bill. Bills are created as drafts only.")
        return
    raise CallNotAllowed(f"{model}.{method} isn't allowed for the agent. It can read, and create draft vendor bills.")


# --- client ---------------------------------------------------------------------------------------

class OdooClient:
    """Connects on first use. `call(model, method, *args, **kwargs)` runs execute_kw under the policy."""

    def __init__(self, settings: OdooSettings, *, policy: Policy = allow_all,
                 common: Any = None, models: Any = None, wait_seconds: float = 0,
                 on_wait: Callable[[], None] | None = None) -> None:
        self.settings = settings
        self.policy = policy
        self._common = common or xmlrpc.client.ServerProxy(f"{settings.url}/xmlrpc/2/common", allow_none=True)
        self._models = models or xmlrpc.client.ServerProxy(f"{settings.url}/xmlrpc/2/object", allow_none=True)
        self._wait_seconds = wait_seconds
        self._on_wait = on_wait
        self._uid: int | None = None
        self.version: dict = {}

    @property
    def url(self) -> str:
        return self.settings.url

    @property
    def db(self) -> str:
        return self.settings.db

    @property
    def uid(self) -> int:
        self.connect()
        assert self._uid is not None
        return self._uid

    def connect(self) -> None:
        if self._uid is not None:
            return
        deadline = time.monotonic() + self._wait_seconds
        while True:
            try:
                self.version = self._common.version()
                break
            except (OSError, xmlrpc.client.ProtocolError) as e:
                if time.monotonic() >= deadline:
                    raise OdooUnavailable(
                        f"Can't reach Odoo at {self.url}. Start it with `docker compose up -d`.") from e
                if self._on_wait:
                    self._on_wait()
                time.sleep(5)
        try:
            uid = self._common.authenticate(self.db, self.settings.user, self.settings.password, {})
        except xmlrpc.client.Fault as e:
            raise OdooRefused(f"Odoo refused the login: {_first_line(e.faultString)}") from e
        if not uid:
            raise OdooAuthError(
                f"Odoo rejected the login for {self.settings.user!r} on database {self.db!r}. Check .env.")
        self._uid = uid

    def call(self, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        self.policy(model, method, args, kwargs)  # refuse before anything is sent
        self.connect()
        try:
            return self._models.execute_kw(self.db, self._uid, self.settings.password, model, method,
                                           list(args), kwargs)
        except xmlrpc.client.Fault as e:
            raise OdooRefused(f"Odoo refused the request: {_first_line(e.faultString)}") from e
        except (OSError, xmlrpc.client.ProtocolError) as e:
            raise OdooUnavailable(f"Lost the connection to Odoo at {self.url}.") from e

    def search_read(self, model: str, domain: list, fields: list[str], **kw: Any) -> list[dict]:
        return self.call(model, "search_read", domain, fields=fields, **kw)

    def one_id(self, model: str, domain: list) -> int:
        ids = self.call(model, "search", domain, limit=2)
        if len(ids) != 1:
            raise NotFound(f"Expected exactly one {model} matching {domain}, found {len(ids)}.")
        return ids[0]


def _first_line(text: str) -> str:
    """Odoo faults carry a server traceback; keep only the human part."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "unknown error"
    # User and access errors arrive as the bare message (or "warning -- UserError" then the message);
    # anything else arrives as a full traceback whose last line is "SomeError: message".
    if lines[0].startswith("warning -- ") and len(lines) > 1:
        return lines[1][:300]
    last = lines[-1]
    if lines[0].startswith("Traceback") and ": " in last:
        return last.split(": ", 1)[1][:300]
    return lines[0][:300]
