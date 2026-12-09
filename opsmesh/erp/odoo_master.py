"""Turn what the invoice agent fetched from Odoo into the match engine's own records.

Not run directly: opsmesh/agents/graph.py uses it in Odoo mode. Pure code, no Odoo and no
MCP, so the tests drive it with plain dicts.

The agent's tool calls (`ToolCall`) are the evidence. `build_master` maps their results onto
MasterData (Vendor, PurchaseOrder, GoodsReceipt, PostedInvoice), so opsmesh.engine.matching
runs unchanged on Odoo data. `evidence_gaps` says what the agent should have fetched and didn't;
an invoice with gaps goes to a person instead of being matched on half the facts.

Pre-payment framing. In the seeded Odoo every bill is already entered, so the invoice being
checked is itself one of the bills the tools return. When the run names that bill
(`current_bill_id`), only bills entered before it count as earlier: for the duplicate check and
for quantities already billed. Odoo ids rise in the order bills are entered, so "before" means a
lower id. With no current bill (a brand-new invoice), every posted bill counts.
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal as D

from pydantic import BaseModel

from opsmesh.engine.abn import normalise_abn
from opsmesh.engine.master import MasterData
from opsmesh.engine.models import (
    GoodsReceipt, GRLine, InvoiceDocument, LedgerLine, PaymentTerms, POLine, PostedInvoice, PurchaseOrder, Vendor,
)

# What the Odoo MCP tools say when the thing asked for doesn't exist (opsmesh/mcp/odoo_tools.py).
# A "not found" answer is evidence ("there is no such PO"); any other error is not.
NOT_FOUND = re.compile(r"PO '[^']*' not found|No vendor bill matches")

TERMS = {"net 14 days": "NET14", "net 30 days": "NET30", "30 days end of month": "EOM30"}
DEFAULT_BUYER = "Procurement team"


class ToolCall(BaseModel):
    """One tool call the agent made, and what came back."""

    tool: str
    args: dict
    ok: bool
    data: dict | None = None  # the tool's structured result when ok
    error: str | None = None  # the tool's message when not ok

    @property
    def not_found(self) -> bool:
        return not self.ok and bool(self.error and NOT_FOUND.search(self.error))

    def result_text(self) -> str:
        """What goes back to Claude as the tool_result."""
        return json.dumps(self.data, ensure_ascii=False) if self.ok else (self.error or "The tool failed.")


# --- small mappings ---------------------------------------------------------------------------------

def po_digits(ref: str | None) -> str:
    return re.sub(r"\D", "", ref or "")


def terms_code(odoo_terms: str | None) -> PaymentTerms:
    """Odoo payment term names, as scripts/seed_odoo.py creates them, to the engine's codes."""
    return TERMS.get((odoo_terms or "").strip().lower(), "NET30")  # type: ignore[return-value]


def tax_code(taxes: list[str]) -> str:
    """GST-free if a line has no taxes, or only zero-rated / GST-free ones."""
    free = re.compile(r"free|exempt|\b0\s*%", re.I)
    return "FRE" if not taxes or all(free.search(t) for t in taxes) else "GST"


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


def _ok(calls: list[ToolCall], tool: str) -> list[dict]:
    return [c.data for c in calls if c.tool == tool and c.ok and c.data is not None]


# --- the adapter ------------------------------------------------------------------------------------

def build_master(calls: list[ToolCall], current_bill_id: int | None = None) -> MasterData:
    """MasterData holding exactly what the agent fetched, with the earlier-bills rule applied."""
    vendors: dict[str, Vendor] = {}
    for found in _ok(calls, "get_supplier"):
        for s in found["matches"]:
            vid = s["code"] or s["name"]
            vendors[vid] = Vendor(
                vendor_id=vid, name=s["name"], abn=normalise_abn(s["abn"] or ""), gst_registered=True,
                payment_terms=terms_code(s["payment_terms"]), category="", email=s["email"] or "",
                address=s["address"], active=s["active"],
            )

    pos: dict[str, PurchaseOrder] = {}
    for po in _ok(calls, "get_purchase_order"):
        supplier = po["supplier"]
        vid = supplier["code"] or supplier["name"]
        if vid not in vendors:  # known only from the PO: still useful for spotting a lookalike name
            vendors[vid] = Vendor(vendor_id=vid, name=supplier["name"], abn=normalise_abn(supplier["abn"] or ""),
                                  payment_terms="NET30", category="", email="", address=[])
        pos[po["po"]] = PurchaseOrder(
            po_number=po["po"], vendor_id=vid, order_date=_date(po["order_date"]) or date.min,
            buyer=po.get("buyer") or DEFAULT_BUYER,
            lines=[POLine(
                line_no=ln["line"], item_code=ln["product_code"] or "", description=ln["description"],
                quantity=D(ln["quantity_ordered"]), uom=ln["unit"], unit_price=D(ln["unit_price"]),
                tax_code=tax_code(ln["taxes"]),
                line_type="goods" if ln["billed_on"] == "received quantity" else "service",
            ) for ln in po["lines"]],
        )

    receipts = [gr for r in _ok(calls, "get_receipts") if (gr := _receipt(r)) is not None]

    def earlier(odoo_id: int) -> bool:
        return current_bill_id is None or odoo_id < current_bill_id

    def vendor_for(po_name: str | None, supplier_name: str) -> str:
        if po_name in pos:
            return pos[po_name].vendor_id
        return next((v.vendor_id for v in vendors.values() if v.name == supplier_name), supplier_name)

    ledger: dict[int, PostedInvoice] = {}
    for found in _ok(calls, "get_bills_for_po"):
        for b in found["bills"]:
            if b["status"] != "posted" or not earlier(b["odoo_id"]):
                continue
            sign = -1 if b["kind"] == "vendor credit note" else 1
            ledger[b["odoo_id"]] = PostedInvoice(
                document_number=b["bill"], vendor_id=vendor_for(found["po"], found["supplier"]),
                invoice_number=b["supplier_reference"] or b["bill"],
                invoice_date=_date(b["invoice_date"]) or date.min, posted_date=_date(b["invoice_date"]) or date.min,
                po_number=found["po"], total=sign * D(b["amount_total"]),
                lines=[LedgerLine(po_line=ln["po_line"], quantity=sign * D(ln["quantity"]))
                       for ln in b.get("lines", []) if ln["po_line"] is not None],
            )
    for found in _ok(calls, "get_vendor_bill"):
        for b in found["matches"]:
            if b["status"] != "posted" or not earlier(b["odoo_id"]) or b["odoo_id"] in ledger:
                continue
            sign = -1 if b["kind"] == "vendor credit note" else 1
            po_name = b["purchase_orders"][0] if b["purchase_orders"] else None
            ledger[b["odoo_id"]] = PostedInvoice(
                document_number=b["bill"], vendor_id=b["supplier"]["code"] or b["supplier"]["name"],
                invoice_number=b["supplier_reference"] or b["bill"],
                invoice_date=_date(b["invoice_date"]) or date.min, posted_date=_date(b["invoice_date"]) or date.min,
                po_number=po_name, total=sign * D(b["amount_total"]),
                lines=[LedgerLine(po_line=ln["po_line"], quantity=sign * D(ln["quantity"]))
                       for ln in b["lines"] if ln["po_line"] is not None and ln["po"] == po_name],
            )

    return MasterData(vendors=list(vendors.values()), purchase_orders=list(pos.values()), goods_receipts=receipts,
                      ledger=[ledger[k] for k in sorted(ledger)])


def _receipt(r: dict) -> GoodsReceipt | None:
    """One receipt record per PO: Odoo's received quantity per line, with the warehouse's notes attached."""
    done = [rc for rc in r["receipts"] if rc["status"] == "done"]
    lines = []
    for ln in r["lines"]:
        received = D(ln["quantity_received"])
        if not ln["receipt_required"] or received <= 0:
            continue
        notes = [rc["note"] for rc in done if rc["note"] and any(x["line"] == ln["line"] for x in rc["lines"])]
        lines.append(GRLine(po_line=ln["line"], quantity=received, note="; ".join(notes) or None))
    if not lines:
        return None
    dates = [d for rc in done if (d := _date(rc["date_done"]))]
    return GoodsReceipt(gr_number=", ".join(rc["receipt"] for rc in done) or "receipts", po_number=r["po"],
                        receipt_date=max(dates) if dates else date.min, lines=lines)


# --- what should have been fetched ------------------------------------------------------------------

def evidence_gaps(inv: InvoiceDocument, calls: list[ToolCall]) -> list[str]:
    """What the match needs that the agent didn't fetch, in plain English. Empty when complete."""
    gaps: list[str] = []
    abn = normalise_abn(inv.vendor_abn)
    by_abn = [c for c in calls if c.tool == "get_supplier" and c.ok
              and normalise_abn(str(c.args.get("abn") or "")) == abn]
    if not by_abn:
        return [f"look up the supplier by the ABN on the invoice ({inv.vendor_abn})"]
    suppliers = [s for c in by_abn for s in c.data["matches"]]
    if not any(s["active"] for s in suppliers):
        return []  # unknown or archived supplier: the engine stops at the vendor check

    def looked_up(tool: str, key: str, want: str, norm=lambda v: v.strip().upper()) -> ToolCall | None:
        hits = [c for c in calls if c.tool == tool and norm(str(c.args.get(key) or "")) == norm(want)
                and (c.ok or c.not_found)]
        return hits[-1] if hits else None

    if looked_up("get_vendor_bill", "bill_ref", inv.invoice_number) is None:
        gaps.append(f"check Odoo for other bills numbered {inv.invoice_number}")
    if inv.po_number:
        po_call = looked_up("get_purchase_order", "po_ref", inv.po_number, po_digits)
        if po_call is None:
            gaps.append(f"fetch purchase order {inv.po_number}")
        elif po_call.ok:
            if looked_up("get_bills_for_po", "po_ref", inv.po_number, po_digits) is None:
                gaps.append(f"fetch the bills already entered against {inv.po_number}")
            needs_receipts = any(ln["billed_on"] == "received quantity" for ln in po_call.data["lines"])
            if needs_receipts and looked_up("get_receipts", "po_ref", inv.po_number, po_digits) is None:
                gaps.append(f"fetch the goods receipts for {inv.po_number}")
    return gaps
