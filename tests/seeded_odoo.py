"""An in-memory Odoo holding the full seeded dataset, so the invoice agent can be tested offline end to end.

tests/fake_odoo.py has a tiny hand-written dataset for the MCP tool tests. This module fills the
same FakeOdoo with everything scripts/seed_odoo.py writes to the real Odoo: 8 suppliers, 20
products, 30 purchase orders with their receipts, and the 27 posted vendor bills, with the bill
ids and numbers from data/odoo/seed_manifest.json. It's built from the seed plan, so it changes
when the plan does.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal as D

from opsmesh.engine.abn import format_abn
from opsmesh.engine.money import cents
from opsmesh.engine.terms import due_date
from scripts.seed_odoo import GST_RATE, MANIFEST_PATH, ODOO_UOM, Plan, build_plan
from tests.fake_odoo import FakeOdoo

TERMS = {"NET14": (1, "Net 14 days"), "NET30": (2, "Net 30 days"), "EOM30": (3, "30 days end of month")}
STATES = {"VIC": "Victoria (AU)"}
UOMS = {"Units": 1, "kg": 2, "t": 3, "L": 4}
GST_TAX = 1
ADMIN = [2, "Administrator"]


def _f(value: D) -> float:
    return float(value)


def seeded_records(plan: Plan, manifest: dict) -> dict[str, dict[int, dict]]:
    r: dict[str, dict[int, dict]] = {m: {} for m in (
        "res.partner", "product.product", "account.tax", "purchase.order", "purchase.order.line", "stock.picking",
        "stock.move", "account.move", "account.move.line", "res.users")}
    r["account.tax"][GST_TAX] = {"name": "10% GST"}
    r["res.users"][5] = {"name": "OpsMesh Agent", "login": "opsmesh-agent"}

    partner_id = {}
    for n, s in enumerate(plan.suppliers, start=1):
        partner_id[s.vendor_id] = n
        r["res.partner"][n] = {
            "name": s.name, "vat": format_abn(s.abn), "ref": s.vendor_id, "email": s.email, "street": s.street,
            "street2": False, "city": s.city, "state_id": [7, STATES[s.state]], "zip": s.zip, "active": True,
            "supplier_rank": 1, "property_supplier_payment_term_id": list(TERMS[s.terms]),
        }
    product_id = {}
    for n, p in enumerate(plan.products, start=100):
        product_id[p.code] = n
        goods = p.line_type == "goods"
        r["product.product"][n] = {"name": p.name, "default_code": p.code, "type": "consu" if goods else "service",
                                   "purchase_method": "receive" if goods else "purchase"}

    # Which bills exist, with their Odoo ids and numbers from the manifest.
    cases = {c["id"]: c for c in manifest["cases"]}
    clean = {c["bill"]["ref"]: c for c in manifest["clean_bills"]}
    bills = []
    for bill in plan.bills_in_posting_order():
        entry = cases[bill.case_id] if bill.case_id else clean[bill.ref]
        bills.append((bill, entry))
    billed_qty: dict[tuple[str, int], D] = {}
    for bill, _ in bills:
        for ln in bill.lines:
            if bill.po_key:
                billed_qty[(bill.po_key, ln.po_line)] = billed_qty.get((bill.po_key, ln.po_line), D(0)) + ln.qty

    line_ids: dict[tuple[str, int], tuple[int, str]] = {}
    next_line, next_move, next_picking = 1000, 3000, 500
    for i, po in enumerate(plan.purchase_orders, start=1):
        name = f"P{i:05d}"  # a fresh database numbers POs in creation order
        untaxed = sum((cents(ln.qty * ln.price) for ln in po.lines), D(0))
        status = {"full": "full", "partial": "partial", "not received": "pending"}.get(po.receipt_status, False)
        r["purchase.order"][i] = {
            "name": name, "partner_id": [partner_id[po.vendor_id], plan.supplier(po.vendor_id).name],
            "partner_ref": False, "date_order": f"{po.order_date} 09:00:00", "state": "purchase",
            "receipt_status": status, "invoice_status": "to invoice", "currency_id": [1, "AUD"],
            "amount_untaxed": _f(untaxed), "amount_tax": _f(cents(untaxed * GST_RATE)),
            "amount_total": _f(untaxed + cents(untaxed * GST_RATE)), "user_id": ADMIN,
        }
        for n, ln in enumerate(po.lines, start=1):
            prod = plan.product(ln.code)
            uom = ODOO_UOM.get(prod.uom, "Units")
            line_ids[(po.key, n)] = (next_line, name)
            r["purchase.order.line"][next_line] = {
                "order_id": [i, name], "display_type": False, "sequence": n * 10, "name": prod.name,
                "product_id": [product_id[ln.code], f"[{ln.code}] {prod.name}"], "product_qty": _f(ln.qty),
                "uom_id": [UOMS[uom], uom], "price_unit": _f(ln.price), "tax_ids": [GST_TAX],
                "qty_received": _f(ln.received), "qty_invoiced": _f(billed_qty.get((po.key, n), D(0))),
                "price_subtotal": _f(cents(ln.qty * ln.price)),
            }
            next_line += 1
        if po.is_service:
            continue
        # Receipts: the validated one (if any), plus an open receipt for whatever hasn't arrived.
        goods = [(n, ln) for n, ln in enumerate(po.lines, start=1)]
        pickings = []
        if po.receipt_date:
            pickings.append(("done", po.receipt_date, po.receipt_note, [(n, ln.received, ln.qty) for n, ln in goods]))
        open_lines = [(n, D(0), ln.qty - ln.received) for n, ln in goods if ln.qty > ln.received]
        if open_lines:
            pickings.append(("assigned", None, None, open_lines))
        for state, when, note, lines in pickings:
            next_picking += 1
            r["stock.picking"][next_picking] = {
                "name": f"WH/IN/{next_picking - 500:05d}", "state": state,
                "date_done": f"{when} 14:00:00" if when else False,
                "scheduled_date": f"{when or po.order_date + timedelta(days=7)} 09:00:00",
                "note": f"<p>{note}</p>" if note else False,
            }
            for n, done_qty, demand in lines:
                lid = line_ids[(po.key, n)][0]
                code = po.lines[n - 1].code
                r["stock.move"][next_move] = {
                    "purchase_line_id": [lid, name], "picking_id": [next_picking, r["stock.picking"][next_picking]["name"]],
                    "product_id": [product_id[code], code], "quantity": _f(done_qty), "product_uom_qty": _f(demand),
                    "state": state,
                }
                next_move += 1

    # The 27 posted bills.
    by_ref: dict[str, list[int]] = {}
    for bill, entry in bills:
        by_ref.setdefault(bill.ref, []).append(entry["bill"]["odoo_id"])
    next_aml = 7000
    for bill, entry in bills:
        bid, number = entry["bill"]["odoo_id"], entry["bill"]["odoo_name"]
        supplier = plan.supplier(bill.vendor_id)
        po_name = entry["purchase_order"]
        total = bill.total
        r["account.move"][bid] = {
            "name": number, "ref": bill.ref, "partner_id": [partner_id[bill.vendor_id], supplier.name],
            "commercial_partner_id": partner_id[bill.vendor_id], "move_type": "in_invoice",
            "invoice_date": bill.invoice_date.isoformat(),
            "invoice_date_due": due_date(bill.invoice_date, supplier.terms).isoformat(), "state": "posted",
            "payment_state": "not_paid", "currency_id": [1, "AUD"], "amount_untaxed": _f(bill.subtotal),
            "amount_tax": _f(total - bill.subtotal), "amount_total": _f(total), "amount_residual": _f(total),
            "invoice_origin": po_name or False, "create_uid": ADMIN,
            "duplicated_ref_ids": [x for x in by_ref[bill.ref] if x != bid], "auto_post": "no",
        }
        for seq, ln in enumerate(bill.lines, start=1):
            prod = plan.product(ln.code)
            uom = ODOO_UOM.get(prod.uom, "Units")
            pol = line_ids.get((bill.po_key, ln.po_line)) if bill.po_key else None
            r["account.move.line"][next_aml] = {
                "move_id": [bid, number], "display_type": "product", "sequence": seq * 10,
                "product_id": [product_id[ln.code], ln.code], "name": prod.name, "quantity": _f(ln.qty),
                "product_uom_id": [UOMS[uom], uom], "price_unit": _f(ln.price),
                "price_subtotal": _f(cents(ln.qty * ln.price)), "tax_ids": [GST_TAX],
                "purchase_line_id": [pol[0], pol[1]] if pol else False,
            }
            next_aml += 1
    return r


def seeded_fake_odoo() -> FakeOdoo:
    manifest = json.loads(MANIFEST_PATH.read_text())
    return FakeOdoo(records=seeded_records(build_plan(manifest["seed"]), manifest))
