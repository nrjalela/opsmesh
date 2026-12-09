"""Write a supplier invoice PDF for every vendor bill seeded in the local Odoo.

    .venv/bin/python -m scripts.make_odoo_fixtures            # writes data/odoo/fixtures/
    .venv/bin/python -m scripts.make_odoo_fixtures --out DIR  # somewhere else (the tests use this)

27 PDFs: 18 clean bills, the 6 planted mismatches and the 3 near misses. Each is the
invoice the supplier would have sent for that bill, so the invoice agent can read it and
check it against Odoo. index.json lists every PDF with its Odoo bill, the planted case
(if any), the expected verdict and the invoice's true field values (for scoring extraction).

Built from the seed plan (scripts/seed_odoo.build_plan) and data/odoo/seed_manifest.json,
so it needs no Odoo and no API key. Same inputs, byte-identical output. Every PDF is stamped
SYNTHETIC DOCUMENT; names, ABNs and addresses are invented.
"""

from __future__ import annotations

import argparse
import json
import random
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


def write_fixtures(out_dir: Path = FIXTURE_DIR) -> list[dict]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    fixtures = build_fixtures(build_plan(manifest["seed"]), manifest)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("ODOO-*.pdf"):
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
    flagged = sum(e["should_flag"] for e in index)
    near = sum(e["category"] == "near_miss_clean" for e in index)
    print(f"Wrote {len(index)} invoice PDFs to {args.out}: {flagged} mismatches, {near} near misses, "
          f"{len(index) - flagged - near} clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
