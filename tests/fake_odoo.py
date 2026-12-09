"""An in-memory stand-in for Odoo's XML-RPC API, so the MCP server's tests run offline.

FakeOdoo().common and .models behave like xmlrpc.client.ServerProxy objects for
/xmlrpc/2/common and /xmlrpc/2/object. It understands the domains and methods the
MCP tools use (search, search_read, search_count, read, create) over a tiny dataset
shaped like the seeded Corio Packaging Odoo, and logs every execute_kw call so tests
can check exactly what was sent.
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import Any

AGENT_UID = 5


def _m2o(value: Any) -> Any:
    return value[0] if isinstance(value, list) and len(value) == 2 and isinstance(value[1], str) else value


def _like(pattern: str, value: Any, exact: bool) -> bool:
    if not isinstance(value, str):
        return False
    return value.lower() == pattern.lower() if exact else pattern.lower() in value.lower()


def _leaf(record: dict, leaf: tuple) -> bool:
    name, op, want = leaf
    have = _m2o(record.get(name, False))
    if op == "=":
        return have == want
    if op == "!=":
        return have != want
    if op == "in":
        return have in want
    if op == "not in":
        return have not in want
    if op == ">":
        return have > want
    if op == "=ilike":
        return _like(want, have, exact=True)
    if op == "ilike":
        return _like(want, have, exact=False)
    raise NotImplementedError(f"operator {op!r}")


def matches(record: dict, domain: list) -> bool:
    """Odoo's prefix-notation domains: leaves are ANDed unless '|', '&' or '!' say otherwise."""
    def parse(i: int) -> tuple[bool, int]:
        tok = domain[i]
        if tok == "|":
            a, i = parse(i + 1)
            b, i = parse(i)
            return a or b, i
        if tok == "&":
            a, i = parse(i + 1)
            b, i = parse(i)
            return a and b, i
        if tok == "!":
            a, i = parse(i + 1)
            return not a, i
        return _leaf(record, tuple(tok)), i + 1

    i, result = 0, True
    while i < len(domain):
        ok, i = parse(i)
        result = result and ok
    return result


def _seed() -> dict[str, dict[int, dict]]:
    gst = [1]
    return {
        "res.partner": {
            1: {"name": "Moorabool Pallets Pty Ltd", "vat": "76367121947", "ref": "V1007", "supplier_rank": 1,
                "active": True, "email": "accounts@mooraboolpallets.example", "street": "14 Mill Rd",
                "city": "Batesford", "state_id": [7, "Victoria (AU)"], "zip": "3213",
                "property_supplier_payment_term_id": [3, "Net 30 days"]},
            2: {"name": "Surf Coast Corrugated Pty Ltd", "vat": "27591768909", "ref": "V1002", "supplier_rank": 1,
                "active": True},
            3: {"name": "Corio Bay Freight Pty Ltd", "vat": "88165912623", "ref": "V1004", "supplier_rank": 1,
                "active": True},
            4: {"name": "Barwon Fasteners Pty Ltd", "vat": "51824753556", "ref": "V1099", "supplier_rank": 1,
                "active": False},  # archived
        },
        "product.product": {
            14: {"name": "Timber pallet 1165x1165 standard", "default_code": "PAL-AUS-STD", "type": "consu",
                 "purchase_method": "receive"},
            21: {"name": "B/C double-wall sheet 1200x1000", "default_code": "SHT-BC-1200", "type": "consu",
                 "purchase_method": "receive"},
            30: {"name": "Freight Geelong metro", "default_code": "FRT-GEE", "type": "service",
                 "purchase_method": "purchase"},
        },
        "account.tax": {1: {"name": "10% GST"}},
        "purchase.order": {
            20: {"name": "P00020", "partner_id": [1, "Moorabool Pallets Pty Ltd"], "partner_ref": False,
                 "date_order": "2026-11-01 09:00:00", "state": "purchase", "receipt_status": "partial",
                 "invoice_status": "to invoice", "currency_id": [1, "AUD"], "amount_untaxed": 7200.0,
                 "amount_tax": 720.0, "amount_total": 7920.0},
            11: {"name": "P00011", "partner_id": [2, "Surf Coast Corrugated Pty Ltd"], "partner_ref": "SC-PO-11",
                 "date_order": "2026-10-20 09:00:00", "state": "purchase", "receipt_status": "full",
                 "invoice_status": "invoiced", "currency_id": [1, "AUD"], "amount_untaxed": 7375.0,
                 "amount_tax": 737.5, "amount_total": 8112.5},
            18: {"name": "P00018", "partner_id": [3, "Corio Bay Freight Pty Ltd"], "partner_ref": False,
                 "date_order": "2026-11-03 09:00:00", "state": "purchase", "receipt_status": False,
                 "invoice_status": "to invoice", "currency_id": [1, "AUD"], "amount_untaxed": 1840.0,
                 "amount_tax": 184.0, "amount_total": 2024.0},
            31: {"name": "P00031", "partner_id": [1, "Moorabool Pallets Pty Ltd"], "partner_ref": False,
                 "date_order": "2026-12-01 09:00:00", "state": "draft", "receipt_status": False,
                 "invoice_status": "no", "currency_id": [1, "AUD"], "amount_untaxed": 240.0,
                 "amount_tax": 24.0, "amount_total": 264.0},
        },
        "purchase.order.line": {
            # A section heading first: tools must skip it when numbering lines.
            33: {"order_id": [20, "P00020"], "display_type": "line_section", "sequence": 1, "name": "Pallets",
                 "product_id": False, "product_qty": 0.0, "uom_id": False, "price_unit": 0.0, "tax_ids": [],
                 "qty_received": 0.0, "qty_invoiced": 0.0, "price_subtotal": 0.0},
            34: {"order_id": [20, "P00020"], "display_type": False, "sequence": 10, "name": "",
                 "product_id": [14, "[PAL-AUS-STD] Timber pallet 1165x1165 standard"], "product_qty": 300.0,
                 "uom_id": [1, "Units"], "price_unit": 24.0, "tax_ids": gst, "qty_received": 280.0,
                 "qty_invoiced": 0.0, "price_subtotal": 7200.0},
            20: {"order_id": [11, "P00011"], "display_type": False, "sequence": 10, "name": "",
                 "product_id": [21, "[SHT-BC-1200] B/C double-wall sheet 1200x1000"], "product_qty": 2500.0,
                 "uom_id": [1, "Units"], "price_unit": 2.95, "tax_ids": gst, "qty_received": 2500.0,
                 "qty_invoiced": 5000.0, "price_subtotal": 7375.0},
            40: {"order_id": [18, "P00018"], "display_type": False, "sequence": 10, "name": "Freight, Nov run",
                 "product_id": [30, "[FRT-GEE] Freight Geelong metro"], "product_qty": 8.0,
                 "uom_id": [1, "Units"], "price_unit": 230.0, "tax_ids": gst, "qty_received": 0.0,
                 "qty_invoiced": 0.0, "price_subtotal": 1840.0},
            50: {"order_id": [31, "P00031"], "display_type": False, "sequence": 10, "name": "",
                 "product_id": [14, "[PAL-AUS-STD] Timber pallet 1165x1165 standard"], "product_qty": 10.0,
                 "uom_id": [1, "Units"], "price_unit": 24.0, "tax_ids": gst, "qty_received": 0.0,
                 "qty_invoiced": 0.0, "price_subtotal": 240.0},
        },
        "stock.picking": {
            18: {"name": "WH/IN/00018", "state": "done", "date_done": "2026-11-09 14:00:00",
                 "scheduled_date": "2026-11-09 09:00:00",
                 "note": "<p>20 of 300 pallets rejected at the dock: <b>broken bearers</b>.</p>"},
            19: {"name": "WH/IN/00019", "state": "assigned", "date_done": False,
                 "scheduled_date": "2026-11-09 09:00:00", "note": False},
        },
        "stock.move": {
            101: {"purchase_line_id": [34, "P00020"], "picking_id": [18, "WH/IN/00018"],
                  "product_id": [14, "PAL-AUS-STD"], "quantity": 280.0, "product_uom_qty": 300.0, "state": "done"},
            102: {"purchase_line_id": [34, "P00020"], "picking_id": [19, "WH/IN/00019"],
                  "product_id": [14, "PAL-AUS-STD"], "quantity": 0.0, "product_uom_qty": 20.0, "state": "assigned"},
        },
        "account.move": {
            10: _bill("BILL/26-27/10/0010", "INV-003789", 2, "posted", "not_paid", 7375.0, [12]),
            12: _bill("BILL/26-27/10/0012", "INV-003789", 2, "posted", "not_paid", 7375.0, [10]),
            3: dict(_bill("BILL/26-27/10/0003", "INV-003779", 2, "posted", "paid", 1000.0, []),
                    invoice_origin="P00011", invoice_date="2026-10-12"),  # linked by source document only
            11: dict(_bill("BILL/26-27/10/0011", "INV-003788", 2, "cancel", "not_paid", 500.0, []),
                     invoice_origin="P00011"),
            7: _bill("/", "MPL-2211", 1, "draft", "not_paid", 2640.0, []),
            8: _bill("BILL/26-27/11/0008", "CBF-0412", 3, "posted", "partial", 2024.0, []),
            9: dict(_bill("RBILL/26-27/11/0001", "CN-77", 2, "posted", "not_paid", 100.0, []), move_type="in_refund",
                    invoice_date="2026-11-02"),
        },
        "account.move.line": {
            201: {"move_id": [10, "BILL/26-27/10/0010"], "display_type": "product", "sequence": 10,
                  "product_id": [21, "SHT-BC-1200"], "name": "B/C double-wall sheet 1200x1000", "quantity": 2500.0,
                  "product_uom_id": [1, "Units"], "price_unit": 2.95, "price_subtotal": 7375.0, "tax_ids": gst,
                  "purchase_line_id": [20, "P00011: sheet"]},
            203: {"move_id": [12, "BILL/26-27/10/0012"], "display_type": "product", "sequence": 10,
                  "product_id": [21, "SHT-BC-1200"], "name": "B/C double-wall sheet 1200x1000", "quantity": 2500.0,
                  "product_uom_id": [1, "Units"], "price_unit": 2.95, "price_subtotal": 7375.0, "tax_ids": gst,
                  "purchase_line_id": [20, "P00011: sheet"]},
            204: {"move_id": [9, "RBILL/26-27/11/0001"], "display_type": "product", "sequence": 10,
                  "product_id": [21, "SHT-BC-1200"], "name": "Damaged sheets", "quantity": 33.9,
                  "product_uom_id": [1, "Units"], "price_unit": 2.95, "price_subtotal": 100.0, "tax_ids": gst,
                  "purchase_line_id": [20, "P00011: sheet"]},
            202: {"move_id": [10, "BILL/26-27/10/0010"], "display_type": "tax", "sequence": 20,
                  "product_id": False, "name": "10% GST", "quantity": 0.0, "product_uom_id": False,
                  "price_unit": 0.0, "price_subtotal": 0.0, "tax_ids": [], "purchase_line_id": False},
        },
        "res.users": {AGENT_UID: {"name": "OpsMesh Agent", "login": "opsmesh-agent"}},
    }


def _bill(name: str, ref: str, partner: int, state: str, payment: str, untaxed: float, dups: list[int]) -> dict:
    partners = {1: "Moorabool Pallets Pty Ltd", 2: "Surf Coast Corrugated Pty Ltd", 3: "Corio Bay Freight Pty Ltd"}
    total = round(untaxed * 1.1, 2)
    return {"name": name, "ref": ref, "partner_id": [partner, partners[partner]], "commercial_partner_id": partner,
            "move_type": "in_invoice", "invoice_date": "2026-10-24", "invoice_date_due": "2026-11-30",
            "state": state, "payment_state": payment, "currency_id": [1, "AUD"], "amount_untaxed": untaxed,
            "amount_tax": round(total - untaxed, 2), "amount_total": total,
            "amount_residual": 0.0 if payment == "paid" else total, "invoice_origin": False,
            "create_uid": [2, "Administrator"], "duplicated_ref_ids": dups, "auto_post": "no"}


@dataclass
class FakeOdoo:
    """Holds the records and the call log. Set `down`, `uid` or `fault` to simulate failures."""

    records: dict[str, dict[int, dict]] = field(default_factory=lambda: copy.deepcopy(_seed()))
    calls: list[tuple[str, str, list, dict]] = field(default_factory=list)
    uid: int | bool = AGENT_UID
    down: bool = False
    fault: Exception | None = None
    created_state: str = "draft"  # what a created bill comes back as; tests set "posted" to prove the check
    _ids: Any = field(default_factory=lambda: itertools.count(1000))

    @property
    def common(self) -> "FakeOdoo._Common":
        return FakeOdoo._Common(self)

    @property
    def models(self) -> "FakeOdoo._Models":
        return FakeOdoo._Models(self)

    def writes(self) -> list[tuple[str, str, list, dict]]:
        read = {"search", "search_read", "search_count", "read", "fields_get"}
        return [c for c in self.calls if c[1] not in read]

    class _Common:
        def __init__(self, odoo: "FakeOdoo") -> None:
            self.odoo = odoo

        def version(self) -> dict:
            if self.odoo.down:
                raise ConnectionRefusedError(61, "Connection refused")
            return {"server_version": "20.0"}

        def authenticate(self, db: str, user: str, password: str, ctx: dict) -> int | bool:
            return self.odoo.uid

    class _Models:
        def __init__(self, odoo: "FakeOdoo") -> None:
            self.odoo = odoo

        def execute_kw(self, db: str, uid: int, password: str, model: str, method: str, args: list,
                       kwargs: dict) -> Any:
            odoo = self.odoo
            odoo.calls.append((model, method, copy.deepcopy(args), copy.deepcopy(kwargs)))
            if odoo.down:
                raise ConnectionResetError(54, "Connection reset by peer")
            if odoo.fault:
                raise odoo.fault
            table = odoo.records[model]
            if method in ("search", "search_read", "search_count"):
                rows = [dict(r, id=i) for i, r in sorted(table.items()) if matches(dict(r, id=i), args[0])]
                if not any(isinstance(t, (list, tuple)) and t[0] == "active" for t in args[0]):
                    rows = [r for r in rows if r.get("active", True) is not False]  # Odoo hides archived records
                for key in reversed([k.strip().split()[0] for k in kwargs.get("order", "").split(",") if k.strip()]):
                    rows.sort(key=lambda r: (r.get(key) is False, r.get(key) or 0))
                if method == "search_count":
                    return len(rows)
                rows = rows[: kwargs["limit"]] if kwargs.get("limit") else rows
                if method == "search":
                    return [r["id"] for r in rows]
                return [{k: r.get(k, False) for k in ["id", *kwargs["fields"]]} for r in rows]
            if method == "read":
                ids, fields = args[0], args[1]
                return [{"id": i, **{k: table[i].get(k, False) for k in fields}} for i in ids if i in table]
            if method == "create" and model == "account.move":
                return self._create_bill(args[0])
            raise NotImplementedError(f"{model}.{method}")

        def _create_bill(self, vals: dict) -> int:
            odoo = self.odoo
            move_id = next(odoo._ids)
            partner = odoo.records["res.partner"][vals["partner_id"]]
            untaxed = 0.0
            for seq, (_, _, line) in enumerate(vals.get("invoice_line_ids", []), start=1):
                subtotal = round(line["quantity"] * line["price_unit"], 2)
                untaxed += subtotal
                pol = odoo.records["purchase.order.line"][line["purchase_line_id"]]
                odoo.records["account.move.line"][next(odoo._ids)] = {
                    "move_id": [move_id, "/"], "display_type": "product", "sequence": seq * 10,
                    "product_id": [line["product_id"], "x"] if line["product_id"] else False, "name": line["name"],
                    "quantity": line["quantity"], "product_uom_id": pol["uom_id"], "price_unit": line["price_unit"],
                    "price_subtotal": subtotal, "tax_ids": line["tax_ids"][0][2],
                    "purchase_line_id": [line["purchase_line_id"], "x"]}
            total = round(untaxed * 1.1, 2)
            odoo.records["account.move"][move_id] = {
                "name": "/", "ref": vals.get("ref", False), "partner_id": [vals["partner_id"], partner["name"]],
                "commercial_partner_id": vals["partner_id"], "move_type": vals["move_type"],
                "invoice_date": vals.get("invoice_date", False), "invoice_date_due": False,
                "state": odoo.created_state, "payment_state": "not_paid", "currency_id": [1, "AUD"],
                "amount_untaxed": untaxed, "amount_tax": round(total - untaxed, 2), "amount_total": total,
                "amount_residual": total, "invoice_origin": vals.get("invoice_origin", False),
                "create_uid": [AGENT_UID, "OpsMesh Agent"], "duplicated_ref_ids": [], "auto_post": "no"}
            return move_id
