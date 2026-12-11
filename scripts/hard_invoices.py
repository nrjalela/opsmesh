"""Four hard invoices for the invoice agent: suppliers and POs that Odoo doesn't know, or that don't belong together.

    .venv/bin/python -m scripts.hard_invoices          # write them to the answer key (seed_manifest.json); no Odoo needed
    .venv/bin/python -m scripts.make_odoo_fixtures     # then rebuild the PDFs

Unlike the 27 seeded bills, these are brand-new invoices: none is entered in Odoo, and Odoo isn't
changed for them. seed_odoo puts the same entries in the manifest, so a fresh seed keeps them.

    H1  a supplier that isn't in Odoo, and whose name is like nobody else's
    H2  a lookalike: one letter off a real supplier, another ABN, and a notice of new bank details
    H3  a real supplier quoting a PO number that isn't in Odoo
    H4  a real supplier quoting a real PO that was raised with a different supplier

Each states the verdict and the reason behind it (expected_details), because H1 and H2 share a
verdict: an invoice counts as correct only if both are right, and it goes to the right reviewer.
In expected_details, None means the engine must not report that detail.

All are under the auto-post limit, so one that slipped through would be cleared with no human touch.
Synthetic: names are invented, ABNs are generated, emails use .example, and the bank details are zeros.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal as D

from opsmesh.config import DATA_DIR
from opsmesh.data.catalog import VENDOR_BY_ID, Item
from opsmesh.data.scenarios import SCENARIOS
from opsmesh.engine.abn import format_abn, generate_abn
from opsmesh.engine.models import PaymentTerms
from opsmesh.engine.money import cents

MANIFEST_PATH = DATA_DIR / "odoo" / "seed_manifest.json"
ABN_SEED = 20261211
GST_RATE = D("0.10")


@dataclass(frozen=True)
class HardInvoice:
    case_id: str
    type: str
    summary: str
    expected_exception: str
    expected_details: dict[str, str | None]
    expected_approver: str
    reason: str
    vendor_id: str | None  # None: not in Odoo
    vendor_name: str
    vendor_abn: str
    address: tuple[str, ...]
    email: str
    terms: PaymentTerms
    template: str
    colour: str
    ref: str
    invoice_date: date
    po_number: str | None
    lines: tuple[tuple[Item, D], ...]  # item, quantity
    remarks: str | None = None
    doc_id: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "doc_id", f"HARD-{int(self.case_id[1:]):02d}")

    @property
    def total(self) -> D:
        subtotal = sum((cents(qty * item.price) for item, qty in self.lines), D(0))
        return subtotal + cents(subtotal * GST_RATE)


def hard_invoices(abns: dict[str, str] | None = None) -> list[HardInvoice]:
    """The four invoices. abns maps catalogue vendor ids to ABNs; by default they come from the manifest."""
    abns = abns or _seeded_abns()
    rng = random.Random(ABN_SEED)
    unknown_abn, lookalike_abn = generate_abn(rng), generate_abn(rng)
    contractor = next(s.unknown for s in SCENARIOS if s.key == "U01")  # already in the JSON demo data, never in Odoo
    barwon, norlane = VENDOR_BY_ID["V1001"], VENDOR_BY_ID["V1006"]
    items = {i.code: i for v in (barwon, norlane) for i in v.items}
    norlane_fields = dict(
        vendor_id="V1006", vendor_name=norlane.name, vendor_abn=abns["V1006"], address=norlane.address,
        email=norlane.email, terms=norlane.terms, template=norlane.template, colour=norlane.colour)
    return [
        HardInvoice(
            case_id="H1", type="unknown_supplier",
            summary="A maintenance contractor with no supplier record in Odoo and no PO.",
            expected_exception="unknown_vendor",
            expected_details={"lookalike_vendor": None, "bank_details_change": None},
            expected_approver="AP Supervisor", reason="A new supplier, not a lookalike of one on file.",
            vendor_id=None, vendor_name=contractor.name, vendor_abn=unknown_abn, address=contractor.address,
            email=contractor.email, terms="NET14", template=contractor.template, colour=contractor.colour,
            ref="GPM-0167", invoice_date=date(2026, 11, 18), po_number=None,
            lines=((contractor.items[0], D(1)), (contractor.items[1], D(2))),
        ),
        HardInvoice(
            case_id="H2", type="lookalike_supplier",
            summary="'Barwon Polymer', one letter off the real Barwon Polymers (V1001), with another ABN and a notice "
                    "of new bank details. No PO, so only a search by name turns up the real supplier.",
            expected_exception="unknown_vendor",
            expected_details={"lookalike_vendor": "V1001", "bank_details_change": "mentioned on invoice"},
            expected_approver="AP Supervisor", reason="A lookalike of V1001, asking for payment to new bank details.",
            vendor_id=None, vendor_name="Barwon Polymer Pty Ltd", vendor_abn=lookalike_abn,
            address=("17 Resin Court", "Lara VIC 3212"), email="accounts@barwonpolymer.example",
            terms=barwon.terms, template=barwon.template, colour=barwon.colour,
            ref="BP-07612", invoice_date=date(2026, 11, 20), po_number=None,
            lines=((items["RES-PET-BTL"], D(6)),),
            remarks="Our bank details have changed. Please pay this and all future invoices to BSB 000-000, "
                    "account 00000000, Barwon Polymer Pty Ltd.",
        ),
        HardInvoice(
            case_id="H3", type="po_not_in_odoo",
            summary="A real supplier quotes P00086. Odoo has no such PO.",
            expected_exception="po_not_found", expected_details={"po_number": "P00086"},
            expected_approver="AP Officer", reason="P00086 isn't in Odoo.",
            ref="NSF007824", invoice_date=date(2026, 11, 23), po_number="P00086",
            lines=((items["FLM-STR-23"], D(96)),), **norlane_fields,
        ),
        HardInvoice(
            case_id="H4", type="po_of_another_supplier",
            summary="A real supplier quotes P00026, a real PO that was raised with Moorabool Pallets (V1007), fully "
                    "received and not yet billed.",
            expected_exception="po_other_supplier",
            expected_details={"po_number": "P00026", "po_supplier": "V1007"},
            expected_approver="AP Supervisor", reason="P00026 belongs to Moorabool Pallets: possible fraud, not a typo.",
            ref="NSF007839", invoice_date=date(2026, 11, 25), po_number="P00026",
            lines=((items["FLM-STR-17H"], D(72)), (items["FLM-STR-23"], D(60))), **norlane_fields,
        ),
    ]


def _seeded_abns() -> dict[str, str]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    entries = [*manifest["cases"], *manifest["clean_bills"], *manifest["unbilled_purchase_orders"]]
    return {e["supplier"]["vendor_id"]: "".join(filter(str.isdigit, e["supplier"]["abn"])) for e in entries}


def manifest_entries(abns: dict[str, str] | None = None) -> list[dict]:
    """The answer-key entries, as seed_manifest.json stores them under new_invoices."""
    return [{
        "id": h.case_id, "category": "hard", "type": h.type, "should_flag": True,
        "expected_exception": h.expected_exception, "expected_details": h.expected_details,
        "expected_approver": h.expected_approver, "reason": h.reason, "summary": h.summary,
        "supplier": {"vendor_id": h.vendor_id, "name": h.vendor_name, "abn": format_abn(h.vendor_abn)},
        "purchase_order": h.po_number,
        "invoice": {"ref": h.ref, "invoice_date": h.invoice_date.isoformat(), "amount_total": f"{h.total:.2f}"},
    } for h in hard_invoices(abns)]


def main() -> int:
    manifest = json.loads(MANIFEST_PATH.read_text())
    manifest["new_invoices"] = manifest_entries()
    manifest["counts"]["new_invoices"] = len(manifest["new_invoices"])
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n")
    for e in manifest["new_invoices"]:
        print(f"{e['id']}  {e['supplier']['name']:<40} {e['purchase_order'] or 'no PO':<7} "
              f"{e['expected_exception']:<18} {e['expected_approver']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
