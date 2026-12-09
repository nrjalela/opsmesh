"""MCP server that gives agents guarded access to the local Odoo (purchasing, receipts, vendor bills).

Run it the way Claude Code does (see .mcp.json at the repo root):

    .venv/bin/python -m opsmesh.mcp.odoo_server

It speaks MCP over stdio and logs to stderr. It logs in to Odoo as the "OpsMesh Agent"
user (ODOO_AGENT_USER / ODOO_AGENT_PASSWORD in .env, created by scripts/seed_odoo.py),
so every bill it creates shows "Created by OpsMesh Agent" in Odoo.

Tools: get_purchase_order, get_receipts, get_vendor_bill, get_bills_for_po, list_open_bills,
get_supplier (read-only), and create_draft_bill, the only tool that writes. Every Odoo call goes through
AGENT_POLICY (opsmesh/erp/odoo_client.py), which refuses anything that could post,
confirm, pay or delete, before the request leaves this process.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from datetime import date
from typing import Annotated, TypeVar

from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from opsmesh.erp.odoo_client import OdooClient, OdooError, OdooSettings, agent_policy
from opsmesh.mcp.odoo_tools import (
    MAX_DRAFT_LINES, MAX_OPEN_BILLS, BillLookup, BillsForPO, DraftBillResult, DraftLine, OdooTools, OpenBills,
    PurchaseOrder, Receipts, SupplierLookup,
)

log = logging.getLogger("opsmesh.mcp.odoo")

INSTRUCTIONS = """\
Read access to Corio Packaging's Odoo (synthetic data): purchase orders, goods receipts and vendor bills,
for checking supplier invoices against the PO and what was received (a three-way match).
Amounts are AUD and ex GST unless a field says otherwise; GST is 10%.
The only change you can make is create_draft_bill, which creates a DRAFT vendor bill. You cannot post,
confirm, pay, edit or delete anything: a person reviews and posts drafts in Odoo.
"""

READ_ONLY = types.ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                                  open_world_hint=False)
DRAFT_ONLY = types.ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                   open_world_hint=False)

T = TypeVar("T")

PoRef = Annotated[str, Field(description="Odoo purchase order number, e.g. P00020")]


def agent_client() -> OdooClient:
    """The OpsMesh Agent login from .env, under the agent call policy."""
    return OdooClient(OdooSettings.from_env(agent=True), policy=agent_policy)


def _run(fn: Callable[..., T], *args, **kwargs) -> T:
    """Turn every failure into a short message for the agent; never a traceback."""
    try:
        return fn(*args, **kwargs)
    except OdooError as e:
        log.info("%s refused: %s", fn.__name__, e)
        raise ToolError(str(e)) from None
    except Exception:
        log.exception("Unexpected error in %s", fn.__name__)
        raise ToolError("Something went wrong inside the Odoo MCP server. Details are in its log.") from None


def build_server(client_factory: Callable[[], OdooClient] = agent_client) -> MCPServer:
    """The server with its seven tools. Tests pass a factory that returns a client on a fake Odoo."""
    tools = OdooTools(client_factory)
    mcp = MCPServer("opsmesh-odoo", title="OpsMesh Odoo", instructions=INSTRUCTIONS)

    @mcp.tool(name="get_purchase_order", title="Get purchase order", annotations=READ_ONLY)
    def get_purchase_order(po_ref: PoRef) -> PurchaseOrder:
        """A purchase order with its supplier, buyer, status, totals and lines (quantity, unit price, received, billed)."""
        return _run(tools.get_purchase_order, po_ref)

    @mcp.tool(name="get_receipts", title="Get goods receipts", annotations=READ_ONLY)
    def get_receipts(po_ref: PoRef) -> Receipts:
        """What has been received against a PO: quantity per PO line, plus each goods receipt (number, date, note).

        quantity_received is what the warehouse validated; quantity_still_expected is on open receipts.
        """
        return _run(tools.get_receipts, po_ref)

    @mcp.tool(name="get_vendor_bill", title="Get vendor bill", annotations=READ_ONLY)
    def get_vendor_bill(
        bill_ref: Annotated[str, Field(description="Odoo bill number (e.g. BILL/26-27/10/0012) or the supplier's "
                                                   "invoice number (e.g. INV-003789)")],
    ) -> BillLookup:
        """Vendor bills matching a reference: lines, amounts, status, and the linked PO if any.

        Returns every match. More than one match on a supplier invoice number usually means a duplicate bill.
        """
        return _run(tools.get_vendor_bill, bill_ref)

    @mcp.tool(name="get_bills_for_po", title="Get every bill for a PO", annotations=READ_ONLY)
    def get_bills_for_po(po_ref: PoRef) -> BillsForPO:
        """Every vendor bill and credit note linked to a PO, in any state: draft, posted, paid or cancelled.

        Each has the supplier's reference, status, payment status, amounts, due date and lines (PO line,
        quantity, unit price). Totals count posted documents only. Warnings flag a supplier invoice number
        used twice, or posted bills above the PO total.
        """
        return _run(tools.get_bills_for_po, po_ref)

    @mcp.tool(name="list_open_bills", title="List open vendor bills", annotations=READ_ONLY)
    def list_open_bills(
        supplier: Annotated[str | None, Field(description="Supplier name, ABN or code (e.g. V1001). Leave out "
                                                          "for all suppliers.")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_OPEN_BILLS, description="Most bills to return")] = 50,
    ) -> OpenBills:
        """Vendor bills not yet paid: drafts, and posted bills that are unpaid, partly paid or blocked.

        Sorted by due date. total_open counts every match, even past the limit.
        """
        return _run(tools.list_open_bills, supplier, limit)

    @mcp.tool(name="get_supplier", title="Get supplier record", annotations=READ_ONLY)
    def get_supplier(
        abn: Annotated[str | None, Field(description="The supplier's ABN, 11 digits, spaces allowed")] = None,
        name: Annotated[str | None, Field(description="Part of the supplier's name, used only if no ABN is given")] = None,
    ) -> SupplierLookup:
        """The supplier's record in Odoo: name, ABN, supplier code, email, payment terms, address, active or archived.

        Look up by ABN first. An empty result means no supplier in Odoo has that ABN; then a name search shows
        whether a supplier with a similar name exists (a possible impersonation or a new supplier).
        """
        return _run(tools.get_supplier, abn, name)

    @mcp.tool(name="create_draft_bill", title="Create draft vendor bill", annotations=DRAFT_ONLY)
    def create_draft_bill(
        po_ref: PoRef,
        lines: Annotated[list[DraftLine], Field(min_length=1, max_length=MAX_DRAFT_LINES,
                                                description="What the supplier billed, one entry per PO line")],
        bill_ref: Annotated[str | None, Field(description="The supplier's invoice number, e.g. INV-004512")] = None,
        invoice_date: Annotated[date | None, Field(description="Date on the supplier's invoice, YYYY-MM-DD")] = None,
    ) -> DraftBillResult:
        """Create a DRAFT vendor bill against a confirmed PO. It is never posted or paid; a person reviews it in Odoo.

        Lines refer to PO line numbers from get_purchase_order. Leave out unit_price to bill at the PO price.
        The result lists warnings (price above the PO, more than received, a reused invoice number);
        the bill is still created as a draft so a person can see what the supplier sent.
        """
        return _run(tools.create_draft_bill, po_ref, lines, bill_ref, invoice_date)

    return mcp


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    build_server().run()  # stdio


if __name__ == "__main__":
    main()
