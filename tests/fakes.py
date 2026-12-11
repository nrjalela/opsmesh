"""Stand-ins for the Claude calls (intake, exception agent, the gather step's tool use), so the whole graph runs offline."""

from __future__ import annotations

import json
from types import SimpleNamespace

from opsmesh.agents.exceptions import Draft, ExceptionAnalysis, plan_drafts
from opsmesh.agents.llm import LLMResult
from opsmesh.agents.schema import InvoiceExtraction


def extraction_from_truth(truth: dict, confidence: float = 0.98) -> InvoiceExtraction:
    def t(v):
        return {"value": v, "confidence": confidence}

    def n(v):
        return {"value": float(v) if v is not None else None, "confidence": confidence}

    return InvoiceExtraction.model_validate({
        "is_tax_invoice": True,
        "vendor_name": t(truth["vendor_name"]),
        "vendor_abn": t(truth["vendor_abn"]),
        "invoice_number": t(truth["invoice_number"]),
        "invoice_date": t(truth["invoice_date"]),
        "due_date": t(None),
        "po_number": t(truth["po_number"]),
        "currency": t("AUD"),
        "lines": [{
            "description": t(ln["description"]), "item_code": t(ln["item_code"]),
            "po_line": {"value": ln["po_line"], "confidence": confidence},
            "quantity": n(ln["quantity"]), "uom": t(ln["uom"]), "unit_price": n(ln["unit_price"]),
            "amount": n(ln["amount"]), "gst_applicable": {"value": ln["gst_applicable"], "confidence": confidence},
        } for ln in truth["lines"]],
        "subtotal_ex_gst": n(truth["subtotal"]),
        "gst_amount": n(truth["gst_amount"]),
        "total_inc_gst": n(truth["total"]),
        "remarks": t(truth["remarks"]),
        "notes_for_ap": "",
    })


def fake_result(output) -> LLMResult:
    return LLMResult(output=output, model="fake", input_tokens=100, output_tokens=50, cache_read_tokens=0,
                     cost_usd=0.001, duration_ms=5, thinking_summary="(stubbed)", request_id=None)


def fake_exception_agent(match, inv, master):
    requests = plan_drafts(match, inv, master)
    analysis = ExceptionAnalysis(
        headline="stub headline", explanation="stub", recommended_action="stub",
        drafts=[Draft(kind="internal_note", to="whoever the model says", subject="s", body="b") for _ in requests],
    )
    return fake_result(analysis), requests


# --- the gather step's tool-use turns -------------------------------------------------------------

def usage(input_tokens: int = 800, output_tokens: int = 120, cache_read: int = 0, cache_write: int = 0):
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                           cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write)


def tool_use(name: str, args: dict, n: int):
    return SimpleNamespace(type="tool_use", id=f"toolu_{n:03d}", name=name, input=args)


def text_block(text: str):
    return SimpleNamespace(type="text", text=text)


def response(content: list, stop_reason: str | None = None, model: str = "claude-haiku-5-5", **usage_kw):
    stop = stop_reason or ("tool_use" if any(b.type == "tool_use" for b in content) else "end_turn")
    return SimpleNamespace(content=content, stop_reason=stop, model=model, usage=usage(**usage_kw),
                           stop_details=None)


def brief_fields(messages: list[dict]) -> dict:
    """The invoice fields the gather step sent Claude in its first message."""
    text = messages[0]["content"][0]["text"]
    return json.loads(text.split("\n\n", 1)[1])


class FakeClaude:
    """Stands in for opsmesh.agents.llm.tool_turn. `policy(messages)` returns the next response.

    Every request is kept (a copy of the message list) so tests can check what was sent.
    """

    def __init__(self, policy) -> None:
        self.policy = policy
        self.requests: list[dict] = []

    def __call__(self, *, system: str, tools: list[dict], messages: list[dict], effort: str = "low",
                 max_tokens: int = 8000):
        self.requests.append({"system": system, "tools": tools, "messages": list(messages), "effort": effort})
        return self.policy(messages)


def diligent_agent(messages: list[dict]):
    """Does what the recipe prompt asks: everything in one turn, a search by name if the ABN is unknown, a summary."""
    if len(messages) == 3 and '"matches": []' in messages[2]["content"][0]["content"]:
        first_word = brief_fields(messages)["supplier_name"].split()[0]
        return response([tool_use("get_supplier", {"name": first_word}, 90)], cache_read=900, output_tokens=40)
    if len(messages) > 1:
        return response([text_block("Fetched the supplier, the PO, its receipts and its bills.")],
                        cache_read=900, output_tokens=40)
    inv = brief_fields(messages)
    calls = [("get_supplier", {"abn": inv["supplier_abn"]}), ("get_vendor_bill", {"bill_ref": inv["invoice_number"]})]
    if inv["po_number"]:
        calls += [(t, {"po_ref": inv["po_number"]}) for t in ("get_purchase_order", "get_bills_for_po", "get_receipts")]
    return response([tool_use(name, args, n) for n, (name, args) in enumerate(calls, 1)], cache_write=900)
