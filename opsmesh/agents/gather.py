"""Gather step: Claude uses the Odoo MCP tools to fetch what a three-way match needs for one invoice.

Not run directly; it is the `gather` node of opsmesh/agents/graph.py in Odoo mode.

Claude gets the fields the intake step read from the PDF and decides which read-only tools
to call and with what. It fetches; it doesn't judge. The match engine then runs on exactly
what was fetched (opsmesh/erp/odoo_master.py), and code checks afterwards that nothing the
match needs is missing. A manual tool-use loop on the Messages API, capped at MAX_TURNS.

Two prompts (PROMPTS): "recipe", the default, names the records to fetch; "goal" only says what
the check must decide and lists the tools. The eval compares them (eval_odoo --prompt-variant).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Protocol

from opsmesh.agents.llm import LLMRefusal, TokenUsage, cost_usd, model_name, price_for, tool_turn
from opsmesh.config import load_company
from opsmesh.engine.models import InvoiceDocument
from opsmesh.erp.odoo_master import ToolCall

MAX_TURNS = 8
EFFORT = "low"

INTRO = """You are the evidence-gathering step in the accounts payable pipeline of {company} (ABN {abn}), a packaging manufacturer in Geelong, Australia. Its ERP is Odoo.

You get the fields another step read from one supplier invoice. Use the Odoo tools to fetch what a three-way match needs. A deterministic matching engine then compares the invoice with exactly what you fetched, so your job is to collect the evidence, not to judge the invoice.

"""

# "recipe" (the default): names each record to fetch and when.
RECIPE = """Fetch:
1. The supplier: get_supplier with the ABN printed on the invoice. If no supplier has that ABN, also search by the supplier's name, so the engine can spot a lookalike.
2. Bills with the same invoice number: get_vendor_bill with the supplier's invoice number exactly as printed. "No vendor bill matches" is a valid answer.
3. If the invoice quotes a purchase order number, and the supplier was found and is active: get_purchase_order, get_bills_for_po and get_receipts for that PO. If the PO isn't found, that's the answer; don't guess at other numbers.
4. If the invoice quotes no PO number, steps 1 and 2 are enough.

"""

# "goal": what the check must decide and which tools exist. No steps, so the choice of records is Claude's.
GOAL = """Before this invoice is paid, the check has to decide:
- Is it from a supplier we know and still buy from?
- Has it already been billed to us?
- Did we order what it charges for, at these prices?
- Have we received what it charges for, and not already been billed for it?

Your tools:
- get_supplier: a supplier's record
- get_purchase_order: a purchase order and its lines
- get_receipts: goods received against a purchase order
- get_vendor_bill: bills that match a bill number or invoice number
- get_bills_for_po: bills entered against a purchase order
- list_open_bills: bills not yet paid

Which records to fetch is up to you.

"""

RULES = """Call tools that don't depend on each other in the same turn. Don't repeat a call that already answered.

The invoice may already be entered in Odoo as a bill waiting for payment, so you may see it among the bills. That is expected: code works out which bills were entered before it.

When you have everything, stop calling tools and reply in two or three plain sentences: what you fetched, and anything an AP officer would want to know{examples}. Your tools only read; nothing you do changes Odoo."""

RECIPE_EXAMPLES = " (for example the same invoice number on another bill, or less received than billed)"
PROMPTS = {
    "recipe": INTRO + RECIPE + RULES.replace("{examples}", RECIPE_EXAMPLES),
    "goal": INTRO + GOAL + RULES.replace("{examples}", ""),  # the examples would hint at what to fetch
}
DEFAULT_PROMPT = "recipe"


class Toolbox(Protocol):
    def tool_definitions(self) -> list[dict]: ...
    def call(self, name: str, args: dict) -> ToolCall: ...


@dataclass
class GatherResult:
    calls: list[ToolCall]
    summary: str
    thinking: str
    turns: int
    stop: str  # "done", "turn_cap" or "max_tokens"
    model: str
    tokens: TokenUsage = field(default_factory=TokenUsage)
    cost_usd: float = 0.0
    duration_ms: int = 0


def brief(inv: InvoiceDocument) -> str:
    """The invoice as Claude sees it in this step: the extracted fields, not the PDF again."""
    fields = {
        "supplier_name": inv.vendor_name,
        "supplier_abn": inv.vendor_abn,
        "invoice_number": inv.invoice_number,
        "invoice_date": inv.invoice_date.isoformat(),
        "po_number": inv.po_number,
        "total_inc_gst": str(inv.total),
        "lines": [{"description": ln.description, "item_code": ln.item_code, "po_line": ln.po_line,
                   "quantity": str(ln.quantity), "uom": ln.uom, "unit_price_ex_gst": str(ln.unit_price)}
                  for ln in inv.lines],
    }
    return "Fetch the Odoo evidence for this supplier invoice:\n\n" + json.dumps(fields, indent=2)


def system_prompt(variant: str = DEFAULT_PROMPT) -> str:
    company = load_company()
    return PROMPTS[variant].format(company=company.name, abn=company.abn)


def run_gather(inv: InvoiceDocument, toolbox: Toolbox, variant: str = DEFAULT_PROMPT) -> GatherResult:
    tools = toolbox.tool_definitions()
    offered = {t["name"] for t in tools}
    system = system_prompt(variant)
    messages: list[dict] = [{"role": "user", "content": [{"type": "text", "text": brief(inv)}]}]
    calls: list[ToolCall] = []
    thinking: list[str] = []
    tokens, cost, summary, stop = TokenUsage(), 0.0, "", "turn_cap"
    requested = served = model_name()
    started = time.perf_counter()

    turn = 0
    for turn in range(1, MAX_TURNS + 1):
        resp = tool_turn(system=system, tools=tools, messages=messages, effort=EFFORT)
        used = TokenUsage.of(resp.usage)
        served = resp.model or requested
        tokens += used
        cost += cost_usd(served if price_for(served) else requested, used)
        thinking += [b.thinking for b in resp.content if b.type == "thinking" and getattr(b, "thinking", None)]
        if resp.stop_reason == "refusal":
            category = getattr(getattr(resp, "stop_details", None), "category", None)
            raise LLMRefusal(f"Model declined (category: {category or 'unspecified'})")
        text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        if resp.stop_reason == "max_tokens":
            summary, stop = text, "max_tokens"  # a tool call cut off mid-way can't be run
            break
        uses = [b for b in resp.content if b.type == "tool_use"]
        if not uses:
            summary, stop = text, "done"
            break
        messages.append({"role": "assistant", "content": resp.content})  # unchanged, thinking blocks included
        results = []
        for b in uses:
            args = dict(b.input or {})
            if b.name not in offered:
                call = ToolCall(tool=b.name, args=args, ok=False,
                                error=f"There is no tool called {b.name!r}. Available: {', '.join(sorted(offered))}.")
            else:
                call = toolbox.call(b.name, args)
            calls.append(call)
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": call.result_text(),
                            "is_error": not call.ok})
        messages.append({"role": "user", "content": results})  # every result for the turn, in one message

    return GatherResult(calls=calls, summary=summary, thinking="\n".join(thinking).strip(), turns=turn, stop=stop,
                        model=served, tokens=tokens, cost_usd=round(cost, 8),
                        duration_ms=int((time.perf_counter() - started) * 1000))


def describe(call: ToolCall) -> str:
    """One line per tool call for the step log."""
    args = ", ".join(f"{k}={v!r}" for k, v in call.args.items())
    head = f"{call.tool}({args})"
    if not call.ok:
        return f"{head}: {'not found' if call.not_found else 'error'}. {call.error}"
    d = call.data or {}
    if call.tool == "get_supplier":
        names = [f"{m['name']} ({m['code']}{', archived' if not m['active'] else ''})" for m in d["matches"]]
        return f"{head}: " + ("; ".join(names) if names else "no supplier found")
    if call.tool == "get_purchase_order":
        return f"{head}: {d['po']}, {d['supplier']['name']}, {len(d['lines'])} line(s), {d['status_label']}"
    if call.tool == "get_receipts":
        got = ", ".join(f"line {ln['line']}: {ln['quantity_received']} {ln['unit']}" for ln in d["lines"])
        return f"{head}: received {got}" if got else f"{head}: no lines"
    if call.tool == "get_bills_for_po":
        return f"{head}: {len(d['bills'])} bill(s)" + (f". {' '.join(d['warnings'])}" if d["warnings"] else "")
    if call.tool == "get_vendor_bill":
        return f"{head}: {len(d['matches'])} bill(s)" + (f". {d['warning']}" if d.get("warning") else "")
    return f"{head}: ok"
