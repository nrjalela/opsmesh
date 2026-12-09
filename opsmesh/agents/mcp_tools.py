"""The invoice agent's side of MCP: a client session to the Odoo MCP server, offering Claude read-only tools.

Not run directly. The eval opens one toolbox per batch:

    with OdooToolbox() as tools:          # starts `python -m opsmesh.mcp.odoo_server` over stdio
        graph_mod.use_toolbox(tools)
        ...

The session lives on a background event loop, so the (synchronous) LangGraph nodes and worker
threads can call it directly. Only tools the server marks read-only are offered to Claude, and
create_draft_bill is excluded by name as well: the agent checks invoices, it never enters them.
Tool calls are serialised through a lock because the server talks to Odoo over one XML-RPC
connection. Tests pass an in-process server (opsmesh.mcp.odoo_server.build_server on a fake Odoo)
instead of the stdio command.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
import threading
from typing import Any

from mcp import Client, StdioServerParameters

from opsmesh.config import ROOT
from opsmesh.erp.odoo_master import ToolCall

NEVER_OFFERED = frozenset({"create_draft_bill"})
CONNECT_TIMEOUT_S = 60
CALL_TIMEOUT_S = 120


def stdio_server() -> StdioServerParameters:
    """The same server .mcp.json registers for Claude Code, started with this Python."""
    return StdioServerParameters(command=sys.executable, args=["-m", "opsmesh.mcp.odoo_server"], cwd=str(ROOT))


class OdooToolbox:
    def __init__(self, server: Any = None) -> None:
        self._server = server if server is not None else stdio_server()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: Client | None = None
        self._stop: asyncio.Event | None = None
        self._session: concurrent.futures.Future | None = None
        self._lock = threading.Lock()
        self._tools: list[dict] = []

    # -- lifecycle --

    def __enter__(self) -> "OdooToolbox":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def open(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="odoo-mcp", daemon=True)
        self._thread.start()
        ready: concurrent.futures.Future = concurrent.futures.Future()
        self._session = asyncio.run_coroutine_threadsafe(self._run(ready), self._loop)
        try:
            listed = ready.result(timeout=CONNECT_TIMEOUT_S)
        except BaseException:
            self.close()
            raise
        self._tools = sorted((self._definition(t) for t in listed
                              if t.name not in NEVER_OFFERED and t.annotations and t.annotations.read_only_hint),
                             key=lambda d: d["name"])

    async def _run(self, ready: concurrent.futures.Future) -> None:
        # One task owns the session from start to finish (anyio requires it); calls run alongside it.
        try:
            async with Client(self._server) as client:
                self._client = client
                self._stop = asyncio.Event()
                ready.set_result((await client.list_tools()).tools)
                await self._stop.wait()
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e)
            raise

    def close(self) -> None:
        if self._loop is None:
            return
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._session is not None:
            try:
                self._session.result(timeout=30)
            except BaseException:  # the server already went away; nothing left to tidy
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._loop.close()
        self._loop = self._thread = self._client = self._stop = self._session = None

    # -- what Claude sees --

    @staticmethod
    def _definition(tool) -> dict:
        return {"name": tool.name, "description": tool.description or "", "input_schema": tool.input_schema}

    def tool_definitions(self) -> list[dict]:
        """Claude tool definitions, sorted by name so the cached prefix is identical on every call."""
        return [dict(t) for t in self._tools]

    @property
    def tool_names(self) -> set[str]:
        return {t["name"] for t in self._tools}

    def call(self, name: str, args: dict) -> ToolCall:
        args = dict(args or {})
        if name not in self.tool_names:
            return ToolCall(tool=name, args=args, ok=False,
                            error=f"There is no tool called {name!r}. Available: {', '.join(sorted(self.tool_names))}.")
        if self._loop is None or self._client is None:
            raise RuntimeError("The Odoo toolbox isn't open.")
        with self._lock:
            future = asyncio.run_coroutine_threadsafe(self._client.call_tool(name, args), self._loop)
            result = future.result(timeout=CALL_TIMEOUT_S)
        text = " ".join(getattr(c, "text", "") for c in result.content).strip()
        if result.is_error:
            return ToolCall(tool=name, args=args, ok=False, error=text or "The tool failed without a message.")
        return ToolCall(tool=name, args=args, ok=True, data=result.structured_content)
