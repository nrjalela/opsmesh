# CLAUDE.md

OpsMesh is a supplier-invoice automation demo for a fictional Geelong manufacturer (Corio Packaging). A Claude agent reads each invoice PDF, plain Python runs the three-way match, and risky invoices wait for a person. All data is synthetic.

## Stack

- **Python 3.13** (`requires-python >= 3.11`), dependencies pinned exactly in `requirements*.txt`
  - `requirements.txt`: full app (Anthropic SDK, LangGraph, Pydantic, reportlab, pypdfium2, Streamlit, pandas, altair)
  - `requirements-dev.txt`: the above plus pytest
  - `requirements-live.txt`: minimal set for the GitHub Actions live runner
- **LangGraph** `StateGraph` with a SQLite checkpointer; human review uses `interrupt`
- **Claude** via the Anthropic SDK, model from `OPSMESH_MODEL` (default `claude-sonnet-5-5`), structured outputs into Pydantic schemas
- **Web**: React 19 + TypeScript + Vite + Vitest in `web/`, deployed to GitHub Pages
- **Local ERP**: Odoo 20 Community in Docker (Purchase, Inventory, Invoicing, `l10n_au`)
- **MCP**: official Python SDK `mcp==2.3.0` (FastMCP is called `MCPServer` in 2.x: `from mcp.server.mcpserver import MCPServer`)
- **CI**: `.github/workflows/ci.yml` (pytest + web test/build + Pages deploy); `.github/workflows/live.yml` (issue-driven live mode)

## Layout

```
opsmesh/engine/   deterministic AP logic, no LLM: matching.py (three-way match), master.py (MasterData),
                  models.py (Vendor, PurchaseOrder, GoodsReceipt, PostedInvoice, InvoiceDocument), abn, terms, money
opsmesh/agents/   intake + exception agents, gather.py (Claude's Odoo tool-use loop), mcp_tools.py (OdooToolbox, the
                  MCP client), approval router, graph.py (LangGraph workflow), llm.py (SDK wrapper, costing)
opsmesh/data/     seeded synthetic dataset generator (catalog.py, scenarios.py, pdf.py, generate.py)
opsmesh/replay/   record runs, score accuracy against data/answer_key.json, export bundle for the web,
                  eval_odoo.py (the invoice agent on the Odoo fixtures, scored against seed_manifest.json)
opsmesh/live/     GitHub Actions live mode (issue parsing, gate, state branch, comments)
opsmesh/erp/      odoo_client.py: XML-RPC client, plain-English OdooError types, call policies (agent_policy = the allowlist);
                  odoo_master.py: tool results -> MasterData (earlier-bills rule) and evidence_gaps
opsmesh/mcp/      odoo_server.py (MCP wiring, stdio) + odoo_tools.py (tool logic and output models, testable without MCP)
.mcp.json        registers the `odoo` MCP server for Claude Code (relative .venv path, started from the repo root)
app/, streamlit_app.py   local Streamlit console (replay + password-gated live mode)
config/           tolerances.yaml, approval_rules.yaml, company.yaml, model_pricing.yaml: policy and prices live here
data/master/      ERP-shaped JSON: vendors, purchase_orders, goods_receipts, ap_ledger
data/invoices/    40 generated PDFs + index.json;  data/replays/  recorded runs
scripts/          utilities run as modules: check_model, seed_odoo (XML-RPC seed of the local Odoo),
                  hard_invoices (four invoices that aren't in Odoo, and their answer key),
                  make_odoo_fixtures (a supplier invoice PDF per seeded bill and hard invoice)
docker-compose.yml, docker/odoo/   local Odoo 20 Community (pinned image) + Postgres 17
data/odoo/        seed_manifest.json (planted mismatches and near misses, new_invoices for the hard ones; the answer key), fixtures/ (31 PDFs +
                  index.json), eval/ (<model>.md results table and <model>.json detail; <model>-goal.* for the
                  goal prompt; <model>-prompt-variants.md compares the two)
tests/            pytest; builders.py and fakes.py (incl. FakeClaude for tool-use turns) let the whole graph run offline;
                  fake_odoo.py is a tiny in-memory Odoo; seeded_odoo.py fills it with the full seed plan
web/              React replay site
```

## Running things

Always use the project venv (`.venv/bin/...`).

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                       # all tests, no API key needed
.venv/bin/streamlit run streamlit_app.py         # local console
.venv/bin/python -m opsmesh.data.generate        # regenerate data + PDFs (seeded, byte-identical)
.venv/bin/python -m scripts.check_model          # one tiny call to confirm the model ID
.venv/bin/python -m opsmesh.replay.record --force  # re-record all 40 runs (costs ~$0.60)
.venv/bin/python -m opsmesh.replay.export_web    # required before the site shows new replay data
cd web && npm ci && npm run dev                  # site locally; npm test / npm run build as in CI
docker compose up -d                             # local Odoo 20 Community + Postgres (needs ODOO_* in .env)
.venv/bin/python -m scripts.seed_odoo            # seed Odoo, write data/odoo/seed_manifest.json; --verify / --plan
.venv/bin/python -m scripts.seed_odoo --agent-user  # create/refresh only the OpsMesh Agent login
.venv/bin/python -m opsmesh.mcp.odoo_server     # the MCP server (stdio); Claude Code starts it from .mcp.json
OPSMESH_ODOO_TESTS=1 .venv/bin/python -m pytest -m odoo  # end-to-end MCP + invoice-agent tests against the local Odoo
.venv/bin/python -m scripts.hard_invoices       # rewrite new_invoices in seed_manifest.json (no Odoo needed)
.venv/bin/python -m scripts.make_odoo_fixtures  # rebuild data/odoo/fixtures (seeded, byte-identical)
.venv/bin/python -m opsmesh.replay.eval_odoo --dry-run   # check Odoo, fixtures and API key, no spend
.venv/bin/python -m opsmesh.replay.eval_odoo [--runs 3] [--model M] [--prompt-variant recipe|goal]  # paid eval; ask the user before running
docker compose down -v                           # wipe Odoo completely (the seed refuses to run twice)
```

Secrets go in `.env` (copy `.env.example`): `ANTHROPIC_API_KEY`, `OPSMESH_MODEL`, `LIVE_MODE_PASSWORD`, and for Odoo `ODOO_URL`, `ODOO_DB`, `ODOO_USER` / `ODOO_PASSWORD` (admin, used by the seed only) and `ODOO_AGENT_USER` / `ODOO_AGENT_PASSWORD` (the OpsMesh Agent login the MCP server uses). `.env` is gitignored and must never be committed; `.mcp.json` must never carry credentials.

## Code conventions

- **The match decides, the model explains.** Anything that determines whether an invoice is paid (matching, tolerances, routing, who receives an email) is deterministic, tested Python in `opsmesh/engine` or the router. LLMs only extract fields and write prose.
- **Money is `Decimal`, never float.** Use `opsmesh.engine.money` helpers for rounding to cents. Prices on records are ex GST; GST is 10% with tax codes `GST` / `FRE`.
- **Domain records are Pydantic models** in `opsmesh/engine/models.py`. New data sources should produce these shapes so the engine doesn't change.
- **Tunable policy goes in `config/*.yaml`**, loaded through `opsmesh/config.py`.
- **Model prices live only in `config/model_pricing.yaml`** (USD per million tokens: input, output, 5-minute cache write, cache read), with the date they were checked against Anthropic's pricing page. Check the page before changing or adding a model. Costs are computed by `llm.cost_usd`; an unpriced model costs $0 and the eval refuses it.
- **Claude API calls.** `llm.structured_call` for one structured reply, `llm.tool_turn` for a tool-use loop turn. Send `fallbacks` only where `supports_fallback(model)` (Haiku has no server-side fallback). Keep tool-loop conversations append-only: never edit earlier messages (preserved thinking rejects it); cache with the system breakpoint plus top-level automatic caching. Log input, cache-read, cache-write and output tokens on every LLM step.
- **Deterministic data.** Generators are seeded and must produce identical output on every run.
- **Synthetic data rules.** Invented names only; ABNs generated to pass the ATO checksum; emails on the reserved `.example` domain; PDFs stamped "SYNTHETIC DOCUMENT".
- **Style.** Every module opens with a docstring saying what it is and how to run it; `from __future__ import annotations`; type hints throughout; small dataclasses/Pydantic models over dicts; entry points run as `python -m package.module`.
- **Tests run offline.** CI has no API key: use `tests/fakes.py` stand-ins for Claude calls, and `tests/builders.py` for records. Cover both sides of every tolerance.
- **Odoo.** Talk to it over XML-RPC with the stdlib through `opsmesh.erp.odoo_client.OdooClient`. Keep pure planning separate from Odoo calls so tests run without Docker. Odoo image tags are pinned to exact builds; XML-RPC is deprecated upstream (removal planned for Odoo 22).
- **The invoice agent only reads Odoo.** In Odoo mode (`start_run(..., source="odoo")`) Claude is offered the MCP tools the server marks read-only, never `create_draft_bill`; "post" means "cleared for payment" in the run log, with no Odoo write. Code (`evidence_gaps`) decides whether enough was fetched; a gap sends the invoice to a person rather than backfilling the fetch. Each fixture run names its Odoo bill, and only bills with a lower Odoo id count as earlier bills.
- **Gather prompts.** `gather.PROMPTS` has "recipe" (default, names the records to fetch) and "goal" (what the check must decide, no steps). Tests pin both texts by hash because the committed results belong to them: change a prompt and the eval has to be run again.
- **Exception types.** Every `ExceptionType` needs a label, an owner and a rule in `config/approval_rules.yaml` (a test checks). "PO belongs to a different supplier" (`po_other_supplier`) is a fraud signal and goes to the AP Supervisor; "PO missing or not found" stays with the AP Officer. The lookalike-name limit is `vendors.lookalike_similarity` in `config/tolerances.yaml`.
- **Hard invoices** (`scripts/hard_invoices.py`) aren't in Odoo, so `odoo_bill` is null in their fixtures. They're scored on the reason (`expected_details`) and the reviewer as well as the verdict. Commit expected verdicts before running a paid eval, and don't tune prompts to the results.
- **Agents get Odoo only through the MCP server, under `agent_policy`.** It allows reads on an explicit model list and one write: `create` on `account.move` with `move_type='in_invoice'` and no status/auto-post/payment fields. Never post, confirm, validate, write, unlink or pay on the agent's behalf. A new tool that needs another call means widening the allowlist deliberately, with a test for both the allowed and the refused case. Tool errors are `OdooError` messages raised as `ToolError`, never tracebacks.
- **The agent logs in as "OpsMesh Agent"** (not admin), so its records carry an audit trail. Its Odoo rights alone could post bills; the allowlist is the control that keeps it to drafts. Deleting is blocked in Odoo too: an `ir.access` restriction on `account.move` scoped to the "OpsMesh Agent: no deleting" group (set up by `seed_odoo`). Odoo 20 replaced `ir.model.access`/`ir.rule` with `ir.access`: group permissions are OR-ed, restrictions (no group) are AND-ed for every user. Tests and scripts clean up as admin, never as the agent.
- **Dependencies are pinned exactly** (`pkg==x.y.z`); add new ones to the right requirements file.
- **Writing.** README and docs are plain English for recruiters and AP people: short sentences, concrete numbers, no hype.

## Week 6 backlog

Not started. Plan it with the user before building.

- **Bank account check.** Compare the account number printed on the invoice, in code, with the supplier's bank accounts on file in Odoo. Any difference holds the invoice for a person. Today `_check_vendor` in `opsmesh/engine/matching.py` only looks for a printed notice, which leaves these gaps:
  - **Known suppliers aren't checked.** The notice is only looked for when the supplier is unknown or blocked. A real, active supplier's invoice with a "bank details have changed" notice raises no exception and can auto-post.
  - **Wording.** The notice has to contain "bank" or "account details". "Our new payment details" is missed even when Claude reads it perfectly.
  - **No notice.** A different account number printed without a message isn't noticed at all.
  - **Reading.** The notice was missed on 1 of the 6 paid runs of H2. The eval now saves the extraction, so the next miss can be diagnosed.
  - **What it needs:** synthetic bank accounts in `seed_odoo`, account numbers printed on the fixture PDFs, a BSB and account field in the extraction schema, and read access to `res.partner.bank` in `agent_policy` (a deliberate widening, with tests for the allowed and refused cases). It also needs its own exception type with a routing rule, and tests for all four gaps. New fixtures or schema fields mean a new paid eval: ask first.

## Working with the user

- Show a plan and get an explicit OK before building anything non-trivial.
- Before any push to the public repo: prove `.env` is untracked, scan the full commit history for secrets (including literal `.env` values, without printing them), and list the 5 largest tracked files.
- The public demo is the static React replay site; Streamlit stays local. Don't put live mode or API keys online.
