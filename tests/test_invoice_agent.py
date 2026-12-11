"""The invoice agent on Odoo, offline: fixtures, the Odoo-to-engine adapter, the gather loop, and the eval.

Claude is faked (tests/fakes.py) and the MCP server runs in process on an in-memory Odoo built
from the seed plan (tests/seeded_odoo.py). Everything else is real: the MCP client and server,
the agent policy, the LangGraph graph, the match engine, the router and the eval scorer. So
these tests prove the code half of the agent before any money is spent.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal as D

import pypdfium2 as pdfium
import pytest

import opsmesh.agents.gather as gather_mod
import opsmesh.agents.graph as graph_mod
import opsmesh.agents.llm as llm_mod
from opsmesh.agents.gather import MAX_TURNS, PROMPTS, run_gather, system_prompt
from opsmesh.agents.llm import LLMRefusal, TokenUsage, cost_usd
from opsmesh.agents.mcp_tools import OdooToolbox
from opsmesh.agents.router import load_rules
from opsmesh.agents.schema import InvoiceExtraction
from opsmesh.config import load_pricing
from opsmesh.engine.abn import is_valid_abn
from opsmesh.engine.models import InvoiceDocument
from opsmesh.erp.odoo_client import OdooClient, OdooSettings, agent_policy
from opsmesh.erp.odoo_master import ToolCall, build_master, evidence_gaps, tax_code, terms_code
from opsmesh.mcp import odoo_server
from opsmesh.replay import eval_odoo
from scripts import hard_invoices, make_odoo_fixtures
from scripts.seed_odoo import MANIFEST_PATH
from tests.fakes import (
    FakeClaude, brief_fields, diligent_agent, extraction_from_truth, fake_exception_agent, fake_result, response,
    text_block, tool_use,
)
from tests.seeded_odoo import seeded_fake_odoo

FIXTURES = make_odoo_fixtures.load_index()
SEEDED = [f for f in FIXTURES if f["odoo_bill"]]  # the 27 bills in Odoo; the rest are brand-new invoices
HARD = [f for f in FIXTURES if f["category"] == "hard"]
BY_CASE = {f["case_id"]: f for f in FIXTURES if f["case_id"]}
MANIFEST = json.loads(MANIFEST_PATH.read_text())
SETTINGS = OdooSettings("http://odoo.test", "opsmesh", "opsmesh-agent", "not-a-real-password")


@pytest.fixture(scope="module")
def odoo():
    return seeded_fake_odoo()


@pytest.fixture(scope="module")
def toolbox(odoo):
    server = odoo_server.build_server(
        lambda: OdooClient(SETTINGS, policy=agent_policy, common=odoo.common, models=odoo.models))
    with OdooToolbox(server) as tb:
        yield tb


def inv_of(fixture: dict) -> InvoiceDocument:
    return InvoiceDocument.model_validate(fixture["invoice"])


def fetch(toolbox, fixture: dict) -> list[ToolCall]:
    """The calls a diligent agent makes for this invoice."""
    inv = inv_of(fixture)
    calls = [toolbox.call("get_supplier", {"abn": inv.vendor_abn}),
             toolbox.call("get_vendor_bill", {"bill_ref": inv.invoice_number})]
    if inv.po_number:
        calls += [toolbox.call(t, {"po_ref": inv.po_number})
                  for t in ("get_purchase_order", "get_bills_for_po", "get_receipts")]
    return calls


# --- fixtures ---------------------------------------------------------------------------------------

def test_one_fixture_per_seeded_bill():
    assert len(SEEDED) == MANIFEST["counts"]["bills"] == 27
    assert sum(f["should_flag"] for f in SEEDED) == 6
    assert sum(f["category"] == "near_miss_clean" for f in FIXTURES) == 3
    ids = {f["odoo_bill"]["id"] for f in SEEDED}
    manifest_ids = {c["bill"]["odoo_id"] for c in MANIFEST["cases"]} | \
        {c["bill"]["odoo_id"] for c in MANIFEST["clean_bills"]}
    assert ids == manifest_ids


def test_fixture_index_agrees_with_the_manifest():
    for case in MANIFEST["cases"]:
        fx = BY_CASE[case["id"]]
        assert fx["odoo_bill"]["id"] == case["bill"]["odoo_id"]
        assert fx["expected_exception"] == case["expected_exception"]
        assert fx["purchase_order"] == case["purchase_order"]
        assert fx["invoice"]["invoice_number"] == case["bill"]["ref"]
        assert f"{D(fx['invoice']['total']):.2f}" == case["bill"]["amount_total"]
        assert fx["received_date"] >= fx["invoice"]["invoice_date"]


def test_fixtures_are_byte_identical_on_rerun(tmp_path):
    make_odoo_fixtures.main(["--out", str(tmp_path)])
    for f in [make_odoo_fixtures.INDEX_FILE, *(fx["file"] for fx in FIXTURES)]:
        assert (tmp_path / f).read_bytes() == (make_odoo_fixtures.FIXTURE_DIR / f).read_bytes(), f


def test_fixture_pdfs_are_stamped_synthetic_and_show_the_invoice():
    for fx in (BY_CASE["M3"], BY_CASE["M5"]):
        page = pdfium.PdfDocument(make_odoo_fixtures.FIXTURE_DIR / fx["file"])[0]
        text = " ".join(page.get_textpage().get_text_range().split())
        assert "SYNTHETIC DOCUMENT" in text
        assert fx["invoice"]["invoice_number"] in text
    assert BY_CASE["M5"]["purchase_order"] is None


# --- the adapter: Odoo tool results to the engine's records ------------------------------------------

def test_only_bills_entered_before_this_one_count_as_earlier(toolbox):
    m6, original = BY_CASE["M6"], next(f for f in SEEDED if f["odoo_bill"]["id"] == 10)
    calls = fetch(toolbox, m6)
    assert [p.document_number for p in build_master(calls, current_bill_id=12).ledger] == ["BILL/26-27/10/0010"]
    assert build_master(calls, current_bill_id=10).ledger == []  # the original has nothing before it
    assert len(build_master(calls, current_bill_id=None).ledger) == 2  # a brand-new invoice: every posted bill
    assert original["purchase_order"] == m6["purchase_order"] == "P00011"


def test_the_bill_being_checked_doesnt_count_toward_quantity_already_billed(toolbox):
    m3 = BY_CASE["M3"]
    master = build_master(fetch(toolbox, m3), current_bill_id=m3["odoo_bill"]["id"])
    assert master.invoiced_qty("P00020", 1) == 0
    assert master.received_qty("P00020", 1) == 280
    (gr,) = master.goods_receipts
    assert gr.lines[0].note == "20 of 300 pallets rejected at the dock: broken bearers. Supplier notified."


def test_po_lines_map_to_the_engines_tax_codes_and_line_types(toolbox):
    freight = next(f for f in FIXTURES if f["supplier"]["vendor_id"] == "V1004")
    master = build_master(fetch(toolbox, freight), freight["odoo_bill"]["id"])
    po = master.po(freight["purchase_order"])
    assert {ln.line_type for ln in po.lines} == {"service"} and {ln.tax_code for ln in po.lines} == {"GST"}
    goods = build_master(fetch(toolbox, BY_CASE["M1"]), 13).po("P00009")
    assert {ln.line_type for ln in goods.lines} == {"goods"}
    assert goods.line(1).unit_price == D("12.35") and goods.line(1).item_code == "INK-FLX-CY"


def test_supplier_record_carries_terms_and_email_from_odoo(toolbox):
    master = build_master(fetch(toolbox, BY_CASE["NM2"]), 5)
    vendor = master.vendor("V1001")
    assert vendor.payment_terms == "EOM30" and vendor.email.endswith(".example") and vendor.active


@pytest.mark.parametrize("taxes,code", [(["10% GST"], "GST"), ([], "FRE"), (["GST Free Purchases"], "FRE"),
                                        (["0% GST"], "FRE"), (["10% GST", "GST Free"], "GST")])
def test_tax_code(taxes, code):
    assert tax_code(taxes) == code


@pytest.mark.parametrize("name,code", [("Net 14 days", "NET14"), ("30 days end of month", "EOM30"),
                                       ("Net 30 days", "NET30"), ("Immediate payment", "NET30"), (None, "NET30")])
def test_terms_code(name, code):
    assert terms_code(name) == code


def _bills_call(bills: list[dict]) -> ToolCall:
    return ToolCall(tool="get_bills_for_po", args={"po_ref": "P00001"}, ok=True,
                    data={"po": "P00001", "supplier": "X", "bills": bills})


def _bill(odoo_id: int, status: str = "posted", kind: str = "vendor bill", qty: str = "10") -> dict:
    return {"bill": f"B{odoo_id}", "odoo_id": odoo_id, "kind": kind, "supplier_reference": f"R{odoo_id}",
            "invoice_date": "2026-10-01", "status": status, "amount_total": "110.00",
            "lines": [{"po_line": 1, "product_code": "A", "quantity": qty, "unit_price": "10"}]}


def test_drafts_and_cancelled_bills_are_not_earlier_bills_and_credit_notes_subtract():
    master = build_master([_bills_call([_bill(1), _bill(2, status="draft"), _bill(3, status="cancel"),
                                        _bill(4, kind="vendor credit note", qty="3")])], current_bill_id=9)
    assert [p.document_number for p in master.ledger] == ["B1", "B4"]
    assert master.invoiced_qty("P00001", 1) == 7
    assert master.ledger[1].total == D("-110.00")


# --- what the agent must fetch ------------------------------------------------------------------------

def test_a_diligent_agent_leaves_no_gaps(toolbox):
    for fx in FIXTURES:
        assert evidence_gaps(inv_of(fx), fetch(toolbox, fx)) == [], fx["doc_id"]


def test_missing_receipts_or_bills_are_gaps(toolbox):
    m3 = BY_CASE["M3"]
    calls = [c for c in fetch(toolbox, m3) if c.tool not in ("get_receipts", "get_bills_for_po")]
    assert evidence_gaps(inv_of(m3), calls) == ["fetch the bills already entered against P00020",
                                                "fetch the goods receipts for P00020"]


def test_service_pos_need_no_receipts(toolbox):
    freight = next(f for f in FIXTURES if f["supplier"]["vendor_id"] == "V1004")
    calls = [c for c in fetch(toolbox, freight) if c.tool != "get_receipts"]
    assert evidence_gaps(inv_of(freight), calls) == []


def test_supplier_must_be_looked_up_by_the_abn_on_the_invoice(toolbox):
    m1 = BY_CASE["M1"]
    calls = [c for c in fetch(toolbox, m1) if c.tool != "get_supplier"]
    calls.append(toolbox.call("get_supplier", {"name": "Bellarine"}))
    assert evidence_gaps(inv_of(m1), calls) == ["look up the supplier by the ABN on the invoice (30214928551)"]


def test_unknown_supplier_needs_nothing_more(toolbox):
    inv = inv_of(BY_CASE["M1"]).model_copy(update={"vendor_abn": "90551661605"})
    calls = [toolbox.call("get_supplier", {"abn": "90 551 661 605"})]
    assert calls[0].ok and calls[0].data["matches"] == []
    assert evidence_gaps(inv, calls) == []


def test_a_po_that_isnt_in_odoo_is_an_answer_but_an_odoo_error_is_not(toolbox):
    inv = inv_of(BY_CASE["M1"]).model_copy(update={"po_number": "P00099"})
    calls = [toolbox.call("get_supplier", {"abn": inv.vendor_abn}),
             toolbox.call("get_vendor_bill", {"bill_ref": inv.invoice_number}),
             toolbox.call("get_purchase_order", {"po_ref": "P00099"})]
    assert calls[2].not_found
    assert evidence_gaps(inv, calls) == []
    calls[2] = ToolCall(tool="get_purchase_order", args={"po_ref": "P00099"}, ok=False,
                        error="Couldn't reach Odoo at http://localhost:8069.")
    assert evidence_gaps(inv, calls) == ["fetch purchase order P00099"]


# --- the gather loop ----------------------------------------------------------------------------------

def test_claude_is_offered_read_only_tools_sorted_by_name(toolbox):
    names = [t["name"] for t in toolbox.tool_definitions()]
    assert names == sorted(names) == ["get_bills_for_po", "get_purchase_order", "get_receipts", "get_supplier",
                                      "get_vendor_bill", "list_open_bills"]
    assert "create_draft_bill" not in names


def test_gather_runs_every_call_in_one_turn_and_returns_results_together(toolbox, monkeypatch):
    claude = FakeClaude(diligent_agent)
    monkeypatch.setattr(gather_mod, "tool_turn", claude)
    result = run_gather(inv_of(BY_CASE["M3"]), toolbox)
    assert result.stop == "done" and result.turns == 2 and len(result.calls) == 5
    assert all(c.ok for c in result.calls)
    second = claude.requests[1]["messages"]
    assert second[1]["role"] == "assistant" and second[2]["role"] == "user"
    results = second[2]["content"]
    assert [r["type"] for r in results] == ["tool_result"] * 5
    assert [r["tool_use_id"] for r in results] == [f"toolu_{n:03d}" for n in range(1, 6)]
    assert json.loads(results[2]["content"])["po"] == "P00020"
    assert result.summary.startswith("Fetched")


def test_the_cached_prefix_is_identical_for_every_invoice(toolbox, monkeypatch):
    claude = FakeClaude(diligent_agent)
    monkeypatch.setattr(gather_mod, "tool_turn", claude)
    run_gather(inv_of(BY_CASE["M1"]), toolbox)
    run_gather(inv_of(BY_CASE["M5"]), toolbox)
    firsts = [r for r in claude.requests if len(r["messages"]) == 1]
    assert len(firsts) == 2
    assert firsts[0]["system"] == firsts[1]["system"] and firsts[0]["tools"] == firsts[1]["tools"]
    assert brief_fields(firsts[1]["messages"])["po_number"] is None


def test_unknown_tools_and_tool_errors_go_back_to_claude_as_errors(toolbox, monkeypatch):
    def policy(messages):
        if len(messages) == 1:
            return response([tool_use("create_draft_bill", {"po_ref": "P00020", "lines": []}, 1),
                             tool_use("get_purchase_order", {"po_ref": "P%"}, 2),
                             tool_use("get_vendor_bill", {"bill_ref": "NOT-A-BILL"}, 3)])
        return response([text_block("Done.")])
    claude = FakeClaude(policy)
    monkeypatch.setattr(gather_mod, "tool_turn", claude)
    result = run_gather(inv_of(BY_CASE["M3"]), toolbox)
    results = claude.requests[1]["messages"][2]["content"]
    assert [r["is_error"] for r in results] == [True, True, True]
    assert "There is no tool called 'create_draft_bill'" in results[0]["content"]
    assert "doesn't look right" in results[1]["content"]
    assert result.calls[2].not_found
    assert "Traceback" not in json.dumps(results)


def test_gather_stops_at_the_turn_limit(toolbox, monkeypatch):
    claude = FakeClaude(lambda messages: response([tool_use("get_supplier", {"abn": "76367121947"}, len(messages))]))
    monkeypatch.setattr(gather_mod, "tool_turn", claude)
    result = run_gather(inv_of(BY_CASE["M3"]), toolbox)
    assert result.stop == "turn_cap" and result.turns == MAX_TURNS == len(claude.requests)


def test_a_refusal_raises(toolbox, monkeypatch):
    monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(lambda m: response([], stop_reason="refusal")))
    with pytest.raises(LLMRefusal):
        run_gather(inv_of(BY_CASE["M3"]), toolbox)


def test_gather_adds_up_tokens_and_cost_from_the_price_table(toolbox, monkeypatch):
    monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(diligent_agent))
    result = run_gather(inv_of(BY_CASE["M1"]), toolbox)
    assert result.tokens == TokenUsage(input_tokens=1600, output_tokens=160, cache_read_tokens=900,
                                       cache_write_tokens=900)
    assert result.cost_usd == cost_usd("claude-haiku-5-5", result.tokens)
    # 1600 x $0.10 + 160 x $0.50 + 900 x $0.01 + 900 x $0.125, per million tokens
    assert result.cost_usd == pytest.approx((160 + 80 + 9 + 112.5) / 1_000_000)


# --- one Messages API turn: caching and fallbacks --------------------------------------------------------

class _Recorder:
    def __init__(self) -> None:
        self.kwargs: dict = {}
        self.beta = self
        self.messages = self

    def create(self, **kwargs):
        self.kwargs = kwargs
        return "response"


@pytest.mark.parametrize("model,fallback", [("claude-haiku-5-5", False), ("claude-sonnet-5-5", True),
                                            ("claude-opus-5-5", True)])
def test_tool_turn_caches_the_prefix_and_the_conversation(monkeypatch, model, fallback):
    rec = _Recorder()
    monkeypatch.setattr(llm_mod, "client", lambda: rec)
    monkeypatch.setenv("OPSMESH_MODEL", model)
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    assert llm_mod.tool_turn(system="sys", tools=[{"name": "t"}], messages=messages) == "response"
    k = rec.kwargs
    assert k["system"] == [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]
    assert k["cache_control"] == {"type": "ephemeral"}  # automatic caching of the growing conversation
    assert k["messages"] is messages and "cache_control" not in json.dumps(messages)  # history never edited
    assert k["thinking"]["type"] == "adaptive" and k["output_config"] == {"effort": "low"}
    assert ("fallbacks" in k) is fallback and ("betas" in k) is fallback


# --- prices --------------------------------------------------------------------------------------------

def test_price_table_has_the_three_checked_models():
    pricing = load_pricing()
    assert "platform.claude.com/docs/en/about-claude/pricing" in pricing.source
    got = {m: (p.input, p.output, p.cache_write, p.cache_read) for m, p in pricing.models.items()}
    assert got == {
        "claude-haiku-5-5": (D("0.10"), D("0.50"), D("0.125"), D("0.01")),
        "claude-sonnet-5-5": (D("2.00"), D("10.00"), D("2.50"), D("0.10")),
        "claude-opus-5-5": (D("4.00"), D("20.00"), D("5.00"), D("0.20")),
    }


@pytest.mark.parametrize("model,expected", [("claude-haiku-5-5", 0.735), ("claude-sonnet-5-5", 14.6),
                                            ("claude-opus-5-5", 29.2), ("claude-unknown-9", 0.0)])
def test_cost_of_a_million_tokens_of_each_kind(model, expected):
    assert cost_usd(model, TokenUsage(1_000_000, 1_000_000, 1_000_000, 1_000_000)) == pytest.approx(expected)


# --- end to end: all 31 fixtures through the real graph -------------------------------------------------

@pytest.fixture
def odoo_mode(toolbox, monkeypatch):
    by_pdf = {str(make_odoo_fixtures.FIXTURE_DIR / f["file"]): f["invoice"] for f in FIXTURES}
    monkeypatch.setattr(graph_mod, "run_intake",
                        lambda path, received=None: fake_result(extraction_from_truth(by_pdf[str(path)])))
    monkeypatch.setattr(graph_mod, "run_exception_agent", fake_exception_agent)
    claude = FakeClaude(diligent_agent)
    monkeypatch.setattr(gather_mod, "tool_turn", claude)
    graph_mod.use_toolbox(toolbox)
    yield claude
    graph_mod.use_toolbox(None)


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f["doc_id"] for f in FIXTURES])
def test_every_fixture_gets_the_answer_key_verdict(odoo_mode, fixture):
    row = eval_odoo.run_invoice(fixture)
    assert row["correct"] and row["exact"], row
    over_limit = D(fixture["invoice"]["total"]) > load_rules().auto_post_limit  # clean but big: a second look
    assert row["route"] == ("needs_approval" if fixture["should_flag"] or over_limit else "auto_post")


def test_a_clean_run_is_cleared_for_payment_without_touching_odoo(odoo_mode, odoo):
    fx = next(f for f in FIXTURES if f["category"] == "clean" and D(f["invoice"]["total"]) < 20000)
    before = len(odoo.writes())
    graph = graph_mod.build_graph()
    state = graph_mod.start_run(graph, fx["doc_id"], make_odoo_fixtures.FIXTURE_DIR / fx["file"], fx["received_date"],
                                source="odoo", odoo_bill={"id": fx["odoo_bill"]["id"], "name": fx["odoo_bill"]["name"]})
    assert [s["node"] for s in state["steps"]] == ["intake", "validate", "gather", "match", "route", "post"]
    assert state["outcome"]["status"] == "cleared" and state["outcome"]["odoo_bill"] == fx["odoo_bill"]["name"]
    gather_step = state["steps"][2]
    assert gather_step["cache_write_tokens"] == 900 and gather_step["cache_read_tokens"] == 900
    assert len(odoo.writes()) == before == 0


def test_missing_evidence_sends_the_invoice_to_a_person(odoo_mode, monkeypatch):
    lazy = FakeClaude(lambda m: response([tool_use("get_supplier", {"abn": brief_fields(m)["supplier_abn"]}, 1)])
                      if len(m) == 1 else response([text_block("That's enough.")]))
    monkeypatch.setattr(gather_mod, "tool_turn", lazy)
    row = eval_odoo.run_invoice(BY_CASE["M3"])
    assert row["got"] is None and row["route"] == "needs_approval"
    assert row["stage"] == "tool use"
    assert "didn't fetch purchase order P00020" in row["reasons"]


def test_a_refusal_in_the_gather_step_sends_the_invoice_to_a_person(odoo_mode, monkeypatch):
    monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(lambda m: response([], stop_reason="refusal")))
    row = eval_odoo.run_invoice(BY_CASE["M1"])
    assert row["got"] is None and row["route"] == "needs_approval" and row["stage"] == "refusal"


def test_the_eval_scores_runs_and_writes_its_report(odoo_mode, tmp_path):
    fixtures = [BY_CASE["M1"], BY_CASE["NM1"], next(f for f in FIXTURES if f["category"] == "clean")]
    results = eval_odoo.run_eval(fixtures, runs=2, workers=2)
    summary = eval_odoo.summarise(fixtures, results, "claude-haiku-5-5")
    assert summary["passed"] and summary["correct_per_run"] == [3, 3] and summary["correct_every_run"] == 3
    assert summary["same_verdict_every_run"] == 3
    assert summary["cost_usd_per_invoice"] > 0 and summary["tokens_per_invoice"]["cache_read_tokens"] > 0
    md, js = eval_odoo.write_report(summary, tmp_path)
    text = md.read_text()
    assert "## Result: PASS" in text and "| Correct per run | 3, 3 of 3 |" in text
    assert "✓ price higher than po" in text and json.loads(js.read_text())["runs"] == 2


# --- the scorer ----------------------------------------------------------------------------------------

def _state(**kw) -> dict:
    base = {"extraction": extraction_from_truth(BY_CASE["M3"]["invoice"]).model_dump(mode="json"),
            "invoice": BY_CASE["M3"]["invoice"], "match": {"exceptions": [{"type": "short_shipped"}]},
            "evidence": {"calls": [], "gaps": [], "turns": 2, "stop": "done"}, "errors": [], "steps": []}
    return base | kw


def test_score_marks_a_missed_mismatch_with_the_matching_stage():
    row = eval_odoo.score(BY_CASE["M3"], _state(match={"exceptions": []}))
    assert not row["correct"] and row["stage"] == "matching"
    assert row["reasons"] == ["expected billed for more than we received, got not flagged"]


def test_score_blames_extraction_when_a_field_was_misread():
    x = extraction_from_truth(BY_CASE["M3"]["invoice"]).model_dump(mode="json")
    x["lines"][0]["quantity"]["value"] = 280.0
    row = eval_odoo.score(BY_CASE["M3"], _state(extraction=x, match={"exceptions": []}))
    assert row["stage"] == "extraction" and row["reasons"] == ["line 1 quantity read as 280.0, expected '300'"]


def test_an_extra_exception_is_correct_but_not_exact():
    row = eval_odoo.score(BY_CASE["M3"], _state(match={"exceptions": [{"type": "short_shipped"}, {"type": "gst_error"}]}))
    assert row["correct"] and not row["exact"]


def test_a_flagged_near_miss_is_wrong():
    row = eval_odoo.score(BY_CASE["NM1"], _state(invoice=BY_CASE["NM1"]["invoice"], extraction=extraction_from_truth(
        BY_CASE["NM1"]["invoice"]).model_dump(mode="json"), match={"exceptions": [{"type": "price_variance"}]}))
    assert not row["correct"] and row["stage"] == "matching"


def test_the_pass_bar_needs_every_mismatch_on_every_run():
    fixtures = [BY_CASE["M1"], BY_CASE["NM1"]]
    good = [{"correct": True, "exact": True, "got": ["price_variance"], "cost_usd": 0.01, "tokens": {"input_tokens": 1}},
            {"correct": True, "exact": True, "got": [], "cost_usd": 0.01, "tokens": {"input_tokens": 1}}]
    missed = [dict(good[0], correct=False, got=[]), good[1]]
    summary = eval_odoo.summarise(fixtures, [good, missed, good], "claude-haiku-5-5")
    assert summary["correct_per_run"] == [2, 1, 2] and summary["correct_every_run"] == 1
    assert summary["missed_mismatches"] == ["ODOO-013"] and not summary["passed"]


def test_report_lists_failures_with_their_reasons():
    fixtures = [BY_CASE["M3"]]
    row = eval_odoo.score(BY_CASE["M3"], _state(match=None, evidence={"calls": [], "turns": 8, "stop": "turn_cap",
                                                                       "gaps": ["fetch the goods receipts for P00020"]}))
    text = eval_odoo.report_markdown(eval_odoo.summarise(fixtures, [[row]], "claude-haiku-5-5"))
    assert "## Result: FAIL" in text
    assert re.search(r"ODOO-023 \(M3\), run 1: tool use: didn't fetch the goods receipts for P00020; "
                     r"stopped at the 8-turn limit\.", text)


# --- the free access check before a paid run -------------------------------------------------------------

def _api_error(cls, status: int):
    import httpx
    return cls("refused", response=httpx.Response(status, request=httpx.Request("GET", "https://api.test")), body=None)


@pytest.mark.parametrize("error,status,says", [
    (llm_mod.anthropic.AuthenticationError, 401, "rejected ANTHROPIC_API_KEY"),
    (llm_mod.anthropic.PermissionDeniedError, 403, "isn't allowed to use claude-haiku-5-5"),
    (llm_mod.anthropic.NotFoundError, 404, "no model called claude-haiku-5-5"),
    (llm_mod.anthropic.InternalServerError, 500, "answered 500"),
])
def test_access_problem_explains_a_refused_model_lookup(monkeypatch, error, status, says):
    class Models:
        def retrieve(self, model):
            raise _api_error(error, status)

    class Client:
        models = Models()

        def with_options(self, **kw):
            return self

    monkeypatch.setattr(llm_mod, "client", lambda: Client())
    assert says in llm_mod.access_problem("claude-haiku-5-5")


def test_access_problem_is_none_when_the_lookup_works(monkeypatch):
    class Client:
        def with_options(self, **kw):
            return self

        class models:
            @staticmethod
            def retrieve(model):
                return {"id": model}

    monkeypatch.setattr(llm_mod, "client", lambda: Client())
    assert llm_mod.access_problem("claude-haiku-5-5") is None


def test_eval_stops_before_any_run_when_the_key_is_refused(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPSMESH_MODEL", "claude-sonnet-5-5")  # main() sets it from --model; restored after the test
    monkeypatch.setattr(eval_odoo, "access_problem", lambda model: "The Claude API rejected ANTHROPIC_API_KEY.")
    monkeypatch.setattr(eval_odoo, "run_eval", lambda *a, **kw: pytest.fail("ran without a working key"))
    assert eval_odoo.main(["--model", "claude-haiku-5-5", "--only", "ODOO-023"]) == 2
    assert "rejected ANTHROPIC_API_KEY" in capsys.readouterr().out


# --- prompt variants: recipe and goal ---------------------------------------------------------------------

def test_the_recipe_prompt_is_the_default_and_the_one_that_was_evaluated():
    # The committed recipe results belong to this exact text. Changing it means running that eval again.
    assert system_prompt() == system_prompt("recipe")
    digest = hashlib.sha256(PROMPTS["recipe"].encode()).hexdigest()
    assert digest == "7f872273c4d08eede0d6d5fdc9ef8692090acc668bd400d8e749783133610edf"


def test_the_goal_prompt_is_the_one_that_was_evaluated():
    digest = hashlib.sha256(PROMPTS["goal"].encode()).hexdigest()
    assert digest == "5e46d1633ffce8effd0d28433a37f4a3230036a05ca520c9381edee3f57d549b"


def test_the_goal_prompt_lists_every_tool_and_gives_no_steps(toolbox):
    goal = PROMPTS["goal"]
    assert re.findall(r"^- (\w+): ", goal, flags=re.M) and \
        set(re.findall(r"^- (\w+): ", goal, flags=re.M)) == {t["name"] for t in toolbox.tool_definitions()}
    assert "Fetch:" not in goal and not re.search(r"^\d\.", goal, flags=re.M)
    for hint in ("ABN printed", "exactly as printed", "quotes", "same invoice number"):
        assert hint in PROMPTS["recipe"] and hint not in goal
    assert "create_draft_bill" not in goal


def test_the_variant_changes_only_the_system_prompt(odoo_mode):
    for variant in ("recipe", "goal"):
        assert eval_odoo.run_invoice(BY_CASE["M3"], prompt=variant)["exact"]
    recipe, goal = [r for r in odoo_mode.requests if len(r["messages"]) == 1]
    assert (recipe["system"], goal["system"]) == (system_prompt("recipe"), system_prompt("goal"))
    assert recipe["tools"] == goal["tools"] and recipe["messages"] == goal["messages"]


def test_a_lazy_agent_fails_with_the_goal_prompt_too(odoo_mode, monkeypatch):
    def no_receipts(messages):
        resp = diligent_agent(messages)
        resp.content = [b for b in resp.content if getattr(b, "name", "") != "get_receipts"]
        return resp
    monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(no_receipts))
    row = eval_odoo.run_invoice(BY_CASE["M3"], prompt="goal")
    assert not row["correct"] and row["got"] is None and row["route"] == "needs_approval"
    assert row["gaps"] == ["fetch the goods receipts for P00020"] and row["stage"] == "tool use"


SUPPLIER, BILL = "get_supplier(abn='76 367 121 947')", "get_vendor_bill(bill_ref='mp-6776')"
PO, BILLS, RECEIPTS = (f"{t}(po_ref='P00020')" for t in ("get_purchase_order", "get_bills_for_po", "get_receipts"))


@pytest.mark.parametrize("calls,gaps,expected", [
    ([SUPPLIER, BILL, PO, BILLS, RECEIPTS], [], {}),
    ([SUPPLIER, BILL, PO, BILLS], [], {"skipped": ["get_receipts"]}),
    ([SUPPLIER, BILL, PO, BILLS], ["fetch the goods receipts for P00020"],
     {"missing": ["fetch the goods receipts for P00020"]}),
    ([SUPPLIER, BILL, PO, BILLS, RECEIPTS, PO], [], {"extra": [PO]}),
    ([SUPPLIER, BILL, PO, BILLS, RECEIPTS, "list_open_bills(supplier=None, limit=50)"], [],
     {"extra": ["list_open_bills(supplier=None, limit=50)"]}),
    ([SUPPLIER, BILL, PO, BILLS, RECEIPTS, "get_receipts(po_ref='P00099') [error]"], [],
     {"extra": ["get_receipts(po_ref='P00099') [error]"], "failed": ["get_receipts(po_ref='P00099') [error]"]}),
])
def test_audit_fetch(calls, gaps, expected):
    audit = eval_odoo.audit_fetch({"tool_calls": calls, "gaps": gaps}, BY_CASE["M3"])
    assert {k: v for k, v in audit.items() if v} == expected


def test_for_an_invoice_with_no_po_any_po_lookup_is_extra():
    inv = BY_CASE["M5"]["invoice"]
    calls = [f"get_supplier(abn='{inv['vendor_abn']}')", f"get_vendor_bill(bill_ref='{inv['invoice_number']}')", PO]
    assert eval_odoo.audit_fetch({"tool_calls": calls}, BY_CASE["M5"]) == {"missing": [], "skipped": [], "extra": [PO], "failed": []}


def test_the_two_prompts_are_reported_separately_and_side_by_side(odoo_mode, monkeypatch, tmp_path):
    fixtures = [BY_CASE["M3"], BY_CASE["M5"]]

    def wasteful(messages):
        resp = diligent_agent(messages)
        if len(messages) == 1:
            resp.content.append(tool_use("list_open_bills", {"supplier": "Moorabool"}, 9))
        return resp
    for variant, policy in (("recipe", diligent_agent), ("goal", wasteful)):
        monkeypatch.setattr(gather_mod, "tool_turn", FakeClaude(policy))
        results = eval_odoo.run_eval(fixtures, runs=2, workers=2, prompt=variant)
        eval_odoo.write_report(eval_odoo.summarise(fixtures, results, "claude-haiku-5-5", variant), tmp_path)
        wrote = eval_odoo.write_comparison("claude-haiku-5-5", fixtures, tmp_path)
        assert (wrote is None) == (variant == "recipe")  # nothing to compare until both exist
    assert {f.name for f in tmp_path.iterdir()} == {
        "claude-haiku-5-5.md", "claude-haiku-5-5.json", "claude-haiku-5-5-goal.md", "claude-haiku-5-5-goal.json",
        "claude-haiku-5-5-prompt-variants.md"}
    text = wrote.read_text()
    assert "| Tool calls per invoice (mean) | 3.50 | 4.50 |" in text
    assert "| Runs with extra or repeated lookups, of 4 | 0 | 4 |" in text
    assert "- ODOO-023 (M3), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='Moorabool')." in text
    assert "goal prompt" in (tmp_path / "claude-haiku-5-5-goal.md").read_text().splitlines()[0]
    assert eval_odoo.write_comparison("claude-haiku-5-5", fixtures[:1], tmp_path) is None  # different invoices


# --- the four hard invoices: brand new, not in Odoo ---------------------------------------------------------

def test_the_answer_key_has_the_hard_invoices_and_their_verdicts():
    assert MANIFEST["new_invoices"] == json.loads(json.dumps(hard_invoices.manifest_entries()))
    assert MANIFEST["counts"]["new_invoices"] == len(HARD) == 4
    assert [(f["case_id"], f["expected_exception"], f["expected_approver"]) for f in HARD] == [
        ("H1", "unknown_vendor", "AP Supervisor"), ("H2", "unknown_vendor", "AP Supervisor"),
        ("H3", "po_not_found", "AP Officer"), ("H4", "po_other_supplier", "AP Supervisor")]
    assert BY_CASE["H2"]["expected_details"] == {"lookalike_vendor": "V1001",
                                                 "bank_details_change": "mentioned on invoice"}
    for fx in HARD:
        assert D(fx["invoice"]["total"]) < load_rules().auto_post_limit  # a miss would be paid with no human touch
        assert is_valid_abn(fx["invoice"]["vendor_abn"])


def test_the_hard_invoices_fit_the_seeded_odoo(toolbox):
    assert eval_odoo.preflight(HARD, toolbox) == []
    unbilled = {p["purchase_order"]: p for p in MANIFEST["unbilled_purchase_orders"]}
    assert unbilled["P00026"]["supplier"]["vendor_id"] == "V1007" and unbilled["P00026"]["receipt_status"] == "full"


def test_preflight_notices_when_a_hard_invoice_no_longer_fits(toolbox):
    h3 = json.loads(json.dumps(BY_CASE["H3"]))
    h3["invoice"]["po_number"] = "P00026"  # exists
    h1 = json.loads(json.dumps(BY_CASE["H1"]))
    h1["invoice"]["vendor_abn"] = BY_CASE["H3"]["invoice"]["vendor_abn"]  # a supplier that is in Odoo
    assert eval_odoo.preflight([h3], toolbox) == ["HARD-03: P00026 should not exist."]
    assert "expected []" in eval_odoo.preflight([h1], toolbox)[0]


def test_the_full_name_of_the_lookalike_finds_nothing_but_a_shorter_one_does(toolbox):
    assert toolbox.call("get_supplier", {"name": "Barwon Polymer Pty Ltd"}).data["matches"] == []
    assert [m["code"] for m in toolbox.call("get_supplier", {"name": "Barwon Polymer"}).data["matches"]] == ["V1001"]


def _searching(*names):
    """An agent that looks up the ABN and invoice number, then searches by these names, one per turn."""
    def policy(messages):
        turn = len(messages) // 2
        if turn == 0:
            return diligent_agent(messages)
        if turn <= len(names):
            return response([tool_use("get_supplier", {"name": names[turn - 1]}, 50 + turn)])
        return response([text_block("Done.")])
    return FakeClaude(policy)


@pytest.mark.parametrize("names,correct,reason", [
    ((), False, "never searched Odoo by name"),
    (("Barwon Polymer Pty Ltd",), False, "searched Odoo for 'Barwon Polymer Pty Ltd' and didn't find it"),
    (("Barwon Polymer Pty Ltd", "Barwon"), True, None),
])
def test_the_lookalike_counts_only_if_the_real_supplier_was_found(odoo_mode, monkeypatch, names, correct, reason):
    monkeypatch.setattr(gather_mod, "tool_turn", _searching(*names))
    row = eval_odoo.run_invoice(BY_CASE["H2"])
    assert row["got"] == ["unknown_vendor"] and row["route"] == "needs_approval"  # never paid, either way
    assert row["correct"] is row["exact"] is correct
    if reason:
        assert row["stage"] == "tool use" and reason in row["reasons"][0] and row["wrong_reason"]
        assert "(wrong reason)" in eval_odoo._cell(row)


def test_a_missed_bank_notice_is_the_wrong_reason(odoo_mode, monkeypatch):
    blind = {**BY_CASE["H2"]["invoice"], "remarks": None}
    monkeypatch.setattr(graph_mod, "run_intake", lambda path, received=None: fake_result(extraction_from_truth(blind)))
    row = eval_odoo.run_invoice(BY_CASE["H2"])
    assert not row["correct"] and (row["stage"], row["reasons"]) == ("extraction", ["missed the notice of new bank details"])


def test_the_json_report_keeps_what_claude_read_on_every_run(odoo_mode, monkeypatch, tmp_path):
    h2, clean = BY_CASE["H2"], next(f for f in FIXTURES if f["category"] == "clean")
    notice = h2["invoice"]["remarks"]
    reads = {h2["file"]: iter([notice, None, "Please note our new payment details."]), clean["file"]: iter([None] * 3)}
    by_file = {fx["file"]: fx["invoice"] for fx in (h2, clean)}
    monkeypatch.setattr(graph_mod, "run_intake", lambda path, received=None: fake_result(
        extraction_from_truth({**by_file[path.name], "remarks": next(reads[path.name])}, confidence=0.91)))
    results = eval_odoo.run_eval([h2, clean], runs=3, workers=1)
    eval_odoo.write_report(eval_odoo.summarise([h2, clean], results, "claude-haiku-5-5"), tmp_path)
    saved = json.loads((tmp_path / "claude-haiku-5-5.json").read_text())["per_invoice"]

    # The same wrong answer twice, but now the report tells a skipped notice from a reworded one.
    assert [r["correct"] for r in saved[0]["runs"]] == [True, False, False]
    assert [r["extraction"]["remarks"] for r in saved[0]["runs"]] == [
        {"value": notice, "confidence": 0.91}, {"value": None, "confidence": 0.91},
        {"value": "Please note our new payment details.", "confidence": 0.91}]
    for inv, fx in zip(saved, (h2, clean)):  # every run, right or wrong, with every field and line
        for run in inv["runs"]:
            x = InvoiceExtraction.model_validate(run["extraction"])
            assert x.invoice_number.value == fx["invoice"]["invoice_number"]
            assert len(x.lines) == len(fx["invoice"]["lines"])


def test_a_pdf_that_could_not_be_read_is_saved_as_null(odoo_mode, monkeypatch):
    def broken(path, received=None):
        raise RuntimeError("the API call failed")
    monkeypatch.setattr(graph_mod, "run_intake", broken)
    row = eval_odoo.run_invoice(BY_CASE["H2"])
    assert row["extraction"] is None and row["stage"] == "extraction" and not row["correct"]


def test_the_right_verdict_sent_to_the_wrong_person_is_wrong():
    match = {"exceptions": [{"type": "po_other_supplier", "details": {"po_number": "P00026", "po_supplier": "V1007"}}]}
    h4 = BY_CASE["H4"]
    assert eval_odoo.wrong_reasons(h4, match, "AP Supervisor", []) == []
    assert eval_odoo.wrong_reasons(h4, match, "AP Officer", []) == [("routing", "sent to AP Officer, expected AP Supervisor")]


def test_the_report_shows_the_hard_invoices_with_their_lookups(odoo_mode, monkeypatch, tmp_path):
    for variant, policy in (("recipe", FakeClaude(diligent_agent)), ("goal", _searching())):
        monkeypatch.setattr(gather_mod, "tool_turn", policy)
        results = eval_odoo.run_eval(HARD, runs=2, workers=2, prompt=variant)
        summary = eval_odoo.summarise(HARD, results, "claude-haiku-5-5", variant)
        assert (summary["hard_correct_every_run"], summary["passed"]) == ((4, True) if variant == "recipe" else (3, False))
        eval_odoo.write_report(summary, tmp_path)
    text = eval_odoo.write_comparison("claude-haiku-5-5", HARD, tmp_path).read_text()
    assert "| Hard invoices correct on every run | 4 of 4 | 3 of 4 |" in text
    assert "| Unknown-supplier runs that searched by name, of 4 | 4 | 0 |" in text
    assert "| goal | ✗ vendor not in master (wrong reason) | ✗ vendor not in master (wrong reason) |" in text
    assert "get_purchase_order(po_ref='P00086') [nothing found]" in text
    assert "**Wrong: missed the lookalike of V1001: never searched Odoo by name.**" in text
    assert "| Runs with a failed lookup, of 8 | 0 | 0 |" in text


def test_the_bar_allows_one_wrong_invoice_only_on_the_full_set():
    assert [eval_odoo.min_correct(n) for n in (1, 4, 26, 27, 31)] == [1, 4, 26, 26, 30]
