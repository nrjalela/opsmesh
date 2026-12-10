"""Run the invoice agent on every Odoo fixture and score its verdicts against the seed manifest.

    .venv/bin/python -m opsmesh.replay.eval_odoo --dry-run       # check Odoo, the fixtures and the key; spends nothing
    .venv/bin/python -m opsmesh.replay.eval_odoo                 # 3 runs of all 27 invoices
    .venv/bin/python -m opsmesh.replay.eval_odoo --runs 1 --only ODOO-013 ODOO-023
    .venv/bin/python -m opsmesh.replay.eval_odoo --model claude-sonnet-5-5

Costs money: each invoice is two to four Claude calls (read the PDF, gather from Odoo, explain any
exception). Needs ANTHROPIC_API_KEY, the local Odoo running and seeded (docker compose up -d;
python -m scripts.seed_odoo), and the fixtures (python -m scripts.make_odoo_fixtures). The model
comes from OPSMESH_MODEL in .env unless --model is given (for that run only; .env is not changed).
Before any run, a free model lookup checks the API key and model ID, so a bad key stops the eval
instead of failing every invoice.

Each run checks the PDF as a pre-payment audit of the Odoo bill it was entered as. A verdict is
correct when a planted mismatch is flagged with the expected exception type, or a clean bill or
near miss is not flagged at all. With --runs N, an invoice counts as correct only if it is correct
on every run. The pass bar: no missed mismatch, no flagged near miss, at least 26 of 27 correct.

Writes data/odoo/eval/<model>.md (the results table) and <model>.json (every run in detail).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

from opsmesh.agents import graph as graph_mod
from opsmesh.agents.llm import access_problem, api_key_available, model_name, price_for
from opsmesh.config import DATA_DIR, load_pricing
from opsmesh.engine.matching import EXCEPTION_LABELS, ExceptionType
from opsmesh.replay.accuracy import score_invoice

FIXTURE_DIR = DATA_DIR / "odoo" / "fixtures"
EVAL_DIR = DATA_DIR / "odoo" / "eval"
PASS_MIN_CORRECT = 26  # of 27; plus no missed mismatch and no flagged near miss


def label(exception: str | None) -> str:
    return EXCEPTION_LABELS[ExceptionType(exception)].lower() if exception else "not flagged"


# --- one run of one invoice -------------------------------------------------------------------------

def run_invoice(fixture: dict, folder: Path = FIXTURE_DIR) -> dict:
    graph = graph_mod.build_graph()  # its own checkpointer, so runs can go in parallel
    state = graph_mod.start_run(
        graph, fixture["doc_id"], folder / fixture["file"], fixture["received_date"], source="odoo",
        odoo_bill={"id": fixture["odoo_bill"]["id"], "name": fixture["odoo_bill"]["name"]})
    return score(fixture, state)


def score(fixture: dict, state: dict) -> dict:
    """Compare one finished run with the answer key. Pure: tests feed it states directly."""
    match = state.get("match")
    got = sorted({e["type"] for e in match["exceptions"]}) if match else None
    expected = fixture["expected_exception"]
    if got is None:
        correct = exact = False
    elif fixture["should_flag"]:
        correct, exact = expected in got, got == [expected]
    else:
        correct = exact = got == []

    extraction_errors = [
        f"{r['field']} read as {r['got']!r}, expected {r['expected']!r}"
        for r in score_invoice(state.get("extraction"), fixture["invoice"]) if not r["correct"]
    ]
    evidence = state.get("evidence") or {}
    errors = state.get("errors") or []
    stage, reasons = None, []
    if not correct:
        if any("declined" in e for e in errors):
            stage, reasons = "refusal", [e for e in errors if "declined" in e]
        elif state.get("extraction") is None or state.get("invoice") is None:
            stage, reasons = "extraction", errors or ["required fields couldn't be read"]
        elif evidence.get("gaps") or any(e.startswith("Odoo lookup") for e in errors):
            stage = "tool use"
            reasons = [f"didn't {g}" for g in evidence.get("gaps", [])] or [e for e in errors if e.startswith("Odoo")]
            if evidence.get("stop") == "turn_cap":
                reasons.append(f"stopped at the {evidence.get('turns')}-turn limit")
        elif extraction_errors:
            stage, reasons = "extraction", extraction_errors
        else:
            stage = "matching"
            reasons = [f"expected {label(expected)}, got " + (", ".join(label(t) for t in got) or "not flagged")]

    steps = state.get("steps") or []
    tokens = {k: sum(s.get(k, 0) for s in steps) for k in
              ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")}
    calls = evidence.get("calls", [])
    return {
        "doc_id": fixture["doc_id"],
        "case_id": fixture["case_id"],
        "category": fixture["category"],
        "expected": expected,
        "got": got,
        "correct": correct,
        "exact": exact,
        "route": (state.get("route") or {}).get("action"),
        "stage": stage,
        "reasons": reasons,
        "extraction_errors": extraction_errors,
        "tool_calls": [f"{c['tool']}({', '.join(f'{k}={v!r}' for k, v in c['args'].items())})"
                       + ("" if c["ok"] else " [error]") for c in calls],
        "turns": evidence.get("turns"),
        "tokens": tokens,
        "cost_usd": round(sum(s.get("cost_usd", 0.0) for s in steps), 6),
        "llm_ms": sum(s["duration_ms"] for s in steps if s["kind"] == "llm"),
        "models": sorted({s["model"] for s in steps if s.get("model")}),
    }


# --- many runs ------------------------------------------------------------------------------------

def run_eval(fixtures: list[dict], runs: int, *, workers: int = 4, folder: Path = FIXTURE_DIR,
             on_result: Callable[[int, dict], None] | None = None) -> list[list[dict]]:
    """results[run][i] is fixture i's result on that run. Needs graph_mod.use_toolbox() first."""
    results: list[list[dict | None]] = [[None] * len(fixtures) for _ in range(runs)]
    jobs = [(r, i) for r in range(runs) for i in range(len(fixtures))]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(run_invoice, fixtures[i], folder): (r, i) for r, i in jobs}
        for fut in as_completed(futures):
            r, i = futures[fut]
            results[r][i] = fut.result()
            if on_result:
                on_result(r + 1, results[r][i])
    return results  # type: ignore[return-value]


def summarise(fixtures: list[dict], results: list[list[dict]], model: str) -> dict:
    n, runs = len(fixtures), len(results)
    per_invoice = []
    for i, fx in enumerate(fixtures):
        rows = [run[i] for run in results]
        verdicts = {json.dumps(row["got"]) for row in rows}
        per_invoice.append({
            "doc_id": fx["doc_id"], "case_id": fx["case_id"], "category": fx["category"], "ref": fx["odoo_bill"]["ref"],
            "expected": fx["expected_exception"], "correct_every_run": all(row["correct"] for row in rows),
            "same_verdict_every_run": len(verdicts) == 1, "runs": rows,
            "mean_cost_usd": round(sum(row["cost_usd"] for row in rows) / runs, 6),
        })
    mismatches = [p for p in per_invoice if p["category"] == "mismatch"]
    near = [p for p in per_invoice if p["category"] == "near_miss_clean"]
    all_rows = [row for run in results for row in run]
    missed = [p["doc_id"] for p in mismatches if not p["correct_every_run"]]
    flagged_near = [p["doc_id"] for p in near if any(row["got"] for row in p["runs"])]
    correct_all = sum(p["correct_every_run"] for p in per_invoice)
    tokens = {k: sum(row["tokens"][k] for row in all_rows) for k in all_rows[0]["tokens"]} if all_rows else {}
    prompt = tokens.get("input_tokens", 0) + tokens.get("cache_read_tokens", 0) + tokens.get("cache_write_tokens", 0)
    total_cost = sum(row["cost_usd"] for row in all_rows)
    return {
        "model": model,
        "date": date.today().isoformat(),
        "invoices": n,
        "runs": runs,
        "prices": {"source": load_pricing().source, "checked": load_pricing().checked,
                   "per_million_tokens": (price_for(model).model_dump(mode="json") if price_for(model) else None)},
        "correct_per_run": [sum(row["correct"] for row in run) for run in results],
        "exact_per_run": [sum(row["exact"] for row in run) for run in results],
        "correct_every_run": correct_all,
        "same_verdict_every_run": sum(p["same_verdict_every_run"] for p in per_invoice),
        "missed_mismatches": missed,
        "flagged_near_misses": flagged_near,
        "passed": not missed and not flagged_near and correct_all >= min(PASS_MIN_CORRECT, n),
        "cost_usd_total": round(total_cost, 4),
        "cost_usd_per_invoice": round(total_cost / len(all_rows), 6) if all_rows else 0.0,
        "tokens_total": tokens,
        "tokens_per_invoice": {k: round(v / len(all_rows)) for k, v in tokens.items()} if all_rows else {},
        "cache_read_share": round(tokens.get("cache_read_tokens", 0) / prompt, 3) if prompt else 0.0,
        "per_invoice": per_invoice,
    }


# --- the report -----------------------------------------------------------------------------------

def _cell(row: dict) -> str:
    mark = "✓" if row["correct"] else "✗"
    if row["got"] is None:
        return f"{mark} no verdict"
    return f"{mark} " + (", ".join(label(t) for t in row["got"]) or "not flagged")


def report_markdown(s: dict) -> str:
    runs, n = s["runs"], s["invoices"]
    p = s["prices"]["per_million_tokens"]
    t = s["tokens_per_invoice"]
    lines = [
        f"# Invoice agent eval: {s['model']}",
        "",
        f"Run on {s['date']} against the local Odoo: {n} supplier invoice PDFs for the seeded vendor bills, "
        f"{runs} run{'s' if runs != 1 else ''} each. Each run is a pre-payment check of the Odoo bill: Claude reads "
        "the PDF, fetches the supplier, PO, receipts and earlier bills through the Odoo MCP server, and the "
        "deterministic three-way match decides. The answer key is data/odoo/seed_manifest.json.",
        "",
        f"## Result: {'PASS' if s['passed'] else 'FAIL'}",
        "",
        "| Measure | Result | Bar |",
        "|---|---|---|",
        f"| Correct on every run | {s['correct_every_run']} of {n} | at least {min(PASS_MIN_CORRECT, n)} |",
        f"| Planted mismatches missed (any run) | {len(s['missed_mismatches'])} | 0 |",
        f"| Near misses flagged (any run) | {len(s['flagged_near_misses'])} | 0 |",
        f"| Correct per run | {', '.join(str(c) for c in s['correct_per_run'])} of {n} | |",
        f"| Exactly the expected exception, per run | {', '.join(str(c) for c in s['exact_per_run'])} of {n} | |",
        f"| Same verdict on every run | {s['same_verdict_every_run']} of {n} | |",
        f"| Cost per invoice (mean of all runs) | ${s['cost_usd_per_invoice']:.4f} | |",
        f"| Total cost, all runs | ${s['cost_usd_total']:.2f} | |",
        "",
        "## Tokens per invoice (mean)",
        "",
        "| Input (not cached) | Cache read | Cache write | Output | Share of prompt read from cache |",
        "|---|---|---|---|---|",
        f"| {t.get('input_tokens', 0):,} | {t.get('cache_read_tokens', 0):,} | {t.get('cache_write_tokens', 0):,} | "
        f"{t.get('output_tokens', 0):,} | {s['cache_read_share']:.0%} |",
        "",
    ]
    if p:
        lines += [f"Prices per million tokens: input ${p['input']}, output ${p['output']}, cache write "
                  f"${p['cache_write']}, cache read ${p['cache_read']} (config/model_pricing.yaml, checked "
                  f"{s['prices']['checked']} against {s['prices']['source']}).", ""]
    head = "| Invoice | Case | Expected | " + " | ".join(f"Run {r + 1}" for r in range(runs)) + " | Cost per run |"
    lines += ["## Every invoice", "", head, "|" + "---|" * (runs + 4)]
    for inv in s["per_invoice"]:
        case = inv["case_id"] or "clean"
        cells = " | ".join(_cell(row) for row in inv["runs"])
        lines.append(f"| {inv['doc_id']} {inv['ref']} | {case} | {label(inv['expected'])} | {cells} | "
                     f"${inv['mean_cost_usd']:.4f} |")
    failures = [(inv, r + 1, row) for inv in s["per_invoice"] for r, row in enumerate(inv["runs"]) if not row["correct"]]
    lines += ["", "## Failures", ""]
    if not failures:
        lines.append("None.")
    for inv, r, row in failures:
        lines.append(f"- {inv['doc_id']} ({inv['case_id'] or 'clean'}), run {r}: {row['stage']}: "
                     + "; ".join(row["reasons"]) + ".")
    slips = [(inv, r + 1, row) for inv in s["per_invoice"] for r, row in enumerate(inv["runs"])
             if row["correct"] and row["extraction_errors"]]
    if slips:
        lines += ["", "## Extraction slips that didn't change the verdict", ""]
        for inv, r, row in slips:
            lines.append(f"- {inv['doc_id']}, run {r}: " + "; ".join(row["extraction_errors"]) + ".")
    return "\n".join(lines) + "\n"


def write_report(summary: dict, folder: Path = EVAL_DIR) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    md, js = folder / f"{summary['model']}.md", folder / f"{summary['model']}.json"
    md.write_text(report_markdown(summary))
    js.write_text(json.dumps(summary, indent=2) + "\n")
    return md, js


# --- checks before spending -------------------------------------------------------------------------

def preflight(fixtures: list[dict], toolbox, folder: Path = FIXTURE_DIR) -> list[str]:
    """Every fixture's PDF exists and its bill is in Odoo with the same total. Uses the agent login; no Claude."""
    problems = []
    for fx in fixtures:
        if not (folder / fx["file"]).exists():
            problems.append(f"{fx['file']} is missing: run python -m scripts.make_odoo_fixtures")
            continue
        found = toolbox.call("get_vendor_bill", {"bill_ref": fx["odoo_bill"]["ref"]})
        if not found.ok:
            problems.append(f"{fx['doc_id']}: Odoo lookup of {fx['odoo_bill']['ref']} failed: {found.error}")
            continue
        bill = next((b for b in found.data["matches"] if b["odoo_id"] == fx["odoo_bill"]["id"]), None)
        if bill is None:
            problems.append(f"{fx['doc_id']}: Odoo has no bill id {fx['odoo_bill']['id']} for {fx['odoo_bill']['ref']}. "
                            "Is this the database the manifest was written from?")
        elif bill["amount_total"] != fx["odoo_bill"]["amount_total"]:
            problems.append(f"{fx['doc_id']}: Odoo bill total {bill['amount_total']} differs from the fixture's "
                            f"{fx['odoo_bill']['amount_total']}.")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Score the invoice agent on the Odoo fixtures.")
    ap.add_argument("--runs", type=int, default=3, help="runs per invoice (default 3)")
    ap.add_argument("--only", nargs="*", metavar="DOC_ID", help="just these fixtures, e.g. ODOO-013")
    ap.add_argument("--model", help="override OPSMESH_MODEL for this run")
    ap.add_argument("--workers", type=int, default=4, help="invoices in flight at once (default 4)")
    ap.add_argument("--dry-run", action="store_true", help="check Odoo and the fixtures, then stop")
    args = ap.parse_args(argv)
    if args.runs < 1:
        ap.error("--runs must be at least 1")
    if args.model:
        os.environ["OPSMESH_MODEL"] = args.model
    model = model_name()
    if price_for(model) is None:
        print(f"{model} has no price in config/model_pricing.yaml. Add it from Anthropic's pricing page first.")
        return 2

    from opsmesh.agents.mcp_tools import OdooToolbox
    from scripts.make_odoo_fixtures import load_index

    fixtures = load_index(FIXTURE_DIR)
    if args.only:
        fixtures = [f for f in fixtures if f["doc_id"] in set(args.only)]
        unknown = set(args.only) - {f["doc_id"] for f in fixtures}
        if unknown:
            print(f"No fixture called {', '.join(sorted(unknown))}.")
            return 2
    if not args.dry_run and not api_key_available():
        print("ANTHROPIC_API_KEY isn't set (see .env.example).")
        return 2
    if api_key_available() and (problem := access_problem(model)):  # free; stops a bad key before any run
        print(problem)
        return 2

    with OdooToolbox() as toolbox:
        problems = preflight(fixtures, toolbox)
        if problems:
            print("Odoo or the fixtures aren't ready:\n  " + "\n  ".join(problems))
            return 1
        print(f"Odoo and {len(fixtures)} fixtures check out. Model {model}, {args.runs} run(s), "
              f"{len(fixtures) * args.runs} invoice runs.")
        if args.dry_run:
            return 0
        graph_mod.use_toolbox(toolbox)

        def progress(run: int, row: dict) -> None:
            mark = "✓" if row["correct"] else "✗"
            got = "no verdict" if row["got"] is None else (", ".join(row["got"]) or "clean")
            print(f"  run {run}  {row['doc_id']}  {row['case_id'] or 'clean':<5} {mark} {got:<28} "
                  f"${row['cost_usd']:.4f}", flush=True)

        try:
            results = run_eval(fixtures, args.runs, workers=args.workers, on_result=progress)
        finally:
            graph_mod.use_toolbox(None)

    summary = summarise(fixtures, results, model)
    md, js = write_report(summary)
    print(f"\n{'PASS' if summary['passed'] else 'FAIL'}: {summary['correct_every_run']} of {len(fixtures)} correct on "
          f"every run (per run: {', '.join(map(str, summary['correct_per_run']))}). "
          f"${summary['cost_usd_per_invoice']:.4f} per invoice, ${summary['cost_usd_total']:.2f} in all.")
    print(f"Report: {md.relative_to(DATA_DIR.parent)}  Detail: {js.relative_to(DATA_DIR.parent)}")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
