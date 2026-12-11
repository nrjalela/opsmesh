"""Seed the local Odoo with Corio Packaging's purchasing history, including planted AP mistakes.

    docker compose up -d                                  # see "Running Odoo locally" in the README
    .venv/bin/python -m scripts.seed_odoo                 # seed a fresh database, verify, write the manifest
    .venv/bin/python -m scripts.seed_odoo --verify        # re-check a seeded database against the manifest
    .venv/bin/python -m scripts.seed_odoo --plan          # print the plan; doesn't touch Odoo
    .venv/bin/python -m scripts.seed_odoo --agent-user    # only create/update the OpsMesh Agent login

Through Odoo's XML-RPC API it creates 8 suppliers, 20 products, 30 purchase
orders, goods receipts for most of them, and 27 vendor bills. Six bills carry a
deliberate mistake for the agents to catch. Three more are near misses: they sit
just inside tolerance and must NOT be flagged, so false positives can be
measured too. Every case is recorded in data/odoo/seed_manifest.json.

The plan is built in plain Python (`build_plan`) and comes out the same on every
run, so the tests check it offline against the real match engine. `apply_plan`
then writes it to Odoo. Suppliers and products come from the existing synthetic
catalogue (same names and ABNs as data/master/vendors.json).

Connection settings come from .env: ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PASSWORD (the admin,
used for seeding), plus ODOO_AGENT_USER and ODOO_AGENT_PASSWORD for the "OpsMesh Agent" login
that the seed creates for the MCP server (opsmesh/mcp/odoo_server.py).
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal as D

from opsmesh.config import DATA_DIR, MASTER_DIR, ROOT, load_company, load_tolerances
from opsmesh.data.catalog import VENDOR_BY_ID
from opsmesh.engine.abn import format_abn
from opsmesh.engine.money import cents
from opsmesh.erp.odoo_client import OdooClient, OdooError, OdooSettings
from scripts.hard_invoices import manifest_entries

SEED = 20261204
ODOO_SERIES = "20.0"  # the image pinned in docker-compose.yml
MANIFEST_PATH = DATA_DIR / "odoo" / "seed_manifest.json"

FIRST_ORDER = date(2026, 9, 28)
LAST_DATE = date(2026, 12, 3)  # nothing is dated after this
GST_RATE = D("0.10")

# Eight suppliers from the catalogue, and the 20 products bought from them.
PRODUCTS_BY_SUPPLIER: dict[str, tuple[str, ...]] = {
    "V1001": ("RES-PET-BTL", "RES-HDPE-BM", "RES-PP-HOMO"),
    "V1002": ("CTN-RSC-400", "CTN-DIV-12", "SHT-BC-1200"),
    "V1003": ("INK-FLX-CY", "INK-FLX-MG", "VAR-OPV-W"),
    "V1004": ("FRT-LOCAL", "FRT-WHARF"),
    "V1006": ("FLM-STR-23", "FLM-STR-17H"),
    "V1007": ("PAL-AUS-STD", "PAL-EXP-HT"),
    "V1008": ("MRO-BRG-6205", "MRO-VBELT-B52", "MRO-GLV-NIT"),
    "V1011": ("CHM-NAOH-30", "CHM-ACID-CIP"),
}
FREIGHT_SUPPLIER = "V1004"

# Typical order sizes: (low, high, step) in the product's unit of measure.
QTY_RANGE: dict[str, tuple[int, int, int]] = {
    "RES-PET-BTL": (4, 16, 1), "RES-HDPE-BM": (4, 16, 1), "RES-PP-HOMO": (4, 16, 1),
    "CTN-RSC-400": (5000, 30000, 1000), "CTN-DIV-12": (5000, 40000, 1000), "SHT-BC-1200": (1000, 8000, 250),
    "INK-FLX-CY": (100, 600, 20), "INK-FLX-MG": (100, 600, 20), "VAR-OPV-W": (200, 800, 50),
    "FRT-LOCAL": (2, 8, 1), "FRT-WHARF": (1, 4, 1),
    "FLM-STR-23": (60, 240, 12), "FLM-STR-17H": (48, 192, 12),
    "PAL-AUS-STD": (100, 400, 20), "PAL-EXP-HT": (100, 400, 20),
    "MRO-BRG-6205": (20, 100, 10), "MRO-VBELT-B52": (10, 60, 5), "MRO-GLV-NIT": (20, 120, 10),
    "CHM-NAOH-30": (6000, 20000, 500), "CHM-ACID-CIP": (2, 10, 1),
}

# Catalogue units that exist in Odoo; everything else (ea, roll, box, trip, drum) is "Units".
ODOO_UOM = {"t": "t", "kg": "kg", "L": "L"}

# What happens to each of the 30 POs, by position in date order.
FREIGHT_SLOTS = {5, 17}
CASE_SLOTS = {3: "NM2", 8: "M1", 10: "DUP", 12: "M2", 15: "NM1", 19: "M3", 21: "NM3", 22: "M4"}
RECEIVED_NOT_BILLED = {25, 26}
PARTIAL_NOT_BILLED = {27}
NOT_RECEIVED = {28, 29}


# --- the plan -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Supplier:
    vendor_id: str
    name: str
    abn: str
    email: str
    terms: str  # NET14 / NET30 / EOM30
    street: str
    city: str
    state: str
    zip: str


@dataclass(frozen=True)
class Product:
    code: str
    name: str
    uom: str
    price: D  # ex GST, the agreed PO price
    vendor_id: str
    line_type: str  # goods (three-way match) or service (two-way)


@dataclass
class POLine:
    code: str
    qty: D
    price: D
    received: D = D(0)  # planned goods-receipt quantity (services: not receipted)


@dataclass
class PurchaseOrder:
    key: str  # PO01..PO30 in date order; Odoo names them P00001..P00030 on a fresh database
    vendor_id: str
    order_date: date
    lines: list[POLine]
    receipt_date: date | None = None
    receipt_note: str | None = None

    @property
    def is_service(self) -> bool:
        return self.vendor_id == FREIGHT_SUPPLIER

    @property
    def receipt_status(self) -> str:
        if self.is_service:
            return "service (no receipt)"
        received = sum(ln.received for ln in self.lines)
        if received == 0:
            return "not received"
        return "full" if all(ln.received == ln.qty for ln in self.lines) else "partial"


@dataclass
class BillLine:
    code: str
    qty: D
    price: D
    po_line: int | None  # 1-based line on the PO; None when the bill has no PO


@dataclass
class Bill:
    key: str
    vendor_id: str
    ref: str  # the supplier's invoice number
    invoice_date: date
    po_key: str | None
    lines: list[BillLine]
    case_id: str | None = None
    note: str | None = None

    @property
    def subtotal(self) -> D:
        return sum((cents(ln.qty * ln.price) for ln in self.lines), D(0))

    @property
    def total(self) -> D:
        return self.subtotal + cents(self.subtotal * GST_RATE)


@dataclass(frozen=True)
class Case:
    id: str
    category: str  # "mismatch" or "near_miss_clean"
    type: str
    expected_exception: str | None  # opsmesh.engine.matching.ExceptionType value, None = must not be flagged
    bill_key: str
    line: int | None  # 1-based bill line the case is about
    summary: str
    odoo_warns_natively: bool = False

    @property
    def should_flag(self) -> bool:
        return self.category == "mismatch"


@dataclass
class Plan:
    suppliers: list[Supplier]
    products: list[Product]
    purchase_orders: list[PurchaseOrder]
    bills: list[Bill] = field(default_factory=list)
    cases: list[Case] = field(default_factory=list)

    def supplier(self, vendor_id: str) -> Supplier:
        return next(s for s in self.suppliers if s.vendor_id == vendor_id)

    def product(self, code: str) -> Product:
        return next(p for p in self.products if p.code == code)

    def po(self, key: str) -> PurchaseOrder:
        return next(p for p in self.purchase_orders if p.key == key)

    def bill(self, key: str) -> Bill:
        return next(b for b in self.bills if b.key == key)

    def bills_in_posting_order(self) -> list[Bill]:
        return sorted(self.bills, key=lambda b: (b.invoice_date, b.key))


def _suppliers() -> list[Supplier]:
    abns = {v["vendor_id"]: v["abn"] for v in json.loads((MASTER_DIR / "vendors.json").read_text())}
    out = []
    for vid in PRODUCTS_BY_SUPPLIER:
        spec = VENDOR_BY_ID[vid]
        street, locality = spec.address
        city, state, postcode = re.fullmatch(r"(.+) ([A-Z]{2,3}) (\d{4})", locality).groups()
        out.append(Supplier(vid, spec.name, abns[vid], spec.email, spec.terms, street, city, state, postcode))
    return out


def _products() -> list[Product]:
    out = []
    for vid, codes in PRODUCTS_BY_SUPPLIER.items():
        items = {it.code: it for it in VENDOR_BY_ID[vid].items}
        for code in codes:
            it = items[code]
            out.append(Product(code, it.description, it.uom, it.price, vid, it.line_type))
    return out


def build_plan(seed: int = SEED) -> Plan:
    """Everything the seed will create, decided up front. Same seed, same plan."""
    rng = random.Random(seed)
    plan = Plan(suppliers=_suppliers(), products=_products(), purchase_orders=[])
    price = {p.code: p.price for p in plan.products}

    def qty(code: str) -> D:
        lo, hi, step = QTY_RANGE[code]
        return D(rng.randrange(lo, hi + 1, step))

    def line(code: str, q: int | D | None = None, received: int | D | None = None) -> POLine:
        q = qty(code) if q is None else D(q)
        return POLine(code, q, price[code], q if received is None else D(received))

    goods_suppliers = [v for v in PRODUCTS_BY_SUPPLIER if v != FREIGHT_SUPPLIER]
    rng.shuffle(goods_suppliers)
    rotation = iter(goods_suppliers * 5)

    # --- 30 purchase orders ---
    for i in range(30):
        order_date = FIRST_ORDER + timedelta(days=int(i * 1.8))
        role = CASE_SLOTS.get(i)
        note = None
        if i in FREIGHT_SLOTS:
            vid, lines = FREIGHT_SUPPLIER, [line("FRT-LOCAL"), line("FRT-WHARF")]
            for ln in lines:
                ln.received = D(0)
        elif role == "NM2":
            vid, lines = "V1001", [line("RES-PET-BTL", 9), line("RES-PP-HOMO", 6)]
        elif role == "M1":
            vid, lines = "V1003", [line("INK-FLX-CY", 400), line("VAR-OPV-W", 300)]
        elif role == "M2":
            vid, lines = "V1011", [line("CHM-NAOH-30", 18000)]
        elif role == "NM1":
            vid, lines = "V1006", [line("FLM-STR-23", 120), line("FLM-STR-17H", 96)]
        elif role == "M3":
            vid, lines = "V1007", [line("PAL-AUS-STD", 300, received=280)]
            note = "20 of 300 pallets rejected at the dock: broken bearers. Supplier notified."
        elif role == "NM3":
            vid, lines = "V1002", [line("CTN-RSC-400", 20000, received=12000), line("CTN-DIV-12", 15000)]
            note = "Part delivery: 12,000 of 20,000 RSC cartons. Balance on backorder."
        elif role == "M4":
            vid, lines = "V1008", [line("MRO-BRG-6205", 60, received=0), line("MRO-GLV-NIT", 40, received=0)]
        else:
            vid = next(rotation)
            codes = PRODUCTS_BY_SUPPLIER[vid]
            n = min(len(codes), rng.choice([1, 1, 2, 2, 3]))
            lines = [line(c) for c in rng.sample(codes, n)]
            if i in PARTIAL_NOT_BILLED:
                lines[0].received = (lines[0].qty / 2).quantize(D(1))
                note = "Part delivery. Balance on backorder."
            elif i in NOT_RECEIVED:
                for ln in lines:
                    ln.received = D(0)

        po = PurchaseOrder(f"PO{i + 1:02d}", vid, order_date, lines, receipt_note=note)
        if not po.is_service and po.receipt_status != "not received":
            po.receipt_date = min(order_date + timedelta(days=rng.randint(4, 9)), LAST_DATE)
        plan.purchase_orders.append(po)

    # --- supplier invoice numbers, in each supplier's own format ---
    next_number = {vid: rng.randint(1200, 8800) for vid in PRODUCTS_BY_SUPPLIER}

    def new_ref(vid: str) -> str:
        next_number[vid] += rng.randint(3, 40)  # other customers' invoices in between
        return VENDOR_BY_ID[vid].number_format.format(n=next_number[vid])

    def bill_for(po: PurchaseOrder, *, qty_from: str = "received", prices: dict[str, D] | None = None) -> Bill:
        prices = prices or {}
        lines = []
        for n, ln in enumerate(po.lines, start=1):
            q = ln.qty if (qty_from == "ordered" or po.is_service) else ln.received
            if q:
                lines.append(BillLine(ln.code, q, prices.get(ln.code, ln.price), n))
        base = po.receipt_date or po.order_date
        when = min(base + timedelta(days=rng.randint(1, 6) if po.receipt_date else rng.randint(3, 8)), LAST_DATE)
        if not po.receipt_date and not po.is_service:  # billed before anything arrived
            when = min(po.order_date + timedelta(days=12), LAST_DATE)
        bill = Bill(f"B{len(plan.bills) + 1:02d}", po.vendor_id, "", when, po.key, lines)
        plan.bills.append(bill)
        return bill

    def case(cid: str, category: str, ctype: str, expected: str | None, bill: Bill, line_no: int | None,
             summary: str, **kw) -> None:
        bill.case_id = cid
        plan.cases.append(Case(cid, category, ctype, expected, bill.key, line_no, summary, **kw))

    # --- 27 vendor bills ---
    dup_source: Bill | None = None
    for i, po in enumerate(plan.purchase_orders):
        role = CASE_SLOTS.get(i)
        if i in RECEIVED_NOT_BILLED | PARTIAL_NOT_BILLED | NOT_RECEIVED:
            continue  # waiting on the supplier's invoice (or the goods)
        if role == "M1":
            b = bill_for(po, prices={"INK-FLX-CY": D("12.91")})
            case("M1", "mismatch", "price_over_po_pct", "price_variance", b, 1,
                 "Cyan ink billed at $12.91/kg against a PO price of $12.35 (+4.53%). Only $224 over on the "
                 "line, but it breaks the 2% limit.")
        elif role == "M2":
            b = bill_for(po, prices={"CHM-NAOH-30": D("1.45")})
            case("M2", "mismatch", "price_over_po_dollar_cap", "price_variance", b, 1,
                 "Caustic soda billed at $1.45/L against $1.425 (+1.75%, inside 2%), but on 18,000 L that's "
                 "$450 over the PO, which breaks the $250-per-line cap.")
        elif role == "NM1":
            b = bill_for(po, prices={"FLM-STR-23": D("39.23")})
            case("NM1", "near_miss_clean", "price_just_under_pct_limit", None, b, 1,
                 "Stretch film billed at $39.23 against $38.50 (+1.90%, $87.60 on the line). Just inside the "
                 "2% limit, so it must not be flagged.")
        elif role == "NM2":
            b = bill_for(po, prices={"RES-PET-BTL": D("1807.75")})
            case("NM2", "near_miss_clean", "price_just_under_dollar_cap", None, b, 1,
                 "PET resin billed at $1,807.75/t against $1,780 (+1.56%). On 9 t that's $249.75 over the PO, "
                 "25 cents inside the $250 cap, so it must not be flagged.")
        elif role == "M3":
            b = bill_for(po, qty_from="ordered")
            case("M3", "mismatch", "qty_billed_over_received", "short_shipped", b, 1,
                 "300 pallets billed, but only 280 were received (20 rejected at the dock for broken bearers).")
        elif role == "NM3":
            b = bill_for(po)
            case("NM3", "near_miss_clean", "partial_receipt_billed_exactly", None, b, 1,
                 "Partial delivery (12,000 of 20,000 cartons) billed for exactly the 12,000 received. The PO "
                 "isn't fully received, but the bill is correct, so it must not be flagged.")
        elif role == "M4":
            b = bill_for(po, qty_from="ordered")
            case("M4", "mismatch", "billed_with_no_receipt", "missing_goods_receipt", b, 1,
                 "Bearings and gloves billed in full, but no goods receipt has been recorded against the PO.")
        else:
            b = bill_for(po)
            if role == "DUP":
                dup_source = b

    # A bill with no purchase order at all.
    no_po = Bill(f"B{len(plan.bills) + 1:02d}", "V1008", "", date(2026, 11, 12), None, [
        BillLine("MRO-VBELT-B52", D(25), price["MRO-VBELT-B52"], None),
        BillLine("MRO-GLV-NIT", D(30), price["MRO-GLV-NIT"], None),
    ])
    plan.bills.append(no_po)
    case("M5", "mismatch", "bill_without_po", "po_not_found", no_po, None,
         "V-belts and gloves billed with no purchase order. Nobody raised a PO, so nothing confirms they were "
         "ordered, at what price, or received.")

    # Supplier invoice numbers rise with the invoice date, as they would in each supplier's billing system.
    for b in plan.bills_in_posting_order():
        b.ref = new_ref(b.vendor_id)

    # The same invoice entered a second time: the supplier resent it and nobody noticed.
    assert dup_source is not None
    dup = Bill(f"B{len(plan.bills) + 1:02d}", dup_source.vendor_id, dup_source.ref, dup_source.invoice_date,
               dup_source.po_key, [BillLine(ln.code, ln.qty, ln.price, ln.po_line) for ln in dup_source.lines],
               note=f"Resent by the supplier and entered again; same invoice as {dup_source.key}.")
    plan.bills.append(dup)
    case("M6", "mismatch", "duplicate_bill_number", "duplicate_invoice", dup, None,
         f"Bill {dup.ref} entered twice for the same supplier, same lines and amount. Paying both would pay "
         "the invoice twice.", odoo_warns_natively=True)

    return plan


# --- Odoo over XML-RPC (the shared client is opsmesh/erp/odoo_client.py) -----------------------------

def connect() -> OdooClient:
    """Log in as the admin from .env. `docker compose up -d` returns before Odoo serves, so wait up to 2 min."""
    odoo = OdooClient(OdooSettings.from_env(), wait_seconds=120,
                      on_wait=lambda: print("Waiting for Odoo to start...", flush=True))
    odoo.connect()
    return odoo


def _dt(d: date, hour: int = 9) -> str:
    return f"{d.isoformat()} {hour:02d}:00:00"


def _setup_company(odoo: OdooClient) -> dict:
    company = load_company()
    street, locality = company.address
    city, state, postcode = re.fullmatch(r"(.+) ([A-Z]{2,3}) (\d{4})", locality).groups()
    au = odoo.one_id("res.country", [("code", "=", "AU")])
    company_id = odoo.call("res.users", "read", [odoo.uid], ["company_id"])[0]["company_id"][0]
    odoo.call("res.company", "write", [company_id], {
        "name": company.name, "vat": format_abn(company.abn), "street": street, "city": city, "zip": postcode,
        "state_id": odoo.one_id("res.country.state", [("code", "=", state), ("country_id", "=", au)]),
        "country_id": au, "email": company.ap_email,
    })
    # Catalogue prices go to 3 decimals (caustic soda is $1.425/L); Odoo's default is 2.
    precision = odoo.one_id("decimal.precision", [("name", "=", "Product Price")])
    odoo.call("decimal.precision", "write", [precision], {"digits": 4})

    terms = {}
    for code, name, delay_type in (("NET14", "Net 14 days", "days_after"), ("NET30", "Net 30 days", "days_after"),
                                   ("EOM30", "30 days end of month", "days_after_end_of_month")):
        days = 14 if code == "NET14" else 30
        terms[code] = odoo.call("account.payment.term", "create", {
            "name": name, "line_ids": [(0, 0, {"value": "percent", "value_amount": 100, "nb_days": days,
                                               "delay_type": delay_type})],
        })
    gst = odoo.one_id("account.tax", [("type_tax_use", "=", "purchase"), ("name", "=", "10% GST"),
                                      ("company_id", "=", company_id)])
    uoms = {u["name"]: u["id"] for u in odoo.search_read("uom.uom", [], ["name"])}
    return {"au": au, "terms": terms, "gst": gst, "uoms": uoms}


def apply_plan(odoo: OdooClient, plan: Plan) -> dict:
    """Write the plan to Odoo. Returns the Odoo ids and names of what it created."""
    if not odoo.version.get("server_serie", "").startswith(ODOO_SERIES):
        sys.exit(f"This seed is written for Odoo {ODOO_SERIES}; the server is {odoo.version.get('server_version')}.")
    if odoo.call("res.partner", "search_count", [("ref", "in", list(PRODUCTS_BY_SUPPLIER))]):
        sys.exit("This database is already seeded. To start over: docker compose down -v && docker compose up -d")

    ctx = _setup_company(odoo)
    out: dict = {"suppliers": {}, "products": {}, "purchase_orders": {}, "bills": {}}

    print(f"Suppliers ({len(plan.suppliers)})")
    for s in plan.suppliers:
        out["suppliers"][s.vendor_id] = odoo.call("res.partner", "create", {
            "name": s.name, "is_company": True, "ref": s.vendor_id, "vat": format_abn(s.abn), "email": s.email,
            "street": s.street, "city": s.city, "zip": s.zip, "country_id": ctx["au"],
            "state_id": odoo.one_id("res.country.state", [("code", "=", s.state), ("country_id", "=", ctx["au"])]),
            "supplier_rank": 1, "property_supplier_payment_term_id": ctx["terms"][s.terms],
        })

    print(f"Products ({len(plan.products)})")
    for p in plan.products:
        goods = p.line_type == "goods"
        out["products"][p.code] = odoo.call("product.product", "create", {
            "name": p.name, "default_code": p.code,
            "type": "consu" if goods else "service", "is_storable": goods,
            # Bill control: goods are billed on received qty (three-way), services on ordered qty (two-way).
            "purchase_method": "receive" if goods else "purchase",
            "uom_id": ctx["uoms"][ODOO_UOM.get(p.uom, "Units")],
            "standard_price": float(p.price), "purchase_ok": True, "sale_ok": False,
            "supplier_taxes_id": [(6, 0, [ctx["gst"]])], "taxes_id": [(6, 0, [])],
            "seller_ids": [(0, 0, {"partner_id": out["suppliers"][p.vendor_id], "price": float(p.price),
                                   "min_qty": 1})],
        })

    print(f"Purchase orders ({len(plan.purchase_orders)}) and goods receipts")
    for po in plan.purchase_orders:
        expected = po.receipt_date or po.order_date + timedelta(days=7)
        po_id = odoo.call("purchase.order", "create", {
            "partner_id": out["suppliers"][po.vendor_id], "date_order": _dt(po.order_date),
            "date_planned": _dt(expected),
            "order_line": [(0, 0, {
                "product_id": out["products"][ln.code], "product_qty": float(ln.qty), "price_unit": float(ln.price),
                "tax_ids": [(6, 0, [ctx["gst"]])], "date_planned": _dt(expected),
            }) for ln in po.lines],
        })
        odoo.call("purchase.order", "button_confirm", [po_id])
        odoo.call("purchase.order", "write", [po_id], {"date_approve": _dt(po.order_date, 10)})
        rec = odoo.call("purchase.order", "read", [po_id], ["name", "order_line", "picking_ids"])[0]
        line_ids = sorted(rec["order_line"])
        info = {"id": po_id, "name": rec["name"], "line_ids": line_ids, "receipts": []}
        if po.receipt_date:
            info["receipts"] = _receive(odoo, po, rec["picking_ids"], line_ids)
        out["purchase_orders"][po.key] = info
        print(f"  {rec['name']}  {plan.supplier(po.vendor_id).name:<42} {po.receipt_status}")

    print(f"Vendor bills ({len(plan.bills)})")
    for bill in plan.bills_in_posting_order():
        po_info = out["purchase_orders"].get(bill.po_key) if bill.po_key else None
        move_id = odoo.call("account.move", "create", {
            "move_type": "in_invoice", "partner_id": out["suppliers"][bill.vendor_id], "ref": bill.ref,
            "invoice_date": bill.invoice_date.isoformat(), "invoice_origin": po_info["name"] if po_info else False,
            "narration": bill.note or False,
            "invoice_line_ids": [(0, 0, {
                "product_id": out["products"][ln.code], "name": plan.product(ln.code).name,
                "quantity": float(ln.qty), "price_unit": float(ln.price), "tax_ids": [(6, 0, [ctx["gst"]])],
                "purchase_line_id": po_info["line_ids"][ln.po_line - 1] if po_info else False,
            }) for ln in bill.lines],
        })
        odoo.call("account.move", "action_post", [move_id])
        rec = odoo.call("account.move", "read", [move_id], ["name", "state", "amount_total"])[0]
        out["bills"][bill.key] = {"id": move_id, "name": rec["name"], "state": rec["state"],
                                  "amount_total": rec["amount_total"]}
        flag = f"  <- {bill.case_id}" if bill.case_id else ""
        print(f"  {rec['name']}  {bill.ref:<14} {po_info['name'] if po_info else '(no PO)':<8} "
              f"${rec['amount_total']:>11,.2f}{flag}")
    return out


def _receive(odoo: OdooClient, po: PurchaseOrder, picking_ids: list[int], line_ids: list[int]) -> list[str]:
    """Validate the PO's receipt for the planned quantities; any balance stays on a backorder."""
    pickings = odoo.search_read("stock.picking", [("id", "in", picking_ids), ("state", "not in", ["done", "cancel"])],
                                ["name", "move_ids"])
    if len(pickings) != 1:
        sys.exit(f"Expected one open receipt for {po.key}, found {len(pickings)}.")
    picking = pickings[0]
    received = {line_ids[n]: ln.received for n, ln in enumerate(po.lines)}
    for move in odoo.search_read("stock.move", [("id", "in", picking["move_ids"])], ["purchase_line_id"]):
        q = received[move["purchase_line_id"][0]]
        odoo.call("stock.move", "write", [move["id"]], {"quantity": float(q), "picked": bool(q)})
    result = odoo.call("stock.picking", "button_validate", [picking["id"]],
                       context={"skip_backorder": True, "picking_ids_not_to_backorder": []})
    if isinstance(result, dict):
        sys.exit(f"Odoo asked for a wizard while validating {picking['name']}: {result.get('res_model')}")
    when = _dt(po.receipt_date, 14)
    odoo.call("stock.picking", "write", [picking["id"]], {"date_done": when, "note": po.receipt_note or False})
    odoo.call("stock.move", "write", picking["move_ids"], {"date": when})
    return [picking["name"]]


# --- the OpsMesh Agent user ------------------------------------------------------------------------

AGENT_NAME = "OpsMesh Agent"
AGENT_EMAIL = "opsmesh-agent@coriopackaging.example"
# Least privilege for the MCP server: read purchasing, create vendor bills. Odoo's billing group can
# also post bills, so the MCP server's call policy is what keeps the agent to drafts. The separate
# login means every bill it creates is stamped "Created by OpsMesh Agent" in Odoo.
AGENT_GROUPS = ("base.group_user", "purchase.group_purchase_user", "account.group_account_invoice")

# Deleting is taken away in Odoo itself, not just by the call policy. In Odoo 20, group permissions
# (ir.access records with a group) add up, and both Purchase / User and Billing allow deleting vendor
# bills, so dropping a group wouldn't help. A restriction (an ir.access record with no group) applies
# to every user; its domain scopes this one to members of AGENT_NO_DELETE_GROUP, who match no records.
AGENT_NO_DELETE_GROUP = "OpsMesh Agent: no deleting"
AGENT_NO_DELETE_ACCESS = "OpsMesh Agent can't delete journal entries"
AGENT_NO_DELETE_MODEL = "account.move"


def agent_no_delete_domain(group_id: int) -> str:
    """Restriction domain, evaluated by Odoo per user: no records for the agent group, all for everyone else."""
    return f"[(0, '=', 1)] if {int(group_id)} in user.all_group_ids.ids else []"


def _ensure_no_delete(odoo: OdooClient) -> int:
    """Create or refresh the agent's no-delete group and the restriction on account.move. Returns the group id."""
    found = odoo.call("res.groups", "search", [("name", "=", AGENT_NO_DELETE_GROUP)], limit=1)
    group_id = found[0] if found else odoo.call("res.groups", "create", {
        "name": AGENT_NO_DELETE_GROUP,
        "comment": "Members can't delete journal entries (bills, invoices, entries), draft or posted. "
                   "Created by scripts/seed_odoo.py for the OpsMesh Agent login."})
    model_id = odoo.one_id("ir.model", [("model", "=", AGENT_NO_DELETE_MODEL)])
    vals = {"name": AGENT_NO_DELETE_ACCESS, "model_id": model_id, "group_id": False, "operation": "d",
            "domain": agent_no_delete_domain(group_id), "active": True}
    existing = odoo.call("ir.access", "search", [("name", "=", AGENT_NO_DELETE_ACCESS)],
                         context={"active_test": False})
    if existing:
        odoo.call("ir.access", "write", existing, vals)
    else:
        odoo.call("ir.access", "create", vals)
    return group_id


def ensure_agent_user(odoo: OdooClient) -> int:
    """Create or update the OpsMesh Agent login from ODOO_AGENT_USER / ODOO_AGENT_PASSWORD, then test it."""
    agent = OdooSettings.from_env(agent=True)
    if agent.user == odoo.settings.user:
        raise OdooError("ODOO_AGENT_USER must be a separate login from ODOO_USER (the admin).")
    group_ids = []
    for xmlid in AGENT_GROUPS:
        module, name = xmlid.split(".")
        rows = odoo.search_read("ir.model.data", [("module", "=", module), ("name", "=", name),
                                                  ("model", "=", "res.groups")], ["res_id"])
        if not rows:
            raise OdooError(f"Odoo has no group {xmlid}. Are Purchase and Invoicing installed?")
        group_ids.append(rows[0]["res_id"])
    group_ids.append(_ensure_no_delete(odoo))
    vals = {"name": AGENT_NAME, "login": agent.user, "email": AGENT_EMAIL, "password": agent.password,
            "active": True, "group_ids": [(6, 0, group_ids)]}
    existing = odoo.call("res.users", "search", [("login", "=", agent.user)], context={"active_test": False})
    if existing:
        odoo.call("res.users", "write", existing, vals)
        user_id, verb = existing[0], "Updated"
    else:
        user_id, verb = odoo.call("res.users", "create", vals), "Created"
    OdooClient(agent).connect()  # proves the new login works
    print(f"{verb} Odoo user {AGENT_NAME!r} (login {agent.user!r}) with {', '.join(AGENT_GROUPS)}; "
          f"group {AGENT_NO_DELETE_GROUP!r} blocks it from deleting {AGENT_NO_DELETE_MODEL} records")
    return user_id


# --- manifest and verification -----------------------------------------------------------------

def _num(value) -> str:
    """Odoo floats as plain decimals: 9.0 -> "9", 1807.75 -> "1807.75"."""
    return f"{D(str(value)).normalize():f}"


def _money(value) -> str:
    q = D(str(value))
    return f"{q:.2f}" if q == q.quantize(D("0.01")) else _num(q)


def build_manifest(plan: Plan, created: dict, odoo: OdooClient) -> dict:
    tol = load_tolerances()
    po_name = {k: v["name"] for k, v in created["purchase_orders"].items()}
    # Receipt and billing status as Odoo now reports it, per PO line.
    pol_ids = [lid for v in created["purchase_orders"].values() for lid in v["line_ids"]]
    pol = {r["id"]: r for r in odoo.search_read(
        "purchase.order.line", [("id", "in", pol_ids)], ["product_qty", "qty_received", "qty_invoiced"])}

    def bill_info(bill: Bill) -> dict:
        b = created["bills"][bill.key]
        return {"ref": bill.ref, "odoo_id": b["id"], "odoo_name": b["name"], "invoice_date": bill.invoice_date.isoformat(),
                "state": b["state"], "amount_total": f"{D(str(b['amount_total'])):.2f}"}

    def supplier_info(vid: str) -> dict:
        s = plan.supplier(vid)
        return {"vendor_id": vid, "name": s.name, "abn": format_abn(s.abn)}

    cases = []
    for c in sorted(plan.cases, key=lambda c: (c.category != "mismatch", c.id)):
        bill = plan.bill(c.bill_key)
        entry = {
            "id": c.id, "category": c.category, "type": c.type, "should_flag": c.should_flag,
            "expected_exception": c.expected_exception, "summary": c.summary,
            "odoo_warns_natively": c.odoo_warns_natively,
            "supplier": supplier_info(bill.vendor_id),
            "purchase_order": po_name[bill.po_key] if bill.po_key else None,
            "bill": bill_info(bill),
        }
        if c.id == "M6":
            first = next(b for b in plan.bills if b.ref == bill.ref and b.key != bill.key)
            entry["duplicate_of"] = bill_info(first)
        if c.line:
            bl = bill.lines[c.line - 1]
            po = plan.po(bill.po_key)
            pl = po.lines[bl.po_line - 1]
            odoo_line = pol[created["purchase_orders"][po.key]["line_ids"][bl.po_line - 1]]
            variance = bl.price - pl.price
            entry["line"] = {
                "product_code": bl.code, "product": plan.product(bl.code).name, "uom": plan.product(bl.code).uom,
                "ordered_qty": str(pl.qty), "received_qty": _num(odoo_line["qty_received"]),
                "billed_qty": str(bl.qty), "po_price": str(pl.price), "billed_price": str(bl.price),
                "variance_pct": f"{(variance / pl.price * 100):.2f}", "over_value": f"{cents(variance * bl.qty):.2f}",
            }
        cases.append(entry)

    clean = [{"bill": bill_info(b), "supplier": supplier_info(b.vendor_id),
              "purchase_order": po_name[b.po_key] if b.po_key else None,
              "match": "two-way (services)" if plan.po(b.po_key).is_service else "three-way"}
             for b in plan.bills_in_posting_order() if not b.case_id]
    new_invoices = manifest_entries({s.vendor_id: s.abn for s in plan.suppliers})
    billed_pos = {b.po_key for b in plan.bills}
    unbilled = [{"purchase_order": po_name[po.key], "supplier": supplier_info(po.vendor_id),
                 "receipt_status": po.receipt_status}
                for po in plan.purchase_orders if po.key not in billed_pos]

    return {
        "about": "Planted AP cases in the local Odoo, written by scripts/seed_odoo.py. Mismatches should be "
                 "flagged; near_miss_clean cases sit just inside tolerance and should not be. Synthetic data.",
        "odoo": {"version": odoo.version.get("server_version"), "database": odoo.db},
        "seed": SEED,
        "tolerances": {"price_pct": f"{tol.price.pct * 100:.0f}%", "price_abs_per_line": f"{tol.price.abs_per_line:.2f}",
                       "over_receipt_pct": f"{tol.quantity.over_receipt_pct * 100:.0f}%"},
        "counts": {
            "suppliers": len(plan.suppliers), "products": len(plan.products),
            "purchase_orders": len(plan.purchase_orders),
            "receipts_validated": sum(1 for po in plan.purchase_orders if po.receipt_date),
            "bills": len(plan.bills), "mismatches": sum(c.should_flag for c in plan.cases),
            "near_miss_clean": sum(not c.should_flag for c in plan.cases), "clean_bills": len(clean),
            "new_invoices": len(new_invoices),
        },
        "cases": cases,
        "clean_bills": clean,
        "unbilled_purchase_orders": unbilled,
        "new_invoices": new_invoices,  # invoices that aren't in Odoo at all (scripts/hard_invoices.py)
    }


def verify(odoo: OdooClient, manifest: dict) -> bool:
    """Read Odoo back and confirm every planted case is really there."""
    ok = True

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"  {'ok ' if passed else 'FAIL'}  {label}{'  ' + detail if detail else ''}")

    print("Counts")
    supplier_ids = odoo.call("res.partner", "search", [("ref", "in", list(PRODUCTS_BY_SUPPLIER))])
    want = manifest["counts"]
    check("suppliers", len(supplier_ids) == want["suppliers"], f"{len(supplier_ids)}")
    n = odoo.call("product.product", "search_count", [("seller_ids.partner_id", "in", supplier_ids)])
    check("products", n == want["products"], f"{n}")
    n = odoo.call("purchase.order", "search_count", [("partner_id", "in", supplier_ids), ("state", "=", "purchase")])
    check("confirmed purchase orders", n == want["purchase_orders"], f"{n}")
    n = odoo.call("stock.picking", "search_count", [("partner_id", "in", supplier_ids), ("state", "=", "done")])
    check("validated goods receipts", n == want["receipts_validated"], f"{n}")
    n = odoo.call("account.move", "search_count", [("partner_id", "in", supplier_ids), ("move_type", "=", "in_invoice"),
                                                   ("state", "=", "posted")])
    check("posted vendor bills", n == want["bills"], f"{n}")

    print("Planted cases")
    for c in manifest["cases"]:
        move = odoo.call("account.move", "read", [c["bill"]["odoo_id"]],
                         ["ref", "state", "invoice_origin", "invoice_line_ids", "partner_id", "duplicated_ref_ids"])[0]
        lines = odoo.call("account.move.line", "read", move["invoice_line_ids"],
                          ["quantity", "price_unit", "purchase_line_id"])
        label = f"{c['id']:<4} {c['type']}"
        if move["state"] != "posted" or move["ref"] != c["bill"]["ref"]:
            check(label, False, "bill missing or not posted")
            continue
        if c["id"] == "M5":
            check(label, not move["invoice_origin"] and not any(ln["purchase_line_id"] for ln in lines),
                  "no PO on the bill or its lines")
            continue
        if c["id"] == "M6":
            same = odoo.call("account.move", "search_count", [("partner_id", "=", move["partner_id"][0]),
                                                             ("ref", "=", move["ref"]), ("state", "=", "posted")])
            check(label, same == 2, f"{same} posted bills with ref {move['ref']}; Odoo duplicate warning: "
                                    f"{'yes' if move['duplicated_ref_ids'] else 'no'}")
            continue
        line = c["line"]
        bl = next(ln for ln in lines if ln["purchase_line_id"] and
                  abs(D(str(ln["quantity"])) - D(line["billed_qty"])) < D("0.001"))
        pl = odoo.call("purchase.order.line", "read", [bl["purchase_line_id"][0]],
                       ["price_unit", "product_qty", "qty_received"])[0]
        po_price, bill_price = D(str(pl["price_unit"])), D(str(bl["price_unit"])).quantize(D("0.0001"))
        received, billed = D(str(pl["qty_received"])), D(str(bl["quantity"]))
        pct_over = (bill_price - po_price) / po_price * 100
        over = cents((bill_price - po_price) * billed)
        tol_pct = D(manifest["tolerances"]["price_pct"].rstrip("%"))
        tol_abs = D(manifest["tolerances"]["price_abs_per_line"])
        price_detail = f"PO ${_money(po_price)} vs bill ${_money(bill_price)} ({pct_over:+.2f}%, ${over} on the line)"
        qty_detail = f"ordered {_num(pl['product_qty'])}, received {_num(received)}, billed {_num(billed)}"
        if c["type"] == "price_over_po_pct":
            check(label, pct_over > tol_pct and over <= tol_abs, price_detail)
        elif c["type"] == "price_over_po_dollar_cap":
            check(label, pct_over <= tol_pct and over > tol_abs, price_detail)
        elif c["type"] in ("price_just_under_pct_limit", "price_just_under_dollar_cap"):
            check(label, 0 < pct_over <= tol_pct and over <= tol_abs, price_detail)
        elif c["type"] == "qty_billed_over_received":
            check(label, 0 < received < billed, qty_detail)
        elif c["type"] == "billed_with_no_receipt":
            check(label, received == 0 and billed > 0, qty_detail)
        elif c["type"] == "partial_receipt_billed_exactly":
            check(label, billed == received < D(str(pl["product_qty"])), qty_detail)
        else:
            check(label, False, "unknown case type")
    return ok


# --- entry point ----------------------------------------------------------------------------------

def print_plan(plan: Plan) -> None:
    for po in plan.purchase_orders:
        lines = ", ".join(f"{ln.code} {ln.qty:f}@{ln.price}" for ln in po.lines)
        print(f"{po.key} {po.order_date} {po.vendor_id} {po.receipt_status:<20} {lines}")
    for b in plan.bills_in_posting_order():
        print(f"{b.key} {b.invoice_date} {b.vendor_id} {b.ref:<14} {b.po_key or '-':<5} ${b.total:>11,.2f} "
              f"{b.case_id or ''}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="check a seeded database against the manifest")
    mode.add_argument("--plan", action="store_true", help="print the plan without touching Odoo")
    mode.add_argument("--agent-user", action="store_true",
                      help="only create or update the OpsMesh Agent login (for a database seeded earlier)")
    args = ap.parse_args(argv)

    plan = build_plan()
    if args.plan:
        print_plan(plan)
        return 0
    try:
        return _run(args, plan)
    except OdooError as e:
        sys.exit(str(e))


def _run(args: argparse.Namespace, plan: Plan) -> int:
    if not (args.verify or args.agent_user):
        OdooSettings.from_env(agent=True)  # fail before seeding, not halfway through
    odoo = connect()
    if args.agent_user:
        ensure_agent_user(odoo)
        return 0
    if args.verify:
        if not MANIFEST_PATH.exists():
            sys.exit(f"No manifest at {MANIFEST_PATH.relative_to(ROOT)}. Run the seed first.")
        manifest = json.loads(MANIFEST_PATH.read_text())
    else:
        print(f"Seeding Odoo {odoo.version.get('server_version')} at {odoo.url} (database {odoo.db})", flush=True)
        created = apply_plan(odoo, plan)
        manifest = build_manifest(plan, created, odoo)
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"Wrote {MANIFEST_PATH.relative_to(ROOT)}")
        ensure_agent_user(odoo)

    print("Verifying against Odoo")
    if not verify(odoo, manifest):
        print("Verification FAILED")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
