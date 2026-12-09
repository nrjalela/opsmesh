"""The Odoo MCP server, checked offline against an in-memory Odoo (tests/fake_odoo.py).

Covers the agent call policy (reads and draft vendor bills only), each tool's output,
clear errors instead of tracebacks, and that create_draft_bill sends exactly one create
and nothing that could post, confirm or pay.
"""

from __future__ import annotations

import asyncio
import json
import xmlrpc.client
from datetime import date

import pytest
from mcp import Client

from opsmesh.config import ROOT
from opsmesh.erp.odoo_client import CallNotAllowed, OdooClient, OdooError, OdooSettings, agent_policy
from opsmesh.mcp import odoo_server
from opsmesh.mcp.odoo_tools import DraftLine, OdooTools
from tests.fake_odoo import FakeOdoo, matches

SETTINGS = OdooSettings("http://odoo.test", "opsmesh", "opsmesh-agent", "not-a-real-password")
TOOL_NAMES = {"get_purchase_order", "get_receipts", "get_vendor_bill", "get_bills_for_po", "list_open_bills",
              "get_supplier", "create_draft_bill"}


def client_for(odoo: FakeOdoo) -> OdooClient:
    return OdooClient(SETTINGS, policy=agent_policy, common=odoo.common, models=odoo.models)


def call(odoo: FakeOdoo, tool: str, args: dict, factory=None):
    """Call one tool through a real MCP client session, in process."""
    async def go():
        async with Client(odoo_server.build_server(factory or (lambda: client_for(odoo)))) as c:
            return await c.call_tool(tool, args)
    return asyncio.run(go())


def ok(odoo: FakeOdoo, tool: str, args: dict) -> dict:
    result = call(odoo, tool, args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def error(odoo: FakeOdoo, tool: str, args: dict, factory=None) -> str:
    result = call(odoo, tool, args, factory)
    assert result.is_error
    text = result.content[0].text
    assert "Traceback" not in text and 'File "' not in text
    return text


@pytest.fixture
def odoo() -> FakeOdoo:
    return FakeOdoo()


# --- the call policy --------------------------------------------------------------------------------

BILL = {"move_type": "in_invoice", "partner_id": 1, "invoice_line_ids": []}


@pytest.mark.parametrize("model", ["purchase.order", "account.move", "stock.picking", "res.partner"])
def test_policy_allows_reads_on_business_models(model):
    for method in ("search", "search_read", "search_count", "read"):
        agent_policy(model, method, ([],), {})


@pytest.mark.parametrize("model,method", [
    ("account.move", "action_post"), ("account.move", "write"), ("account.move", "unlink"),
    ("account.move", "button_draft"), ("account.move", "action_register_payment"),
    ("account.move", "copy"), ("purchase.order", "button_confirm"), ("purchase.order", "write"),
    ("stock.picking", "button_validate"), ("account.payment", "create"), ("account.payment.register", "create"),
    ("res.partner", "create"), ("res.users", "write"),
])
def test_policy_refuses_everything_that_changes_the_books(model, method):
    with pytest.raises(CallNotAllowed):
        agent_policy(model, method, ([1], {}), {})


@pytest.mark.parametrize("model", ["res.users", "ir.config_parameter", "account.payment", "hr.employee"])
def test_policy_refuses_reads_outside_the_allowlist(model):
    with pytest.raises(CallNotAllowed, match="isn't allowed"):
        agent_policy(model, "search_read", ([],), {})


def test_policy_allows_creating_a_vendor_bill():
    agent_policy("account.move", "create", (dict(BILL),), {})
    agent_policy("account.move", "create", ([dict(BILL), dict(BILL)],), {})


@pytest.mark.parametrize("move_type", ["out_invoice", "out_refund", "in_refund", "entry", "in_receipt", None, ""])
def test_policy_create_requires_move_type_in_invoice(move_type):
    vals = dict(BILL, move_type=move_type)
    with pytest.raises(CallNotAllowed, match="in_invoice"):
        agent_policy("account.move", "create", (vals,), {})


def test_policy_create_without_move_type_is_refused():
    vals = {k: v for k, v in BILL.items() if k != "move_type"}
    with pytest.raises(CallNotAllowed, match="in_invoice"):
        agent_policy("account.move", "create", (vals,), {})


def test_policy_create_refuses_a_batch_with_one_wrong_move_type():
    with pytest.raises(CallNotAllowed):
        agent_policy("account.move", "create", ([dict(BILL), dict(BILL, move_type="out_invoice")],), {})


def test_policy_create_reads_vals_list_keyword_too():
    with pytest.raises(CallNotAllowed):
        agent_policy("account.move", "create", (), {"vals_list": [dict(BILL, move_type="entry")]})
    agent_policy("account.move", "create", (), {"vals_list": [dict(BILL)]})


@pytest.mark.parametrize("field,value", [
    ("state", "posted"), ("auto_post", "at_date"), ("payment_state", "paid"), ("name", "BILL/26-27/12/0001"),
    ("posted_before", True), ("checked", True),
])
def test_policy_create_refuses_posting_and_payment_fields(field, value):
    with pytest.raises(CallNotAllowed, match="drafts only"):
        agent_policy("account.move", "create", (dict(BILL, **{field: value}),), {})


@pytest.mark.parametrize("args", [(), (None,), ("text",), ([],), ([1, 2],)])
def test_policy_create_refuses_malformed_values(args):
    with pytest.raises(CallNotAllowed):
        agent_policy("account.move", "create", args, {})


def test_refused_calls_never_reach_odoo(odoo):
    client = client_for(odoo)
    for model, method, args in [("account.move", "action_post", ([10],)), ("account.move", "write", ([10], {})),
                                ("account.move", "create", (dict(BILL, move_type="out_invoice"),))]:
        with pytest.raises(CallNotAllowed):
            client.call(model, method, *args)
    assert odoo.calls == []


# --- tools ------------------------------------------------------------------------------------------

def test_server_lists_seven_tools_with_the_right_hints(odoo):
    async def go():
        async with Client(odoo_server.build_server(lambda: client_for(odoo))) as c:
            return (await c.list_tools()).tools
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == TOOL_NAMES
    for name in TOOL_NAMES - {"create_draft_bill"}:
        assert tools[name].annotations.read_only_hint is True
    create = tools["create_draft_bill"].annotations
    assert create.read_only_hint is False and create.destructive_hint is False
    assert all(t.description and t.output_schema for t in tools.values())
    assert odoo.calls == []  # listing tools doesn't touch Odoo


def test_get_purchase_order(odoo):
    po = ok(odoo, "get_purchase_order", {"po_ref": " p00020 "})
    assert po["po"] == "P00020" and po["status"] == "purchase"
    assert po["supplier"] == {"name": "Moorabool Pallets Pty Ltd", "abn": "76 367 121 947", "code": "V1007"}
    assert po["amount_total"] == "7920.00"
    assert len(po["lines"]) == 1  # the section heading is skipped
    line = po["lines"][0]
    assert line == {"line": 1, "product_code": "PAL-AUS-STD", "description": "Timber pallet 1165x1165 standard",
                    "unit": "Units", "quantity_ordered": "300", "unit_price": "24.00", "taxes": ["10% GST"],
                    "quantity_received": "280", "quantity_billed": "0", "subtotal": "7200.00",
                    "billed_on": "received quantity"}


def test_service_po_lines_bill_on_ordered_quantity(odoo):
    line = ok(odoo, "get_purchase_order", {"po_ref": "P00018"})["lines"][0]
    assert line["billed_on"] == "ordered quantity" and line["description"] == "Freight, Nov run"


def test_get_purchase_order_not_found(odoo):
    assert "PO 'P00099' not found" in error(odoo, "get_purchase_order", {"po_ref": "P00099"})


@pytest.mark.parametrize("ref", ["", "   ", "P%", "P0002_", "x" * 65, "P00020'; drop", "*"])
def test_bad_references_are_refused_before_odoo(odoo, ref):
    assert "doesn't look right" in error(odoo, "get_purchase_order", {"po_ref": ref})
    assert odoo.calls == []


def test_get_receipts(odoo):
    rec = ok(odoo, "get_receipts", {"po_ref": "P00020"})
    assert rec["lines"][0]["quantity_received"] == "280"
    assert rec["lines"][0]["quantity_still_expected"] == "20"
    assert rec["lines"][0]["receipt_required"] is True
    done, open_ = rec["receipts"]
    assert done["receipt"] == "WH/IN/00018" and done["status"] == "done"
    assert done["note"] == "20 of 300 pallets rejected at the dock: broken bearers."
    assert done["lines"] == [{"line": 1, "product_code": "PAL-AUS-STD", "quantity": "280"}]
    assert open_["status"] == "assigned" and open_["lines"][0]["quantity"] == "20"


def test_services_are_not_receipted(odoo):
    rec = ok(odoo, "get_receipts", {"po_ref": "P00018"})
    assert rec["lines"][0]["receipt_required"] is False and rec["receipts"] == []


def test_get_vendor_bill_flags_duplicate_supplier_invoice_numbers(odoo):
    found = ok(odoo, "get_vendor_bill", {"bill_ref": "inv-003789"})
    assert [m["bill"] for m in found["matches"]] == ["BILL/26-27/10/0010", "BILL/26-27/10/0012"]
    assert "may be a duplicate" in found["warning"]
    first = found["matches"][0]
    assert first["purchase_orders"] == ["P00011"] and first["odoo_duplicate_warning"] == ["BILL/26-27/10/0012"]
    assert first["amount_total"] == "8112.50" and first["supplier_reference"] == "INV-003789"
    assert len(first["lines"]) == 1  # the tax line is not a bill line
    assert first["lines"][0] == {"product_code": "SHT-BC-1200", "description": "B/C double-wall sheet 1200x1000",
                                      "unit": "Units", "quantity": "2500", "unit_price": "2.95",
                                      "subtotal": "7375.00", "taxes": ["10% GST"], "po": "P00011", "po_line": 1}


def test_get_vendor_bill_by_odoo_number(odoo):
    found = ok(odoo, "get_vendor_bill", {"bill_ref": "BILL/26-27/11/0008"})
    assert len(found["matches"]) == 1 and found["warning"] is None
    assert found["matches"][0]["payment_status"] == "partial" and found["matches"][0]["purchase_orders"] == []


def test_get_vendor_bill_not_found(odoo):
    assert "No vendor bill matches 'INV-999999'" in error(odoo, "get_vendor_bill", {"bill_ref": "INV-999999"})


def test_get_bills_for_po_lists_every_state(odoo):
    found = ok(odoo, "get_bills_for_po", {"po_ref": "p00011"})
    assert found["po"] == "P00011" and found["supplier"] == "Surf Coast Corrugated Pty Ltd"
    got = [(b["bill"], b["kind"], b["status"], b["payment_status"], b["linked_by"]) for b in found["bills"]]
    assert got == [
        ("BILL/26-27/10/0003", "vendor bill", "posted", "paid", "source document only"),
        ("BILL/26-27/10/0010", "vendor bill", "posted", "not_paid", "PO lines"),
        ("BILL/26-27/10/0011", "vendor bill", "cancel", "not_paid", "source document only"),
        ("BILL/26-27/10/0012", "vendor bill", "posted", "not_paid", "PO lines"),
        ("RBILL/26-27/11/0001", "vendor credit note", "posted", "not_paid", "PO lines"),
    ]
    paid = found["bills"][0]
    assert paid == {"bill": "BILL/26-27/10/0003", "odoo_id": 3, "kind": "vendor bill",
                    "supplier_reference": "INV-003779", "invoice_date": "2026-10-12", "due_date": "2026-11-30",
                    "status": "posted", "status_label": "Posted", "payment_status": "paid",
                    "payment_status_label": "Paid", "currency": "AUD", "amount_untaxed": "1000.00",
                    "amount_tax": "100.00", "amount_total": "1100.00", "amount_due": "0.00",
                    "created_by": "Administrator", "linked_by": "source document only", "lines": []}


def test_get_bills_for_po_shows_each_bills_lines_against_the_po(odoo):
    bills = {b["bill"]: b for b in ok(odoo, "get_bills_for_po", {"po_ref": "P00011"})["bills"]}
    assert bills["BILL/26-27/10/0010"]["lines"] == [
        {"po_line": 1, "product_code": "SHT-BC-1200", "quantity": "2500", "unit_price": "2.95"}]
    assert bills["RBILL/26-27/11/0001"]["lines"] == [
        {"po_line": 1, "product_code": "SHT-BC-1200", "quantity": "33.9", "unit_price": "2.95"}]
    assert bills["BILL/26-27/10/0003"]["lines"] == []  # linked by source document only, no product lines


def test_get_bills_for_po_line_on_another_po_has_no_line_number(odoo):
    # A bill matched to P00011 that also carries a line from P00020: that line isn't on this PO.
    odoo.records["account.move.line"][205] = dict(odoo.records["account.move.line"][201], move_id=[10, "x"],
                                                  purchase_line_id=[34, "P00020"], product_id=[14, "PAL"])
    lines = next(b for b in ok(odoo, "get_bills_for_po", {"po_ref": "P00011"})["bills"] if b["odoo_id"] == 10)["lines"]
    assert [ln["po_line"] for ln in lines] == [1, None]


def test_get_bills_for_po_totals_count_posted_documents_only(odoo):
    found = ok(odoo, "get_bills_for_po", {"po_ref": "P00011"})
    # 1,000 + 7,375 + 7,375 posted bills, less the 100 credit note; the cancelled 500 doesn't count.
    assert found["posted_net_untaxed"] == "15650.00"
    # Owed: 8,112.50 twice (the paid bill owes nothing), less 110 of unused credit.
    assert found["net_amount_due"] == "16115.00"
    assert found["po_amount_untaxed"] == "7375.00"


def test_get_bills_for_po_warns_on_duplicates_and_overbilling(odoo):
    warnings = ok(odoo, "get_bills_for_po", {"po_ref": "P00011"})["warnings"]
    assert warnings == [
        "Supplier invoice number INV-003789 is on 2 bills (BILL/26-27/10/0010, BILL/26-27/10/0012). "
        "This may be a duplicate.",
        "Posted bills come to 15650.00 ex GST, 8275.00 more than the PO total of 7375.00.",
    ]  # the cancelled INV-003788 isn't part of either


def test_get_bills_for_po_with_no_bills_yet(odoo):
    found = ok(odoo, "get_bills_for_po", {"po_ref": "P00020"})
    assert found["bills"] == [] and found["warnings"] == []
    assert found["posted_net_untaxed"] == found["net_amount_due"] == "0.00"


def test_get_bills_for_po_includes_drafts_but_not_in_totals(odoo):
    _draft(odoo, lines=[{"po_line": 1, "quantity": "280"}], bill_ref="MPL-2290")
    found = ok(odoo, "get_bills_for_po", {"po_ref": "P00020"})
    (bill,) = found["bills"]
    assert (bill["bill"], bill["status"], bill["created_by"]) == ("/", "draft", "OpsMesh Agent")
    assert bill["amount_untaxed"] == "6720.00" and bill["supplier_reference"] == "MPL-2290"
    assert found["posted_net_untaxed"] == "0.00"


def test_get_bills_for_po_is_read_only(odoo):
    ok(odoo, "get_bills_for_po", {"po_ref": "P00011"})
    assert odoo.calls and odoo.writes() == []


def test_get_bills_for_po_errors(odoo):
    assert "PO 'P00099' not found" in error(odoo, "get_bills_for_po", {"po_ref": "P00099"})
    assert "doesn't look right" in error(odoo, "get_bills_for_po", {"po_ref": "P%"})


# --- get_supplier (reads res.partner only; no change to the allowlist) ------------------------------

@pytest.mark.parametrize("abn", ["76 367 121 947", "76367121947", " 76367121947 "])
def test_get_supplier_by_abn(odoo, abn):
    found = ok(odoo, "get_supplier", {"abn": abn})
    assert found["query"] == "76 367 121 947"
    assert found["matches"] == [{
        "name": "Moorabool Pallets Pty Ltd", "abn": "76 367 121 947", "code": "V1007",
        "email": "accounts@mooraboolpallets.example", "payment_terms": "Net 30 days",
        "address": ["14 Mill Rd", "Batesford Victoria (AU) 3213"], "active": True}]
    assert found["message"] == "1 supplier(s) with ABN 76 367 121 947."


def test_get_supplier_unknown_abn_is_an_empty_answer_not_an_error(odoo):
    found = ok(odoo, "get_supplier", {"abn": "90 551 661 605"})
    assert found["matches"] == [] and found["message"] == "No supplier in Odoo has ABN 90 551 661 605."


def test_get_supplier_by_name(odoo):
    found = ok(odoo, "get_supplier", {"name": "surf  coast"})
    assert [m["code"] for m in found["matches"]] == ["V1002"] and found["query"] == "surf coast"


def test_get_supplier_shows_archived_suppliers_as_inactive(odoo):
    found = ok(odoo, "get_supplier", {"abn": "51 824 753 556"})
    assert found["matches"][0]["active"] is False
    assert "Archived (not active): Barwon Fasteners Pty Ltd." in found["message"]


@pytest.mark.parametrize("args,text", [
    ({}, "Give the supplier's ABN or name."),
    ({"abn": "7636712194"}, "doesn't look right"),
    ({"abn": "ABN 76367121947"}, "doesn't look right"),
    ({"name": "%"}, "no % or _ wildcards"),
    ({"name": "Moorabool_Pallets"}, "no % or _ wildcards"),
    ({"name": "x"}, "2 to 100 characters"),
])
def test_get_supplier_refuses_bad_input_before_calling_odoo(odoo, args, text):
    assert text in error(odoo, "get_supplier", args)
    assert odoo.calls == []


def test_get_supplier_reads_only_res_partner(odoo):
    ok(odoo, "get_supplier", {"abn": "76367121947"})
    assert {(model, method) for model, method, *_ in odoo.calls} == {("res.partner", "search_read")}
    assert odoo.writes() == []


def test_agent_policy_still_refuses_supplier_changes():
    for method in ("write", "create", "unlink"):
        with pytest.raises(CallNotAllowed):
            agent_policy("res.partner", method, ([1], {"vat": "11 111 111 111"}), {})


def test_list_open_bills_skips_paid_bills_and_credit_notes(odoo):
    found = ok(odoo, "list_open_bills", {})
    refs = {b["supplier_reference"] for b in found["bills"]}
    assert refs == {"INV-003789", "MPL-2211", "CBF-0412"}  # not the paid INV-003779 or credit note CN-77
    assert found["total_open"] == found["shown"] == 4 and found["supplier"] is None


@pytest.mark.parametrize("supplier", ["Surf Coast", "surf coast corrugated pty ltd", "V1002", "27 591 768 909",
                                      "27591768909"])
def test_list_open_bills_for_one_supplier(odoo, supplier):
    found = ok(odoo, "list_open_bills", {"supplier": supplier})
    assert found["supplier"]["code"] == "V1002"
    assert {b["bill"] for b in found["bills"]} == {"BILL/26-27/10/0010", "BILL/26-27/10/0012"}


def test_list_open_bills_limit_keeps_the_total(odoo):
    found = ok(odoo, "list_open_bills", {"limit": 1})
    assert found["shown"] == 1 and found["total_open"] == 4


def test_list_open_bills_ambiguous_or_unknown_supplier(odoo):
    assert "matches 3 suppliers" in error(odoo, "list_open_bills", {"supplier": "Pty"})
    assert "No supplier matches 'Acme'" in error(odoo, "list_open_bills", {"supplier": "Acme"})


@pytest.mark.parametrize("limit", [0, 201])
def test_list_open_bills_limit_is_bounded(odoo, limit):
    error(odoo, "list_open_bills", {"limit": limit})


# --- create_draft_bill ------------------------------------------------------------------------------

def _draft(odoo: FakeOdoo, **args) -> dict:
    return ok(odoo, "create_draft_bill", {"po_ref": "P00020", **args})


def test_create_draft_bill_sends_one_create_and_nothing_else(odoo):
    out = _draft(odoo, lines=[{"po_line": 1, "quantity": "280"}], bill_ref="MPL-2290", invoice_date="2026-11-12")
    writes = odoo.writes()
    assert len(writes) == 1
    model, method, args, kwargs = writes[0]
    assert (model, method, kwargs) == ("account.move", "create", {})
    vals = args[0]
    assert vals["move_type"] == "in_invoice" and vals["partner_id"] == 1 and vals["invoice_origin"] == "P00020"
    assert vals["ref"] == "MPL-2290" and vals["invoice_date"] == "2026-11-12"
    assert not {"state", "auto_post", "payment_state", "name"} & vals.keys()
    (_, _, line), = vals["invoice_line_ids"]
    assert line == {"product_id": 14, "name": "Timber pallet 1165x1165 standard", "quantity": 280.0,
                    "price_unit": 24.0, "tax_ids": [(6, 0, [1])], "purchase_line_id": 34}

    bill = out["bill"]
    assert bill["status"] == "draft" and bill["created_by"] == "OpsMesh Agent"
    assert bill["amount_untaxed"] == "6720.00" and bill["purchase_orders"] == ["P00020"]
    assert out["warnings"] == [] and "DRAFT" in out["message"]


def test_create_draft_bill_warns_but_still_drafts(odoo):
    out = _draft(odoo, lines=[{"po_line": 1, "quantity": 300, "unit_price": "24.48"}], bill_ref="INV-003789")
    warnings = " | ".join(out["warnings"])
    assert "2.00% above the PO price 24.00" in warnings
    assert "only 280 received and not yet billed" in warnings
    assert out["bill"]["status"] == "draft"
    # INV-003789 belongs to a different supplier, so it's not a duplicate for Moorabool Pallets.
    assert "duplicate" not in warnings


def test_create_draft_bill_warns_on_a_reused_invoice_number(odoo):
    out = ok(odoo, "create_draft_bill", {"po_ref": "P00011", "bill_ref": "inv-003789",
                                         "lines": [{"po_line": 1, "quantity": 1}]})
    assert any("BILL/26-27/10/0010, BILL/26-27/10/0012" in w and "duplicate" in w for w in out["warnings"])


def test_create_draft_bill_on_services_compares_to_ordered(odoo):
    out = ok(odoo, "create_draft_bill", {"po_ref": "P00018", "lines": [{"po_line": 1, "quantity": 9}]})
    assert any("only 8 ordered and not yet billed" in w for w in out["warnings"])


def test_create_draft_bill_price_below_po_is_not_a_warning(odoo):
    assert _draft(odoo, lines=[{"po_line": 1, "quantity": 100, "unit_price": "23.50"}])["warnings"] == []


@pytest.mark.parametrize("args,message", [
    ({"lines": []}, ""),
    ({"lines": [{"po_line": 2, "quantity": 1}]}, "has 1 line(s); there's no line 2"),
    ({"lines": [{"po_line": 1, "quantity": 0}]}, ""),
    ({"lines": [{"po_line": 1, "quantity": -5}]}, ""),
    ({"lines": [{"po_line": 1, "quantity": 1, "unit_price": "-1"}]}, ""),
    ({"lines": [{"po_line": 0, "quantity": 1}]}, ""),
    ({"lines": [{"po_line": 1, "quantity": "1.23456"}]}, ""),
    ({"lines": [{"po_line": 1, "quantity": 1, "account_id": 7}]}, ""),
    ({"lines": [{"po_line": 1, "quantity": 1}, {"po_line": 1, "quantity": 2}]}, "appears more than once"),
    ({"lines": [{"po_line": 1, "quantity": 1}], "invoice_date": "2099-01-01"}, "is in the future"),
    ({"lines": [{"po_line": 1, "quantity": 1}], "invoice_date": "12/11/2026"}, ""),
    ({"lines": [{"po_line": 1, "quantity": 1}], "bill_ref": "INV%"}, "doesn't look right"),
    ({"po_ref": "P00031", "lines": [{"po_line": 1, "quantity": 1}]}, "Only confirmed purchase orders"),
    ({"po_ref": "P00099", "lines": [{"po_line": 1, "quantity": 1}]}, "not found"),
])
def test_create_draft_bill_rejects_bad_input_without_creating(odoo, args, message):
    text = error(odoo, "create_draft_bill", {"po_ref": "P00020", **args})
    assert message in text
    assert odoo.writes() == []


def test_create_draft_bill_ignores_a_smuggled_status(odoo):
    out = _draft(odoo, lines=[{"po_line": 1, "quantity": 1}], state="posted", auto_post="at_date")
    (_, _, args, _), = odoo.writes()
    assert "state" not in args[0] and "auto_post" not in args[0]
    assert out["bill"]["status"] == "draft"


def test_create_draft_bill_too_many_lines(odoo):
    lines = [{"po_line": n, "quantity": 1} for n in range(1, 52)]
    error(odoo, "create_draft_bill", {"po_ref": "P00020", "lines": lines})
    assert odoo.writes() == []


def test_create_draft_bill_refuses_to_report_success_if_odoo_did_not_keep_it_draft(odoo):
    odoo.created_state = "posted"
    assert "isn't a plain draft" in error(odoo, "create_draft_bill",
                                          {"po_ref": "P00020", "lines": [{"po_line": 1, "quantity": 1}]})


def test_tools_layer_checks_dates_against_today(odoo):
    tools = OdooTools(lambda: client_for(odoo))
    with pytest.raises(OdooError, match="future"):
        tools.create_draft_bill("P00020", [DraftLine(po_line=1, quantity=1)], invoice_date=date(2026, 12, 6),
                                today=date(2026, 12, 5))
    out = tools.create_draft_bill("P00020", [DraftLine(po_line=1, quantity=1)], invoice_date=date(2026, 12, 5),
                                  today=date(2026, 12, 5))
    assert out.bill.status == "draft"


# --- failures come back as plain messages -----------------------------------------------------------

def test_odoo_down(odoo):
    odoo.down = True
    assert "Can't reach Odoo at http://odoo.test" in error(odoo, "get_purchase_order", {"po_ref": "P00020"})


def test_login_rejected(odoo):
    odoo.uid = False
    assert "rejected the login for 'opsmesh-agent'" in error(odoo, "list_open_bills", {})


def test_missing_settings(odoo):
    def factory():
        raise OdooError("Set ODOO_AGENT_PASSWORD in .env (see .env.example).")
    assert "Set ODOO_AGENT_PASSWORD in .env" in error(odoo, "get_receipts", {"po_ref": "P00020"}, factory)


def test_odoo_fault_shows_only_the_message(odoo):
    odoo.fault = xmlrpc.client.Fault(1, "Traceback (most recent call last):\n  File \"/opt/odoo/x.py\", line 9\n"
                                        "odoo.exceptions.AccessError: You are not allowed to access 'Journal Entry'.")
    text = error(odoo, "get_vendor_bill", {"bill_ref": "INV-003789"})
    assert text.endswith("Odoo refused the request: You are not allowed to access 'Journal Entry'.")


def test_odoo_user_error_shows_only_the_message(odoo):
    odoo.fault = xmlrpc.client.Fault(2, "warning -- UserError\n\nThe partner has no payment terms.")
    assert error(odoo, "get_vendor_bill", {"bill_ref": "X1"}).endswith("The partner has no payment terms.")


def test_unexpected_errors_are_generic(odoo):
    odoo.fault = KeyError("secret internal detail")
    text = error(odoo, "get_purchase_order", {"po_ref": "P00020"})
    assert "Details are in its log" in text and "secret internal detail" not in text


def test_lost_connection_mid_call(odoo):
    client = client_for(odoo)
    client.connect()
    odoo.down = True
    assert "Lost the connection to Odoo" in error(odoo, "get_purchase_order", {"po_ref": "P00020"}, lambda: client)


# --- the fake itself, and the project's .mcp.json ---------------------------------------------------

def test_fake_domains_follow_odoo_prefix_rules():
    rec = {"state": "posted", "payment_state": "paid", "partner_id": [2, "Surf"]}
    assert matches(rec, [("partner_id", "=", 2), "|", ("state", "=", "draft"), ("state", "=", "posted")])
    assert not matches(rec, ["|", ("state", "=", "draft"), "&", ("state", "=", "posted"),
                             ("payment_state", "in", ["not_paid"])])


def test_mcp_json_registers_the_server_from_the_repo_root():
    config = json.loads((ROOT / ".mcp.json").read_text())
    server = config["mcpServers"]["odoo"]
    assert server["type"] == "stdio"
    assert server["command"] == ".venv/bin/python"  # relative to the repo root, where Claude Code starts
    assert server["args"] == ["-m", "opsmesh.mcp.odoo_server"]
    assert "env" not in server  # credentials come from .env, never from this checked-in file
    assert "/Users/" not in json.dumps(config)
    assert callable(odoo_server.main)
