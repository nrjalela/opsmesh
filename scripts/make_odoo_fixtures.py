"""Write a supplier invoice PDF for every vendor bill seeded in the local Odoo, and for the four hard invoices.

    .venv/bin/python -m scripts.make_odoo_fixtures            # writes data/odoo/fixtures/
    .venv/bin/python -m scripts.make_odoo_fixtures --out DIR  # somewhere else (the tests use this)

31 PDFs. ODOO-001 to ODOO-027 are the seeded bills: 18 clean, the 6 planted mismatches and the
3 near misses. Each is the invoice the supplier would have sent for that bill, so the invoice
agent can read it and check it against Odoo. HARD-01 to HARD-04 are brand-new invoices that
aren't in Odoo (scripts/hard_invoices.py). index.json lists every PDF with its Odoo bill (if
any), the planted case (if any), the expected verdict and the invoice's true field values (for
scoring extraction).

Built from the seed plan (scripts/seed_odoo.build_plan) and data/odoo/seed_manifest.json,
so it needs no Odoo and no API key. Same inputs, byte-identical output. Every PDF is stamped
SYNTHETIC DOCUMENT; names, ABNs and addresses are invented.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

from opsmesh.config import DATA_DIR, load_company
from opsmesh.data.catalog import VENDOR_BY_ID
from opsmesh.data.generate import PRINTS_ITEM_CODE, PRINTS_PO_LINE
from opsmesh.data.pdf import PrintedInvoice, PrintedLine, render_invoice
from opsmesh.engine.models import InvoiceDocument, InvoiceLine
from opsmesh.engine.money import cents
from opsmesh.engine.terms import due_date
from scripts.hard_invoices import HardInvoice, hard_invoices
from scripts.seed_odoo import GST_RATE, MANIFEST_PATH, Bill, Plan, build_plan

FIXTURE_DIR = DATA_DIR / "odoo" / "fixtures"
FIXTURE_SEED = 20261209
INDEX_FILE = "index.json"


def doc_id_for(odoo_id: int) -> str:
    return f"ODOO-{odoo_id:03d}"


def _odoo_bills(manifest: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """Manifest entries for case bills (by case id) and clean bills (by supplier invoice number)."""
    cases = {c["id"]: c for c in manifest["cases"]}
    clean = {c["bill"]["ref"]: c for c in manifest["clean_bills"]}
    return cases, clean


def build_fixtures(plan: Plan, manifest: dict) -> list[tuple[dict, PrintedInvoice]]:
    """One (index entry, printed invoice) per bill, in Odoo bill id order."""
    company = load_company()
    cases, clean = _odoo_bills(manifest)
    rng = random.Random(FIXTURE_SEED)
    out = []
    for bill in plan.bills_in_posting_order():
        entry = cases[bill.case_id] if bill.case_id else clean[bill.ref]
        out.append(_fixture(plan, bill, entry, company, rng))
    out.sort(key=lambda pair: pair[0]["odoo_bill"]["id"])
    return out


def _fixture(plan: Plan, bill: Bill, entry: dict, company, rng: random.Random) -> tuple[dict, PrintedInvoice]:
    supplier = plan.supplier(bill.vendor_id)
    spec = VENDOR_BY_ID[bill.vendor_id]
    po_name = entry["purchase_order"]
    odoo = entry["bill"]
    doc_id = doc_id_for(odoo["odoo_id"])

    inv_lines, printed_lines = [], []
    for ln in bill.lines:
        product = plan.product(ln.code)
        amount = cents(ln.qty * ln.price)
        inv_lines.append(InvoiceLine(
            description=product.name,
            item_code=ln.code if spec.template in PRINTS_ITEM_CODE else None,
            po_line=ln.po_line if (spec.template in PRINTS_PO_LINE and po_name) else None,
            quantity=ln.qty, uom=product.uom, unit_price=ln.price, amount=amount, gst_applicable=True,
        ))
        printed_lines.append(PrintedLine(
            code=ln.code, po_line=ln.po_line if po_name else None, description=product.name, qty=ln.qty,
            uom=product.uom, unit_price=ln.price, amount=amount, gst_applicable=True, gst=cents(amount * GST_RATE),
        ))
    subtotal = sum((ln.amount for ln in inv_lines), D(0))
    gst = cents(subtotal * GST_RATE)
    if f"{subtotal + gst:.2f}" != odoo["amount_total"]:
        raise SystemExit(f"{bill.ref}: printed total {subtotal + gst} differs from Odoo's {odoo['amount_total']}. "
                         "Is the manifest from this seed?")

    truth = InvoiceDocument(
        vendor_name=supplier.name, vendor_abn=supplier.abn, invoice_number=bill.ref, invoice_date=bill.invoice_date,
        po_number=po_name, lines=inv_lines, subtotal=subtotal, gst_amount=gst, total=subtotal + gst,
    )
    received = bill.invoice_date + timedelta(days=rng.randint(1, 4))
    printed = PrintedInvoice(
        doc_id=doc_id, template=spec.template, colour=spec.colour, vendor_name=supplier.name,
        vendor_abn=supplier.abn, vendor_address=tuple(spec.address), vendor_email=supplier.email,
        invoice_number=bill.ref, invoice_date=bill.invoice_date, due_date=due_date(bill.invoice_date, supplier.terms),
        terms=supplier.terms, po_number=po_name, lines=printed_lines, subtotal=subtotal, gst=gst,
        total=subtotal + gst, remarks=None, buyer=company, docket=f"DD{rng.randint(100000, 999999)}",
    )
    case = entry if bill.case_id else None
    index = {
        "doc_id": doc_id,
        "file": f"{doc_id}.pdf",
        "received_date": received.isoformat(),
        "odoo_bill": {"id": odoo["odoo_id"], "name": odoo["odoo_name"], "ref": odoo["ref"],
                      "amount_total": odoo["amount_total"]},
        "case_id": case["id"] if case else None,
        "category": case["category"] if case else "clean",
        "should_flag": bool(case and case["should_flag"]),
        "expected_exception": case["expected_exception"] if case else None,
        "summary": case["summary"] if case else f"Clean bill, {entry['match']} match.",
        "supplier": entry["supplier"],
        "purchase_order": po_name,
        "invoice": truth.model_dump(mode="json"),
    }
    return index, printed


def _hard_fixture(hard: HardInvoice, entry: dict, company, rng: random.Random) -> tuple[dict, PrintedInvoice]:
    """A hard invoice: same layouts as the rest, but no Odoo bill, and the reason is part of the answer."""
    inv_lines, printed_lines = [], []
    for n, (item, qty) in enumerate(hard.lines, 1):
        amount = cents(qty * item.price)
        po_line = n if hard.po_number else None
        inv_lines.append(InvoiceLine(
            description=item.description, item_code=item.code if hard.template in PRINTS_ITEM_CODE else None,
            po_line=po_line if hard.template in PRINTS_PO_LINE else None, quantity=qty, uom=item.uom,
            unit_price=item.price, amount=amount, gst_applicable=True,
        ))
        printed_lines.append(PrintedLine(
            code=item.code, po_line=po_line, description=item.description, qty=qty, uom=item.uom,
            unit_price=item.price, amount=amount, gst_applicable=True, gst=cents(amount * GST_RATE),
        ))
    subtotal = sum((ln.amount for ln in inv_lines), D(0))
    gst = cents(subtotal * GST_RATE)
    if f"{subtotal + gst:.2f}" != entry["invoice"]["amount_total"]:
        raise SystemExit(f"{hard.ref}: printed total {subtotal + gst} differs from the answer key. "
                         "Run python -m scripts.hard_invoices first.")
    truth = InvoiceDocument(
        vendor_name=hard.vendor_name, vendor_abn=hard.vendor_abn, invoice_number=hard.ref,
        invoice_date=hard.invoice_date, po_number=hard.po_number, lines=inv_lines, subtotal=subtotal, gst_amount=gst,
        total=subtotal + gst, remarks=hard.remarks,
    )
    received = hard.invoice_date + timedelta(days=rng.randint(1, 4))
    printed = PrintedInvoice(
        doc_id=hard.doc_id, template=hard.template, colour=hard.colour, vendor_name=hard.vendor_name,
        vendor_abn=hard.vendor_abn, vendor_address=tuple(hard.address), vendor_email=hard.email,
        invoice_number=hard.ref, invoice_date=hard.invoice_date, due_date=due_date(hard.invoice_date, hard.terms),
        terms=hard.terms, po_number=hard.po_number, lines=printed_lines, subtotal=subtotal, gst=gst,
        total=subtotal + gst, remarks=hard.remarks, buyer=company, docket=f"DD{rng.randint(100000, 999999)}",
    )
    index = {"doc_id": hard.doc_id, "file": f"{hard.doc_id}.pdf", "received_date": received.isoformat(),
             "odoo_bill": None, "case_id": entry["id"]}
    index |= {k: entry[k] for k in ("category", "should_flag", "expected_exception", "expected_details",
                                    "expected_approver", "reason", "summary", "supplier", "purchase_order")}
    return index | {"invoice": truth.model_dump(mode="json")}, printed


def build_hard_fixtures(manifest: dict) -> list[tuple[dict, PrintedInvoice]]:
    company, rng = load_company(), random.Random(FIXTURE_SEED + 1)  # its own stream: the first 27 don't change
    entries = {e["id"]: e for e in manifest["new_invoices"]}
    return [_hard_fixture(hard, entries[hard.case_id], company, rng) for hard in hard_invoices()]


def write_fixtures(out_dir: Path = FIXTURE_DIR) -> list[dict]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    fixtures = build_fixtures(build_plan(manifest["seed"]), manifest) + build_hard_fixtures(manifest)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in [*out_dir.glob("ODOO-*.pdf"), *out_dir.glob("HARD-*.pdf")]:
        old.unlink()
    index = []
    for entry, printed in fixtures:
        render_invoice(printed, out_dir / entry["file"])
        index.append(entry)
    (out_dir / INDEX_FILE).write_text(json.dumps(index, indent=2) + "\n")
    return index


def load_index(folder: Path = FIXTURE_DIR) -> list[dict]:
    return json.loads((folder / INDEX_FILE).read_text())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=FIXTURE_DIR, help="folder to write to (default data/odoo/fixtures)")
    args = ap.parse_args(argv)
    index = write_fixtures(args.out)
    count = Counter(e["category"] for e in index)
    print(f"Wrote {len(index)} invoice PDFs to {args.out}: {count['mismatch']} mismatches, "
          f"{count['near_miss_clean']} near misses, {count['clean']} clean, {count['hard']} hard.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
