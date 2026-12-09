"""What the Odoo MCP tools do, kept apart from the MCP wiring so tests can run them on a fake Odoo.

Seven operations over the local Odoo (see opsmesh/mcp/odoo_server.py for the server):
purchase orders, goods receipts, vendor bills, every bill on a PO, open bills, a supplier's
record, and creating a DRAFT vendor bill.
Every call goes through OdooClient under AGENT_POLICY, so even a bug here can't post,
confirm, pay or delete anything: those calls are refused before they reach Odoo.

Inputs are validated up front, and every failure is raised as an OdooError with a
plain-English message ("PO 'P00099' not found ..."). Money and quantities come back
as decimal strings, never floats.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal as D

from pydantic import BaseModel, ConfigDict, Field

from opsmesh.engine.abn import format_abn
from opsmesh.erp.odoo_client import NotFound, OdooClient, OdooError


class InputError(OdooError):
    """The caller's arguments are wrong; nothing was sent to Odoo."""


# References: PO numbers, Odoo bill numbers, supplier invoice numbers. No wildcards (% or _).
REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 /.\-]{0,63}$")
MAX_DRAFT_LINES = 50
MAX_OPEN_BILLS = 200

PO_STATUS = {"draft": "RFQ, not confirmed", "sent": "RFQ sent, not confirmed", "to approve": "Waiting for approval",
             "purchase": "Confirmed purchase order", "cancel": "Cancelled"}
BILL_STATUS = {"draft": "Draft, not posted", "posted": "Posted", "cancel": "Cancelled"}
PAYMENT_STATUS = {"not_paid": "Not paid", "in_payment": "In payment", "paid": "Paid", "partial": "Partly paid",
                  "reversed": "Reversed", "blocked": "Payment blocked", "invoicing_legacy": "Legacy"}
UNPAID = ["not_paid", "partial", "blocked"]


# --- output shapes ----------------------------------------------------------------------------------

class Supplier(BaseModel):
    name: str
    abn: str | None = None
    code: str | None = Field(None, description="Supplier code in Odoo, e.g. V1001")


class POLine(BaseModel):
    line: int = Field(description="1-based line number on the PO; create_draft_bill uses it")
    product_code: str | None
    description: str
    unit: str
    quantity_ordered: str
    unit_price: str = Field(description="Ex GST")
    taxes: list[str]
    quantity_received: str
    quantity_billed: str
    subtotal: str = Field(description="Ex GST")
    billed_on: str = Field(description="'received quantity' (goods, three-way match) or 'ordered quantity' (services)")


class PurchaseOrder(BaseModel):
    po: str
    supplier: Supplier
    buyer: str | None = Field(None, description="The buyer who raised the PO in Odoo")
    supplier_reference: str | None
    order_date: str | None
    status: str
    status_label: str
    receipt_status: str | None
    billing_status: str | None
    currency: str
    amount_untaxed: str
    amount_tax: str
    amount_total: str
    lines: list[POLine]


class ReceiptLineTotal(BaseModel):
    line: int
    product_code: str | None
    description: str
    unit: str
    quantity_ordered: str
    quantity_received: str
    quantity_still_expected: str = Field(description="On open receipts (backorders) not yet validated")
    receipt_required: bool = Field(description="False for services, which are never receipted")


class ReceiptLine(BaseModel):
    line: int
    product_code: str | None
    quantity: str


class Receipt(BaseModel):
    receipt: str
    status: str
    date_done: str | None
    scheduled_date: str | None
    note: str | None
    lines: list[ReceiptLine]


class Receipts(BaseModel):
    po: str
    supplier: str
    receipt_status: str | None
    lines: list[ReceiptLineTotal]
    receipts: list[Receipt]


class BillLine(BaseModel):
    product_code: str | None
    description: str
    unit: str | None
    quantity: str
    unit_price: str = Field(description="Ex GST")
    subtotal: str = Field(description="Ex GST")
    taxes: list[str]
    po: str | None
    po_line: int | None


class VendorBill(BaseModel):
    bill: str = Field(description="Odoo's number, e.g. BILL/26-27/10/0012 (drafts may show '/' until posted)")
    odoo_id: int
    supplier_reference: str | None = Field(description="The supplier's own invoice number")
    supplier: Supplier
    kind: str
    invoice_date: str | None
    due_date: str | None
    status: str
    status_label: str
    payment_status: str | None
    payment_status_label: str | None
    currency: str
    amount_untaxed: str
    amount_tax: str
    amount_total: str
    amount_due: str
    purchase_orders: list[str]
    created_by: str | None
    odoo_duplicate_warning: list[str] = Field(description="Bills Odoo itself flags as possible duplicates")
    lines: list[BillLine]


class BillLookup(BaseModel):
    query: str
    matches: list[VendorBill]
    warning: str | None = None


class POBillLine(BaseModel):
    po_line: int | None = Field(description="Line number on this PO (as get_purchase_order numbers them); "
                                            "null if the bill line isn't matched to this PO")
    product_code: str | None
    quantity: str
    unit_price: str = Field(description="Ex GST")


class POBill(BaseModel):
    bill: str = Field(description="Odoo's number; drafts show '/' until posted")
    odoo_id: int
    kind: str = Field(description="'vendor bill' or 'vendor credit note'")
    supplier_reference: str | None = Field(description="The supplier's own invoice or credit note number")
    invoice_date: str | None
    due_date: str | None
    status: str
    status_label: str
    payment_status: str | None
    payment_status_label: str | None
    currency: str
    amount_untaxed: str = Field(description="Ex GST")
    amount_tax: str
    amount_total: str
    amount_due: str
    created_by: str | None
    linked_by: str = Field(description="'PO lines' if bill lines are matched to the PO's lines, "
                                       "'source document only' if only the bill's source document names the PO")
    lines: list[POBillLine] = Field(default_factory=list, description="Product lines, in bill order")


class BillsForPO(BaseModel):
    po: str
    supplier: str
    po_amount_untaxed: str
    billing_status: str | None
    bills: list[POBill] = Field(description="Oldest first, in every state including draft, paid and cancelled")
    posted_net_untaxed: str = Field(description="Posted bills minus posted credit notes, ex GST. "
                                                "Drafts and cancelled bills don't count.")
    net_amount_due: str = Field(description="Still owed on posted bills, less unused posted credit notes")
    warnings: list[str]


class SupplierRecord(BaseModel):
    name: str
    abn: str | None
    code: str | None = Field(description="Supplier code in Odoo, e.g. V1001")
    email: str | None
    payment_terms: str | None = Field(description="Payment terms on the supplier's bills, e.g. 'Net 30 days'")
    address: list[str]
    active: bool = Field(description="False if the supplier is archived in Odoo")


class SupplierLookup(BaseModel):
    query: str
    matches: list[SupplierRecord] = Field(description="Every supplier that matches; empty if none")
    message: str


class OpenBill(BaseModel):
    bill: str
    odoo_id: int
    supplier_reference: str | None
    supplier: str
    invoice_date: str | None
    due_date: str | None
    status: str
    payment_status: str | None
    amount_total: str
    amount_due: str
    purchase_orders: str | None


class OpenBills(BaseModel):
    supplier: Supplier | None
    total_open: int
    shown: int
    bills: list[OpenBill]


class DraftLine(BaseModel):
    """One line of a draft bill, tied to a PO line."""

    model_config = ConfigDict(extra="forbid")

    po_line: int = Field(ge=1, le=1000, description="1-based PO line number, as get_purchase_order shows it")
    quantity: D = Field(gt=0, le=10_000_000, decimal_places=4, description="Quantity billed, in the PO line's unit")
    unit_price: D | None = Field(None, ge=0, le=1_000_000_000, decimal_places=4,
                                 description="Ex-GST unit price as billed. Leave out to use the PO price.")


class DraftBillResult(BaseModel):
    bill: VendorBill
    warnings: list[str]
    message: str


# --- helpers ----------------------------------------------------------------------------------------

def _num(value) -> str:
    """Odoo floats as plain decimals: 9.0 -> "9", 1807.75 -> "1807.75"."""
    return f"{D(str(value or 0)).normalize():f}"


def _money(value) -> str:
    return f"{D(str(value or 0)).quantize(D('0.01'))}"


def _price(value) -> str:
    """Unit prices: at least cents, more places only when used. 24 -> "24.00", 0.0415 -> "0.0415"."""
    d = D(str(value or 0)).normalize()
    return f"{d.quantize(D('0.01')) if d.as_tuple().exponent > -2 else d:f}"


def _name(m2o) -> str | None:
    return m2o[1] if m2o else None


def _text(value) -> str | None:
    """Odoo HTML fields to plain text."""
    if not value:
        return None
    text = re.sub(r"<(br|/?p|/?div|/?li|/?tr|/?h\d)\b[^>]*>", " ", value, flags=re.I)  # block tags break words
    text = html.unescape(re.sub(r"<[^>]+>", "", text))  # inline tags (b, i, span) don't
    return " ".join(text.split()) or None


def _describe(line: dict, product: dict | None) -> str:
    return line["name"] or (product or {}).get("name") or ""


def clean_ref(value: str, what: str) -> str:
    ref = (value or "").strip()
    if not REF_PATTERN.fullmatch(ref):
        raise InputError(f"{what} {value!r} doesn't look right. Use letters, digits, spaces, '/', '-' or '.', "
                         "up to 64 characters.")
    return ref


# --- the tools --------------------------------------------------------------------------------------

class OdooTools:
    def __init__(self, client_factory: Callable[[], OdooClient]) -> None:
        self._factory = client_factory
        self._client: OdooClient | None = None

    @property
    def odoo(self) -> OdooClient:
        if self._client is None:
            self._client = self._factory()  # may raise OdooError (e.g. .env not set); not cached then
        return self._client

    # -- lookups shared by the tools --

    def _supplier(self, partner_id: int) -> Supplier:
        p = self.odoo.call("res.partner", "read", [partner_id], ["name", "vat", "ref"])[0]
        return Supplier(name=p["name"], abn=format_abn(p["vat"]) if p["vat"] else None, code=p["ref"] or None)

    def _find_po(self, po_ref: str) -> dict:
        ref = clean_ref(po_ref, "PO number")
        rows = self.odoo.search_read("purchase.order", [("name", "=ilike", ref)], [
            "name", "partner_id", "partner_ref", "date_order", "state", "receipt_status", "invoice_status",
            "currency_id", "amount_untaxed", "amount_tax", "amount_total", "user_id"], limit=2)
        if not rows:
            raise NotFound(f"PO {ref!r} not found. Odoo PO numbers look like P00012.")
        return rows[0]

    def _po_lines(self, po_id: int) -> list[dict]:
        return self.odoo.search_read("purchase.order.line", [("order_id", "=", po_id), ("display_type", "=", False)], [
            "product_id", "name", "product_qty", "uom_id", "price_unit", "tax_ids", "qty_received", "qty_invoiced",
            "price_subtotal"], order="sequence, id")

    def _products(self, ids: set[int]) -> dict[int, dict]:
        if not ids:
            return {}
        rows = self.odoo.call("product.product", "read", sorted(ids), ["name", "default_code", "type", "purchase_method"])
        return {r["id"]: r for r in rows}

    def _tax_names(self, ids: set[int]) -> dict[int, str]:
        if not ids:
            return {}
        return {r["id"]: r["name"] for r in self.odoo.call("account.tax", "read", sorted(ids), ["name"])}

    # -- get_purchase_order --

    def get_purchase_order(self, po_ref: str) -> PurchaseOrder:
        po = self._find_po(po_ref)
        lines = self._po_lines(po["id"])
        products = self._products({ln["product_id"][0] for ln in lines if ln["product_id"]})
        taxes = self._tax_names({t for ln in lines for t in ln["tax_ids"]})
        out = []
        for n, ln in enumerate(lines, start=1):
            prod = products.get(ln["product_id"][0]) if ln["product_id"] else None
            out.append(POLine(
                line=n, product_code=(prod or {}).get("default_code") or None, description=_describe(ln, prod),
                unit=_name(ln["uom_id"]) or "", quantity_ordered=_num(ln["product_qty"]),
                unit_price=_price(ln["price_unit"]), taxes=[taxes[t] for t in ln["tax_ids"] if t in taxes],
                quantity_received=_num(ln["qty_received"]), quantity_billed=_num(ln["qty_invoiced"]),
                subtotal=_money(ln["price_subtotal"]),
                billed_on="received quantity" if (prod or {}).get("purchase_method") == "receive" else "ordered quantity",
            ))
        return PurchaseOrder(
            po=po["name"], supplier=self._supplier(po["partner_id"][0]), buyer=_name(po.get("user_id")),
            supplier_reference=po["partner_ref"] or None,
            order_date=po["date_order"] or None, status=po["state"], status_label=PO_STATUS.get(po["state"], po["state"]),
            receipt_status=po["receipt_status"] or None, billing_status=po["invoice_status"] or None,
            currency=_name(po["currency_id"]) or "", amount_untaxed=_money(po["amount_untaxed"]),
            amount_tax=_money(po["amount_tax"]), amount_total=_money(po["amount_total"]), lines=out,
        )

    # -- get_receipts --

    def get_receipts(self, po_ref: str) -> Receipts:
        po = self._find_po(po_ref)
        lines = self._po_lines(po["id"])
        number = {ln["id"]: n for n, ln in enumerate(lines, start=1)}
        products = self._products({ln["product_id"][0] for ln in lines if ln["product_id"]})
        moves = self.odoo.search_read("stock.move", [("purchase_line_id", "in", list(number))], [
            "purchase_line_id", "picking_id", "product_id", "quantity", "product_uom_qty", "state"], order="id")
        expected: dict[int, D] = {}
        for mv in moves:
            if mv["state"] not in ("done", "cancel"):
                lid = mv["purchase_line_id"][0]
                expected[lid] = expected.get(lid, D(0)) + D(str(mv["product_uom_qty"]))
        totals = []
        for ln in lines:
            prod = products.get(ln["product_id"][0], {}) if ln["product_id"] else {}
            totals.append(ReceiptLineTotal(
                line=number[ln["id"]], product_code=prod.get("default_code") or None, description=_describe(ln, prod),
                unit=_name(ln["uom_id"]) or "", quantity_ordered=_num(ln["product_qty"]),
                quantity_received=_num(ln["qty_received"]), quantity_still_expected=_num(expected.get(ln["id"], 0)),
                receipt_required=prod.get("type") != "service",
            ))
        picking_ids = sorted({mv["picking_id"][0] for mv in moves if mv["picking_id"]})
        receipts = []
        if picking_ids:
            pickings = self.odoo.call("stock.picking", "read", picking_ids,
                                      ["name", "state", "date_done", "scheduled_date", "note"])
            for pk in pickings:
                pk_lines = []
                for mv in moves:
                    if mv["picking_id"] and mv["picking_id"][0] == pk["id"]:
                        prod = products.get(mv["product_id"][0], {}) if mv["product_id"] else {}
                        qty = mv["quantity"] if pk["state"] == "done" else mv["product_uom_qty"]
                        pk_lines.append(ReceiptLine(line=number[mv["purchase_line_id"][0]],
                                                    product_code=prod.get("default_code") or None, quantity=_num(qty)))
                receipts.append(Receipt(receipt=pk["name"], status=pk["state"], date_done=pk["date_done"] or None,
                                        scheduled_date=pk["scheduled_date"] or None, note=_text(pk["note"]),
                                        lines=pk_lines))
        return Receipts(po=po["name"], supplier=po["partner_id"][1], receipt_status=po["receipt_status"] or None,
                        lines=totals, receipts=receipts)

    # -- get_vendor_bill --

    BILL_FIELDS = ["name", "ref", "partner_id", "move_type", "invoice_date", "invoice_date_due", "state",
                   "payment_state", "currency_id", "amount_untaxed", "amount_tax", "amount_total", "amount_residual",
                   "invoice_origin", "create_uid", "duplicated_ref_ids"]

    def _bill(self, row: dict) -> VendorBill:
        lines = self.odoo.search_read("account.move.line", [("move_id", "=", row["id"]), ("display_type", "=", "product")], [
            "product_id", "name", "quantity", "product_uom_id", "price_unit", "price_subtotal", "tax_ids",
            "purchase_line_id"], order="sequence, id")
        products = self._products({ln["product_id"][0] for ln in lines if ln["product_id"]})
        taxes = self._tax_names({t for ln in lines for t in ln["tax_ids"]})
        # Which PO, and which line number on it, each bill line is matched to.
        pol_ids = sorted({ln["purchase_line_id"][0] for ln in lines if ln["purchase_line_id"]})
        pol_place: dict[int, tuple[str, int]] = {}
        if pol_ids:
            orders = {r["order_id"][0]: r["order_id"][1] for r in
                      self.odoo.call("purchase.order.line", "read", pol_ids, ["order_id"])}
            for order_id, order_name in orders.items():
                for n, ln in enumerate(self._po_lines(order_id), start=1):
                    pol_place[ln["id"]] = (order_name, n)
        out = []
        for ln in lines:
            place = pol_place.get(ln["purchase_line_id"][0]) if ln["purchase_line_id"] else None
            prod = products.get(ln["product_id"][0], {}) if ln["product_id"] else {}
            out.append(BillLine(
                product_code=prod.get("default_code") or None, description=_describe(ln, prod),
                unit=_name(ln["product_uom_id"]), quantity=_num(ln["quantity"]), unit_price=_price(ln["price_unit"]),
                subtotal=_money(ln["price_subtotal"]), taxes=[taxes[t] for t in ln["tax_ids"] if t in taxes],
                po=place[0] if place else None, po_line=place[1] if place else None,
            ))
        pos = sorted({p for p, _ in pol_place.values()})
        dup_names = []
        if row["duplicated_ref_ids"]:
            dup_names = [r["name"] for r in self.odoo.call("account.move", "read", row["duplicated_ref_ids"], ["name"])]
        return VendorBill(
            bill=row["name"] or "/", odoo_id=row["id"], supplier_reference=row["ref"] or None,
            supplier=self._supplier(row["partner_id"][0]),
            kind="vendor bill" if row["move_type"] == "in_invoice" else "vendor credit note",
            invoice_date=row["invoice_date"] or None, due_date=row["invoice_date_due"] or None,
            status=row["state"], status_label=BILL_STATUS.get(row["state"], row["state"]),
            payment_status=row["payment_state"] or None,
            payment_status_label=PAYMENT_STATUS.get(row["payment_state"]) if row["payment_state"] else None,
            currency=_name(row["currency_id"]) or "", amount_untaxed=_money(row["amount_untaxed"]),
            amount_tax=_money(row["amount_tax"]), amount_total=_money(row["amount_total"]),
            amount_due=_money(row["amount_residual"]), purchase_orders=pos or ([row["invoice_origin"]] if row["invoice_origin"] else []),
            created_by=_name(row["create_uid"]), odoo_duplicate_warning=dup_names, lines=out,
        )

    def get_vendor_bill(self, bill_ref: str) -> BillLookup:
        ref = clean_ref(bill_ref, "Bill reference")
        rows = self.odoo.search_read("account.move", [
            ("move_type", "in", ["in_invoice", "in_refund"]), "|", ("name", "=ilike", ref), ("ref", "=ilike", ref),
        ], self.BILL_FIELDS, order="invoice_date, id", limit=20)
        if not rows:
            raise NotFound(f"No vendor bill matches {ref!r}. Use Odoo's bill number (like BILL/26-27/10/0012) "
                           "or the supplier's invoice number.")
        matches = [self._bill(r) for r in rows]
        warning = None
        if len(matches) > 1:
            suppliers = {m.supplier.name for m in matches}
            names = ", ".join(m.bill for m in matches)
            if len(suppliers) == 1:
                warning = (f"{len(matches)} bills from {suppliers.pop()} share the reference {ref!r} ({names}). "
                           "This may be a duplicate invoice.")
            else:
                warning = f"{len(matches)} bills match {ref!r} ({names}), from different suppliers."
        return BillLookup(query=ref, matches=matches, warning=warning)

    # -- get_bills_for_po --

    def get_bills_for_po(self, po_ref: str) -> BillsForPO:
        po = self._find_po(po_ref)
        pol_ids = [ln["id"] for ln in self._po_lines(po["id"])]
        via_lines: set[int] = set()
        if pol_ids:
            via_lines = {r["move_id"][0] for r in self.odoo.search_read(
                "account.move.line", [("purchase_line_id", "in", pol_ids)], ["move_id"])}
        via_origin = set(self.odoo.call("account.move", "search", [
            ("move_type", "in", ["in_invoice", "in_refund"]), ("invoice_origin", "=ilike", po["name"])]))
        ids = sorted(via_lines | via_origin)
        rows = self.odoo.search_read("account.move", [
            ("id", "in", ids), ("move_type", "in", ["in_invoice", "in_refund"])], [
            "name", "ref", "move_type", "invoice_date", "invoice_date_due", "state", "payment_state", "currency_id",
            "amount_untaxed", "amount_tax", "amount_total", "amount_residual", "create_uid"],
            order="invoice_date, id") if ids else []

        # Each bill's product lines, with the PO line they're matched to (numbered as get_purchase_order does).
        line_no = {pid: n for n, pid in enumerate(pol_ids, start=1)}
        bill_lines = self.odoo.search_read("account.move.line", [
            ("move_id", "in", ids), ("display_type", "=", "product")], [
            "move_id", "product_id", "quantity", "price_unit", "purchase_line_id"], order="sequence, id") if ids else []
        products = self._products({ln["product_id"][0] for ln in bill_lines if ln["product_id"]})
        lines_by_bill: dict[int, list[POBillLine]] = {}
        for ln in bill_lines:
            prod = products.get(ln["product_id"][0], {}) if ln["product_id"] else {}
            lines_by_bill.setdefault(ln["move_id"][0], []).append(POBillLine(
                po_line=line_no.get(ln["purchase_line_id"][0]) if ln["purchase_line_id"] else None,
                product_code=prod.get("default_code") or None, quantity=_num(ln["quantity"]),
                unit_price=_price(ln["price_unit"])))

        bills, net, due = [], D(0), D(0)
        for r in rows:
            sign = -1 if r["move_type"] == "in_refund" else 1
            if r["state"] == "posted":
                net += sign * D(str(r["amount_untaxed"]))
                due += sign * D(str(r["amount_residual"]))
            bills.append(POBill(
                bill=r["name"] or "/", odoo_id=r["id"],
                kind="vendor bill" if r["move_type"] == "in_invoice" else "vendor credit note",
                supplier_reference=r["ref"] or None, invoice_date=r["invoice_date"] or None,
                due_date=r["invoice_date_due"] or None, status=r["state"],
                status_label=BILL_STATUS.get(r["state"], r["state"]), payment_status=r["payment_state"] or None,
                payment_status_label=PAYMENT_STATUS.get(r["payment_state"]) if r["payment_state"] else None,
                currency=_name(r["currency_id"]) or "", amount_untaxed=_money(r["amount_untaxed"]),
                amount_tax=_money(r["amount_tax"]), amount_total=_money(r["amount_total"]),
                amount_due=_money(r["amount_residual"]), created_by=_name(r["create_uid"]),
                linked_by="PO lines" if r["id"] in via_lines else "source document only",
                lines=lines_by_bill.get(r["id"], []),
            ))

        warnings = []
        refs: dict[str, list[str]] = {}
        for b in bills:
            if b.kind == "vendor bill" and b.status != "cancel" and b.supplier_reference:
                refs.setdefault(b.supplier_reference.upper(), []).append(b.bill)
        for ref, names in refs.items():
            if len(names) > 1:
                warnings.append(f"Supplier invoice number {ref} is on {len(names)} bills ({', '.join(names)}). "
                                "This may be a duplicate.")
        po_untaxed = D(str(po["amount_untaxed"]))
        if net > po_untaxed:
            warnings.append(f"Posted bills come to {_money(net)} ex GST, {_money(net - po_untaxed)} more than "
                            f"the PO total of {_money(po_untaxed)}.")
        return BillsForPO(po=po["name"], supplier=po["partner_id"][1], po_amount_untaxed=_money(po_untaxed),
                          billing_status=po["invoice_status"] or None, bills=bills,
                          posted_net_untaxed=_money(net), net_amount_due=_money(due), warnings=warnings)

    # -- get_supplier --

    SUPPLIER_FIELDS = ["name", "vat", "ref", "email", "street", "street2", "city", "state_id", "zip", "active",
                       "property_supplier_payment_term_id"]

    def get_supplier(self, abn: str | None = None, name: str | None = None) -> SupplierLookup:
        """Suppliers by ABN or by name, archived ones included (they come back with active=False)."""
        base: list = [("supplier_rank", ">", 0), ("active", "in", [True, False])]
        if abn is not None:
            digits = re.sub(r"\D", "", abn)
            if len(digits) != 11 or not re.fullmatch(r"[\d ]+", abn.strip()):
                raise InputError(f"ABN {abn!r} doesn't look right. An ABN is 11 digits, e.g. 76 367 121 947.")
            query = format_abn(digits)
            domain = base + ["|", ("vat", "=", query), ("vat", "=", digits)]
        elif name is not None:
            query = " ".join(name.split())
            if not 2 <= len(query) <= 100 or re.search(r"[%_\\]", query):
                raise InputError("Supplier name must be 2 to 100 characters, with no % or _ wildcards.")
            domain = base + [("name", "ilike", query)]
        else:
            raise InputError("Give the supplier's ABN or name.")
        rows = self.odoo.search_read("res.partner", domain, self.SUPPLIER_FIELDS, order="name, id", limit=10)
        matches = []
        for r in rows:
            place = " ".join(x for x in (r["city"] or None, _name(r["state_id"]), r["zip"] or None) if x)
            matches.append(SupplierRecord(
                name=r["name"], abn=format_abn(r["vat"]) if r["vat"] else None, code=r["ref"] or None,
                email=r["email"] or None, payment_terms=_name(r["property_supplier_payment_term_id"]),
                address=[x for x in (r["street"] or None, r["street2"] or None, place or None) if x],
                active=bool(r["active"]),
            ))
        what = f"ABN {query}" if abn is not None else f"a name like {query!r}"
        if not matches:
            message = f"No supplier in Odoo has {what}."
        else:
            message = f"{len(matches)} supplier(s) with {what}."
            archived = [m.name for m in matches if not m.active]
            if archived:
                message += f" Archived (not active): {', '.join(archived)}."
        return SupplierLookup(query=query, matches=matches, message=message)

    # -- list_open_bills --

    def _find_supplier(self, text: str) -> tuple[int, Supplier]:
        query = (text or "").strip()
        if not 1 <= len(query) <= 100:
            raise InputError("Supplier must be a name, ABN or supplier code (e.g. V1001), up to 100 characters.")
        base = [("supplier_rank", ">", 0)]
        digits = re.sub(r"\D", "", query)
        fields = ["name", "vat", "ref"]
        if len(digits) == 11 and re.fullmatch(r"[\d ]+", query):  # an ABN, formatted or not
            rows = self.odoo.search_read("res.partner", base + ["|", ("vat", "=", format_abn(digits)),
                                                                ("vat", "=", digits)], fields, limit=10)
        else:
            rows = self.odoo.search_read("res.partner", base + [("ref", "=ilike", query)], fields, limit=10)
            if not rows:
                rows = self.odoo.search_read("res.partner", base + [("name", "ilike", query)], fields, limit=10)
                exact = [r for r in rows if r["name"].lower() == query.lower()]
                rows = exact or rows
        if not rows:
            raise NotFound(f"No supplier matches {query!r}. Try the supplier's name, ABN or code (e.g. V1001).")
        if len(rows) > 1:
            names = "; ".join(r["name"] for r in rows[:8])
            raise InputError(f"{query!r} matches {len(rows)} suppliers ({names}). Be more specific, or use the ABN "
                             "or supplier code.")
        r = rows[0]
        return r["id"], Supplier(name=r["name"], abn=format_abn(r["vat"]) if r["vat"] else None, code=r["ref"] or None)

    def list_open_bills(self, supplier: str | None = None, limit: int = 50) -> OpenBills:
        if not 1 <= limit <= MAX_OPEN_BILLS:
            raise InputError(f"limit must be between 1 and {MAX_OPEN_BILLS}.")
        domain: list = [("move_type", "=", "in_invoice"),
                        "|", ("state", "=", "draft"), "&", ("state", "=", "posted"), ("payment_state", "in", UNPAID)]
        found = None
        if supplier is not None:
            partner_id, found = self._find_supplier(supplier)
            domain.append(("commercial_partner_id", "=", partner_id))
        total = self.odoo.call("account.move", "search_count", domain)
        rows = self.odoo.search_read("account.move", domain, [
            "name", "ref", "partner_id", "invoice_date", "invoice_date_due", "state", "payment_state", "amount_total",
            "amount_residual", "invoice_origin"], order="invoice_date_due, invoice_date, id", limit=limit)
        bills = [OpenBill(
            bill=r["name"] or "/", odoo_id=r["id"], supplier_reference=r["ref"] or None, supplier=r["partner_id"][1],
            invoice_date=r["invoice_date"] or None, due_date=r["invoice_date_due"] or None, status=r["state"],
            payment_status=r["payment_state"] or None, amount_total=_money(r["amount_total"]),
            amount_due=_money(r["amount_residual"]), purchase_orders=r["invoice_origin"] or None,
        ) for r in rows]
        return OpenBills(supplier=found, total_open=total, shown=len(bills), bills=bills)

    # -- create_draft_bill --

    def create_draft_bill(self, po_ref: str, lines: list[DraftLine], bill_ref: str | None = None,
                          invoice_date: date | None = None, today: date | None = None) -> DraftBillResult:
        today = today or date.today()
        if not lines:
            raise InputError("Give at least one line to bill.")
        if len(lines) > MAX_DRAFT_LINES:
            raise InputError(f"A draft bill can have at most {MAX_DRAFT_LINES} lines; got {len(lines)}.")
        repeated = sorted({ln.po_line for ln in lines if sum(x.po_line == ln.po_line for x in lines) > 1})
        if repeated:
            raise InputError(f"PO line {', '.join(map(str, repeated))} appears more than once. Combine it into one line.")
        ref = clean_ref(bill_ref, "Supplier invoice number") if bill_ref is not None else None
        if invoice_date is not None and invoice_date > today:
            raise InputError(f"Invoice date {invoice_date.isoformat()} is in the future.")

        po = self._find_po(po_ref)
        if po["state"] != "purchase":
            raise InputError(f"PO {po['name']} is {PO_STATUS.get(po['state'], po['state']).lower()}. Only confirmed "
                             "purchase orders can be billed.")
        po_lines = self._po_lines(po["id"])
        products = self._products({ln["product_id"][0] for ln in po_lines if ln["product_id"]})
        warnings: list[str] = []
        invoice_lines = []
        for ln in lines:
            if ln.po_line > len(po_lines):
                raise InputError(f"PO {po['name']} has {len(po_lines)} line(s); there's no line {ln.po_line}.")
            pol = po_lines[ln.po_line - 1]
            po_price = D(str(pol["price_unit"]))
            price = ln.unit_price if ln.unit_price is not None else po_price
            prod = products.get(pol["product_id"][0], {}) if pol["product_id"] else {}
            unit = _name(pol["uom_id"]) or ""
            if price > po_price:
                pct = (price - po_price) / po_price * 100 if po_price else D(0)
                warnings.append(f"Line {ln.po_line}: unit price {_price(price)} is {pct:.2f}% above the PO price "
                                f"{_price(po_price)}.")
            received, billed = D(str(pol["qty_received"])), D(str(pol["qty_invoiced"]))
            basis = received if prod.get("purchase_method") == "receive" else D(str(pol["product_qty"]))
            word = "received" if prod.get("purchase_method") == "receive" else "ordered"
            if ln.quantity > basis - billed:
                warnings.append(f"Line {ln.po_line}: billing {_num(ln.quantity)} {unit}, but only {_num(basis - billed)} "
                                f"{word} and not yet billed ({word} {_num(basis)}, already billed {_num(billed)}).")
            invoice_lines.append((0, 0, {
                "product_id": pol["product_id"][0] if pol["product_id"] else False, "name": _describe(pol, prod),
                "quantity": float(ln.quantity), "price_unit": float(price),
                "tax_ids": [(6, 0, pol["tax_ids"])], "purchase_line_id": pol["id"],
            }))
        if ref:
            same = self.odoo.search_read("account.move", [
                ("move_type", "=", "in_invoice"), ("partner_id", "=", po["partner_id"][0]), ("ref", "=ilike", ref),
                ("state", "!=", "cancel")], ["name"], limit=5)
            if same:
                warnings.append(f"{po['partner_id'][1]} already has bill(s) with reference {ref!r}: "
                                f"{', '.join(r['name'] or '/' for r in same)}. This may be a duplicate.")

        vals = {"move_type": "in_invoice", "partner_id": po["partner_id"][0], "invoice_origin": po["name"],
                "invoice_line_ids": invoice_lines}
        if ref:
            vals["ref"] = ref
        if invoice_date:
            vals["invoice_date"] = invoice_date.isoformat()
        move_id = self.odoo.call("account.move", "create", vals)
        row = self.odoo.search_read("account.move", [("id", "=", move_id)], self.BILL_FIELDS + ["auto_post"])[0]
        if row["state"] != "draft" or row.get("auto_post") not in (None, False, "no"):
            raise OdooError(f"Odoo created bill id {move_id}, but it isn't a plain draft (status {row['state']}, "
                            f"auto-post {row.get('auto_post')}). Check it in Odoo before anything else happens.")
        return DraftBillResult(
            bill=self._bill(row), warnings=warnings,
            message=(f"Created a DRAFT vendor bill for {po['name']} ({po['partner_id'][1]}). It is not posted and "
                     "won't be paid until someone reviews and posts it in Odoo."),
        )
