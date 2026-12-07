"""The Odoo seed plan, checked offline: right counts, identical on every run, and every
planted case behaves as labelled when the real match engine and tolerances judge it."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from opsmesh.config import load_tolerances
from opsmesh.engine.master import MasterData
from opsmesh.engine.matching import match_invoice
from opsmesh.engine.models import (
    GoodsReceipt, GRLine, InvoiceDocument, InvoiceLine, LedgerLine, POLine, PostedInvoice, PurchaseOrder, Vendor,
)
from opsmesh.engine.money import cents
from scripts.seed_odoo import (
    AGENT_NO_DELETE_MODEL, LAST_DATE, Plan, agent_no_delete_domain, build_plan,
)


@pytest.fixture(scope="module")
def plan() -> Plan:
    return build_plan()


def _po_number(key: str) -> str:
    return key.removeprefix("PO")  # the engine compares PO numbers by their digits


def _engine_master(plan: Plan) -> MasterData:
    vendors = [Vendor(vendor_id=s.vendor_id, name=s.name, abn=s.abn, payment_terms=s.terms, category="Supplier",
                      email=s.email, address=[s.street, f"{s.city} {s.state} {s.zip}"]) for s in plan.suppliers]
    pos, grs = [], []
    for po in plan.purchase_orders:
        pos.append(PurchaseOrder(
            po_number=_po_number(po.key), vendor_id=po.vendor_id, order_date=po.order_date, buyer="Buyer",
            lines=[POLine(line_no=n, item_code=ln.code, description=plan.product(ln.code).name, quantity=ln.qty,
                          uom=plan.product(ln.code).uom, unit_price=ln.price,
                          line_type=plan.product(ln.code).line_type)
                   for n, ln in enumerate(po.lines, start=1)],
        ))
        received = [GRLine(po_line=n, quantity=ln.received) for n, ln in enumerate(po.lines, start=1) if ln.received]
        if received:
            grs.append(GoodsReceipt(gr_number=f"GR-{po.key}", po_number=_po_number(po.key),
                                    receipt_date=po.receipt_date, lines=received))
    return MasterData(vendors=vendors, purchase_orders=pos, goods_receipts=grs, ledger=[])


def _engine_results(plan: Plan) -> dict[str, list[str]]:
    """Match every bill in posting order, each against the bills posted before it."""
    tol, master = load_tolerances(), _engine_master(plan)
    out = {}
    for bill in plan.bills_in_posting_order():
        supplier = plan.supplier(bill.vendor_id)
        lines = [InvoiceLine(description=plan.product(ln.code).name, item_code=ln.code, po_line=ln.po_line,
                             quantity=ln.qty, uom=plan.product(ln.code).uom, unit_price=ln.price,
                             amount=cents(ln.qty * ln.price), gst_applicable=True) for ln in bill.lines]
        doc = InvoiceDocument(vendor_name=supplier.name, vendor_abn=supplier.abn, invoice_number=bill.ref,
                              invoice_date=bill.invoice_date, po_number=bill.po_key, lines=lines,
                              subtotal=bill.subtotal, gst_amount=bill.total - bill.subtotal, total=bill.total)
        out[bill.key] = [e.value for e in match_invoice(doc, master, tol).exception_types]
        master.ledger.append(PostedInvoice(
            document_number=bill.key, vendor_id=bill.vendor_id, invoice_number=bill.ref,
            invoice_date=bill.invoice_date, posted_date=bill.invoice_date,
            po_number=_po_number(bill.po_key) if bill.po_key else None, total=bill.total,
            lines=[LedgerLine(po_line=ln.po_line, quantity=ln.qty) for ln in bill.lines if ln.po_line],
        ))
    return out


# --- shape ------------------------------------------------------------------------------------

def test_plan_is_identical_on_every_run(plan):
    assert build_plan() == plan


def test_counts(plan):
    assert len(plan.suppliers) == 8
    assert len(plan.products) == 20
    assert len(plan.purchase_orders) == 30
    assert len(plan.bills) == 27
    statuses = [po.receipt_status for po in plan.purchase_orders]
    assert statuses.count("full") == 22
    assert statuses.count("partial") == 3
    assert statuses.count("not received") == 3
    assert statuses.count("service (no receipt)") == 2


def test_every_supplier_and_product_is_used(plan):
    assert {po.vendor_id for po in plan.purchase_orders} == {s.vendor_id for s in plan.suppliers}
    assert {ln.code for po in plan.purchase_orders for ln in po.lines} == {p.code for p in plan.products}


def test_six_mismatches_and_three_near_misses(plan):
    by_category = {c.id: c.category for c in plan.cases}
    assert by_category == {
        "M1": "mismatch", "M2": "mismatch", "M3": "mismatch", "M4": "mismatch", "M5": "mismatch", "M6": "mismatch",
        "NM1": "near_miss_clean", "NM2": "near_miss_clean", "NM3": "near_miss_clean",
    }
    assert all(c.should_flag == (c.expected_exception is not None) for c in plan.cases)


def test_dates_are_in_order_and_not_in_the_future(plan):
    for po in plan.purchase_orders:
        if po.receipt_date:
            assert po.order_date < po.receipt_date <= LAST_DATE
    for bill in plan.bills:
        assert bill.invoice_date <= LAST_DATE
        if bill.po_key:
            po = plan.po(bill.po_key)
            assert bill.invoice_date > po.order_date
            if po.receipt_date:
                assert bill.invoice_date >= po.receipt_date


def test_supplier_invoice_numbers_rise_with_date(plan):
    for s in plan.suppliers:
        refs = [b.ref for b in plan.bills_in_posting_order() if b.vendor_id == s.vendor_id and b.case_id != "M6"]
        assert refs == sorted(refs) and len(set(refs)) == len(refs)


def test_only_the_planted_duplicate_shares_a_number_or_total(plan):
    """Odoo's own duplicate warning fires on the same ref, or on the same supplier + date + total."""
    seen_ref, seen_total = {}, {}
    for bill in plan.bills_in_posting_order():
        k_ref = (bill.vendor_id, bill.ref)
        k_total = (bill.vendor_id, bill.invoice_date, bill.total)
        if bill.case_id == "M6":
            assert k_ref in seen_ref and k_total in seen_total
            continue
        assert k_ref not in seen_ref and k_total not in seen_total
        seen_ref[k_ref] = seen_total[k_total] = bill.key


# --- the planted numbers, against config/tolerances.yaml -----------------------------------------

def _price_case(plan, case_id):
    case = next(c for c in plan.cases if c.id == case_id)
    bill = plan.bill(case.bill_key)
    bl = bill.lines[case.line - 1]
    pl = plan.po(bill.po_key).lines[bl.po_line - 1]
    variance = bl.price - pl.price
    return variance / pl.price, cents(variance * bl.qty)


def test_price_cases_sit_where_intended(plan):
    tol = load_tolerances().price
    pct, over = _price_case(plan, "M1")
    assert pct > tol.pct and over <= tol.abs_per_line  # breaks the % limit only
    pct, over = _price_case(plan, "M2")
    assert pct <= tol.pct and over > tol.abs_per_line  # breaks the $ cap only
    pct, over = _price_case(plan, "NM1")
    assert D("0.0185") < pct <= tol.pct and over <= tol.abs_per_line  # about 1.9%
    pct, over = _price_case(plan, "NM2")
    assert pct <= tol.pct and tol.abs_per_line - 1 < over <= tol.abs_per_line  # within $1 of the cap


def test_quantity_cases_sit_where_intended(plan):
    def line(case_id):
        case = next(c for c in plan.cases if c.id == case_id)
        bill = plan.bill(case.bill_key)
        bl = bill.lines[case.line - 1]
        return bl, plan.po(bill.po_key).lines[bl.po_line - 1]

    bl, pl = line("M3")
    assert 0 < pl.received < bl.qty
    bl, pl = line("M4")
    assert pl.received == 0 < bl.qty
    bl, pl = line("NM3")
    assert bl.qty == pl.received < pl.qty


# --- the real engine agrees with the labels -----------------------------------------------------

def test_engine_flags_each_mismatch_as_expected_and_nothing_else(plan):
    results = _engine_results(plan)
    for case in plan.cases:
        expected = [case.expected_exception] if case.expected_exception else []
        assert results[case.bill_key] == expected, case.id
    flagged_clean = {k: v for k, v in results.items() if v and not plan.bill(k).case_id}
    assert flagged_clean == {}


class _User:
    """Just enough of Odoo's `user` for the restriction domain: the ids of every group the user is in."""

    def __init__(self, group_ids: list[int]) -> None:
        self.all_group_ids = type("Groups", (), {"ids": group_ids})()


def test_agent_no_delete_restriction_blocks_only_the_agent_group():
    domain = agent_no_delete_domain(77)
    # Odoo evaluates the string per user with safe_eval; plain eval is the same for this expression.
    assert eval(domain, {"user": _User([1, 12, 77])}) == [(0, "=", 1)]  # matches no record: no deletes
    assert eval(domain, {"user": _User([1, 12])}) == []  # matches every record: admin unaffected
    assert AGENT_NO_DELETE_MODEL == "account.move"
