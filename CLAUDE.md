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
opsmesh/agents/   intake + exception agents, approval router, graph.py (LangGraph workflow), llm.py (SDK wrapper)
opsmesh/data/     seeded synthetic dataset generator (catalog.py, scenarios.py, pdf.py, generate.py)
opsmesh/replay/   record runs, score accuracy against data/answer_key.json, export bundle for the web
opsmesh/live/     GitHub Actions live mode (issue parsing, gate, state branch, comments)
opsmesh/erp/      odoo_client.py: XML-RPC client, plain-English OdooError types, call policies (agent_policy = the allowlist)
opsmesh/mcp/      odoo_server.py (MCP wiring, stdio) + odoo_tools.py (tool logic and output models, testable without MCP)
.mcp.json        registers the `odoo` MCP server for Claude Code (relative .venv path, started from the repo root)
app/, streamlit_app.py   local Streamlit console (replay + password-gated live mode)
config/           tolerances.yaml, approval_rules.yaml, company.yaml: policy lives here, not in code or prompts
data/master/      ERP-shaped JSON: vendors, purchase_orders, goods_receipts, ap_ledger
data/invoices/    40 generated PDFs + index.json;  data/replays/  recorded runs
scripts/          utilities run as modules: check_model, seed_odoo (XML-RPC seed of the local Odoo)
docker-compose.yml, docker/odoo/   local Odoo 20 Community (pinned image) + Postgres 17
data/odoo/        seed_manifest.json: planted mismatches and near-miss clean bills, the answer key for Odoo runs
tests/            pytest; builders.py and fakes.py let the whole graph run offline; fake_odoo.py is an in-memory Odoo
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
OPSMESH_ODOO_TESTS=1 .venv/bin/python -m pytest -m odoo  # end-to-end MCP test against the local Odoo
docker compose down -v                           # wipe Odoo completely (the seed refuses to run twice)
```

Secrets go in `.env` (copy `.env.example`): `ANTHROPIC_API_KEY`, `OPSMESH_MODEL`, `LIVE_MODE_PASSWORD`, and for Odoo `ODOO_URL`, `ODOO_DB`, `ODOO_USER` / `ODOO_PASSWORD` (admin, used by the seed only) and `ODOO_AGENT_USER` / `ODOO_AGENT_PASSWORD` (the OpsMesh Agent login the MCP server uses). `.env` is gitignored and must never be committed; `.mcp.json` must never carry credentials.

## Code conventions

- **The match decides, the model explains.** Anything that determines whether an invoice is paid (matching, tolerances, routing, who receives an email) is deterministic, tested Python in `opsmesh/engine` or the router. LLMs only extract fields and write prose.
- **Money is `Decimal`, never float.** Use `opsmesh.engine.money` helpers for rounding to cents. Prices on records are ex GST; GST is 10% with tax codes `GST` / `FRE`.
- **Domain records are Pydantic models** in `opsmesh/engine/models.py`. New data sources should produce these shapes so the engine doesn't change.
- **Tunable policy goes in `config/*.yaml`**, loaded through `opsmesh/config.py`.
- **Deterministic data.** Generators are seeded and must produce identical output on every run.
- **Synthetic data rules.** Invented names only; ABNs generated to pass the ATO checksum; emails on the reserved `.example` domain; PDFs stamped "SYNTHETIC DOCUMENT".
- **Style.** Every module opens with a docstring saying what it is and how to run it; `from __future__ import annotations`; type hints throughout; small dataclasses/Pydantic models over dicts; entry points run as `python -m package.module`.
- **Tests run offline.** CI has no API key: use `tests/fakes.py` stand-ins for Claude calls, and `tests/builders.py` for records. Cover both sides of every tolerance.
- **Odoo.** Talk to it over XML-RPC with the stdlib through `opsmesh.erp.odoo_client.OdooClient`. Keep pure planning separate from Odoo calls so tests run without Docker. Odoo image tags are pinned to exact builds; XML-RPC is deprecated upstream (removal planned for Odoo 22).
- **Agents get Odoo only through the MCP server, under `agent_policy`.** It allows reads on an explicit model list and one write: `create` on `account.move` with `move_type='in_invoice'` and no status/auto-post/payment fields. Never post, confirm, validate, write, unlink or pay on the agent's behalf. A new tool that needs another call means widening the allowlist deliberately, with a test for both the allowed and the refused case. Tool errors are `OdooError` messages raised as `ToolError`, never tracebacks.
- **The agent logs in as "OpsMesh Agent"** (not admin), so its records carry an audit trail. Its Odoo rights alone could post bills; the allowlist is the control that keeps it to drafts. Deleting is blocked in Odoo too: an `ir.access` restriction on `account.move` scoped to the "OpsMesh Agent: no deleting" group (set up by `seed_odoo`). Odoo 20 replaced `ir.model.access`/`ir.rule` with `ir.access`: group permissions are OR-ed, restrictions (no group) are AND-ed for every user. Tests and scripts clean up as admin, never as the agent.
- **Dependencies are pinned exactly** (`pkg==x.y.z`); add new ones to the right requirements file.
- **Writing.** README and docs are plain English for recruiters and AP people: short sentences, concrete numbers, no hype.

## Working with the user

- Show a plan and get an explicit OK before building anything non-trivial.
- Before any push to the public repo: prove `.env` is untracked, scan the full commit history for secrets (including literal `.env` values, without printing them), and list the 5 largest tracked files.
- The public demo is the static React replay site; Streamlit stays local. Don't put live mode or API keys online.
