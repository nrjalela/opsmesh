"""The Odoo MCP server end to end: launched from .mcp.json over stdio, against the local seeded Odoo.

Skipped by default (CI has no Odoo). To run it:

    docker compose up -d
    .venv/bin/python -m scripts.seed_odoo            # once, on a fresh database
    OPSMESH_ODOO_TESTS=1 .venv/bin/python -m pytest -m odoo

It creates draft bills as the OpsMesh Agent user, checks them, then deletes them with the
admin login so the database is left as it was. It also proves the agent login itself can't
delete a bill, even when called directly instead of through the MCP server's allowlist.
Last, it runs all 27 invoice fixtures through the invoice agent against the real Odoo, with
Claude scripted (no API key, no cost), to prove the real data gives the answer-key verdicts.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from mcp import Client, StdioServerParameters

from opsmesh.config import ROOT
from opsmesh.erp.odoo_client import OdooClient, OdooRefused, OdooSettings, allow_all

pytestmark = [
    pytest.mark.odoo,
    pytest.mark.skipif(os.environ.get("OPSMESH_ODOO_TESTS") != "1",
                       reason="needs the local Odoo; set OPSMESH_ODOO_TESTS=1 to run"),
]


def _server_params() -> StdioServerParameters:
    """Exactly what Claude Code runs: the command in .mcp.json, started from the repo root."""
    server = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["odoo"]
    return StdioServerParameters(command=server["command"], args=server["args"], cwd=str(ROOT))


def test_mcp_server_against_local_odoo():
    admin = OdooClient(OdooSettings.from_env())
    ref = f"MCP-TEST-{uuid.uuid4().hex[:8].upper()}"
    created: list[int] = []

    async def session():
        async with Client(_server_params(), read_timeout_seconds=60) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {"get_purchase_order", "get_receipts", "get_vendor_bill", "get_bills_for_po",
                             "list_open_bills", "get_supplier", "create_draft_bill"}

            async def ok(tool: str, args: dict) -> dict:
                result = await c.call_tool(tool, args)
                assert not result.is_error, result.content[0].text
                return result.structured_content

            # M3 in data/odoo/seed_manifest.json: 300 pallets ordered, 280 received.
            po = await ok("get_purchase_order", {"po_ref": "P00020"})
            assert po["supplier"]["code"] == "V1007"
            assert (po["lines"][0]["quantity_ordered"], po["lines"][0]["quantity_received"]) == ("300", "280")
            receipts = await ok("get_receipts", {"po_ref": "P00020"})
            assert receipts["lines"][0]["quantity_received"] == "280"

            # M6: the same supplier invoice number entered twice.
            dup = await ok("get_vendor_bill", {"bill_ref": "INV-003789"})
            assert len(dup["matches"]) == 2 and "duplicate" in dup["warning"]

            # M3's one bill: MP-6776, posted, unpaid, billed for all 300.
            po_bills = await ok("get_bills_for_po", {"po_ref": "P00020"})
            assert [(b["bill"], b["supplier_reference"], b["status"]) for b in po_bills["bills"]] == [
                ("BILL/26-27/11/0008", "MP-6776", "posted")]
            assert po_bills["posted_net_untaxed"] == "7200.00"

            open_bills = await ok("list_open_bills", {"supplier": "V1002"})
            assert open_bills["total_open"] >= 2

            missing = await c.call_tool("get_purchase_order", {"po_ref": "P09999"})
            assert missing.is_error and "not found" in missing.content[0].text

            # P00026 is fully received and unbilled in the seed.
            out = await ok("create_draft_bill", {"po_ref": "P00026", "bill_ref": ref, "invoice_date": "2026-11-30",
                                                 "lines": [{"po_line": 1, "quantity": 10}]})
            created.append(out["bill"]["odoo_id"])
            assert out["bill"]["status"] == "draft" and out["bill"]["created_by"] == "OpsMesh Agent"
            assert out["bill"]["purchase_orders"] == ["P00026"]
            p26 = await ok("get_bills_for_po", {"po_ref": "P00026"})
            assert [(b["supplier_reference"], b["status"]) for b in p26["bills"]] == [(ref, "draft")]

    try:
        asyncio.run(session())
        assert len(created) == 1
        bill, = admin.call("account.move", "read", created, ["state", "auto_post", "move_type", "create_uid", "ref"])
        assert (bill["state"], bill["auto_post"], bill["move_type"], bill["ref"]) == ("draft", "no", "in_invoice", ref)
        login = admin.call("res.users", "read", [bill["create_uid"][0]], ["login"])[0]["login"]
        assert login == OdooSettings.from_env(agent=True).user
    finally:
        if created:
            admin.call("account.move", "unlink", created)
        leftovers = admin.call("account.move", "search_count", [("ref", "=", ref)])
        assert leftovers == 0


def test_agent_user_cannot_delete_a_bill():
    """Odoo itself refuses: the agent login, called directly with no allowlist, can't delete even its own draft."""
    admin = OdooClient(OdooSettings.from_env())
    agent = OdooClient(OdooSettings.from_env(agent=True), policy=allow_all)  # deliberately bypasses agent_policy
    ref = f"NO-DELETE-{uuid.uuid4().hex[:8].upper()}"
    partner = admin.search_read("res.partner", [("ref", "=", "V1007")], ["id"])[0]["id"]
    bill = agent.call("account.move", "create", {"move_type": "in_invoice", "partner_id": partner, "ref": ref})
    try:
        with pytest.raises(OdooRefused, match="not allowed to delete"):
            agent.call("account.move", "unlink", [bill])
        assert admin.call("account.move", "search_count", [("id", "=", bill)]) == 1
    finally:
        admin.call("account.move", "unlink", [bill])  # cleanup is always the admin's job
    assert admin.call("account.move", "search_count", [("ref", "=", ref)]) == 0


def test_invoice_agent_code_half_against_local_odoo(monkeypatch):
    """Every fixture through the real graph, real stdio MCP server and real Odoo; only Claude is scripted."""
    import opsmesh.agents.gather as gather_mod
    import opsmesh.agents.graph as graph_mod
    from opsmesh.agents.mcp_tools import OdooToolbox
    from opsmesh.replay import eval_odoo
    from scripts.make_odoo_fixtures import FIXTURE_DIR, load_index
    from tests.fakes import FakeClaude, diligent_agent, extraction_from_truth, fake_exception_agent, fake_result

    fixtures = load_index()
    by_pdf = {str(FIXTURE_DIR / f["file"]): f["invoice"] for f in fixtures}
    monkeypatch.setattr(graph_mod, "run_intake",
                        lambda path, received=None: fake_result(extraction_from_truth(by_pdf[str(path)])))
    monkeypatch.setattr(graph_mod, "run_exception_agent", fake_exception_agent)
    monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(diligent_agent))
    with OdooToolbox() as toolbox:
        assert eval_odoo.preflight(fixtures, toolbox) == []
        graph_mod.use_toolbox(toolbox)
        try:
            results = eval_odoo.run_eval(fixtures, runs=1, workers=4)
        finally:
            graph_mod.use_toolbox(None)
    wrong = [(r["doc_id"], r["expected"], r["got"], r["reasons"]) for r in results[0] if not r["exact"]]
    assert wrong == []
