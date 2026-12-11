# OpsMesh

**Supplier-invoice automation for a (fictional) Geelong manufacturer: a Claude agent reads each invoice, plain code runs the three-way match, and anything risky waits for a person.**
Built by a former ERP implementation analyst, it handles the exceptions AP teams actually fight: short shipments, duplicate invoices, GST errors and a vendor-impersonation attempt.

**Live demo: [nrjalela.github.io/opsmesh](https://nrjalela.github.io/opsmesh/)** (recorded runs, free to explore, nothing to install)

> **100% of fields correct (645 of 645) across 40 invoices** · exceptions match the answer key on 40 of 40 · 50% touchless · $0.015 of API cost per invoice

![AP dashboard: touchless rate, cycle time, value on hold, extraction accuracy, exceptions by type](docs/screenshot-dashboard.png)

> **All data is synthetic.** Corio Packaging, its 15 vendors, people, invoices and addresses are invented. ABNs are generated to pass the ATO checksum, so one could coincide with a real business by chance; none is meant to. Every invoice PDF is stamped "SYNTHETIC DOCUMENT", and email addresses use the reserved `.example` domain.

---

## What it does

Corio Packaging is a fictional packaging manufacturer in Geelong. Its AP team received 40 supplier invoices in September, from resin, cartons and ink through to freight and electrical contractors. OpsMesh processes each one:

1. **Intake agent (Claude).** Reads the PDF into a validated Pydantic schema, with a confidence score on every field.
2. **Validation (code).** ABN checksum, line and total arithmetic, and a confidence threshold.
3. **Three-way match (code).** Purchase order vs goods receipt vs invoice, with configurable tolerances.
4. **Exception agent (Claude).** Explains the problem in plain English and drafts the vendor email or internal note.
5. **Approval router (code).** Rules by amount and exception type. High-value or held invoices pause for a person with a LangGraph `interrupt`.
6. **Post or reject.** Posting sets a due date from the vendor's payment terms.

Every step is logged with its reasoning, rule trace, timing, tokens and cost, and you can read all of it for any invoice in the demo.

![Invoice detail: status, decision panel, the agent's explanation and a drafted note to the buyer](docs/screenshot-invoice.png)

## Architecture

```mermaid
flowchart LR
    PDF[Invoice PDF] --> IN["Intake agent<br/>Claude → Pydantic schema<br/>confidence per field"]
    IN --> VA["Validate<br/>ABN checksum · arithmetic<br/>confidence threshold"]
    VA --> MA["Three-way match<br/>plain Python"]
    MA -- exceptions --> EX["Exception agent<br/>Claude explains and drafts<br/>vendor email / internal note"]
    MA -- clean --> RO
    EX --> RO["Approval router<br/>rules: amount + exception type"]
    RO -- within limits --> PO[Post to ledger]
    RO -- needs a person --> HU{{"Human review<br/>LangGraph interrupt"}}
    HU -- approve --> PO
    HU -- reject --> RE[Rejected]
    MD[("Vendor master · POs<br/>goods receipts · AP ledger")] -.-> MA
```

The workflow is a LangGraph `StateGraph` ([opsmesh/agents/graph.py](opsmesh/agents/graph.py)). It was run once against the Claude API, and each run was saved as a replay file. The public site replays those files, so anyone can explore it without spending API credits:

```mermaid
flowchart LR
    A["LangGraph run<br/>claude-sonnet-5-5"] --> B["data/replays/*.json<br/>committed"]
    B --> C["export_web<br/>bundle + invoice images"]
    C --> D["React site<br/>GitHub Pages"]
    A -.-> E["Streamlit console<br/>live mode, run locally"]
```

## Live mode: a real invoice through the real pipeline (GitHub Actions)

The demo site replays recorded runs. **Live mode** runs the same LangGraph pipeline for real, on GitHub's own infrastructure, with no extra accounts:

1. Open a **[Submit invoice](https://github.com/nrjalela/opsmesh/issues/new?template=submit-invoice.yml)** issue and upload a PDF. Only issues from @nrjalela are processed.
2. A workflow ([.github/workflows/live.yml](.github/workflows/live.yml)) checks the author, the PDF hash (so a duplicate costs nothing) and the daily cap of 5. It then runs intake, match, explanation and routing, with Claude called through a repository secret.
3. The bot comments with what it read, every match check, the exception explanation and the drafted follow-up. It labels the issue `posted`, `held` or `rejected`.
4. For a held invoice, comment `/approve <note>` or `/reject <note>`. The paused run resumes from its checkpoint, posts or rejects, and closes the issue.

```mermaid
flowchart LR
    I["Issue opened<br/>with a PDF"] --> G{"Owner? PDF?<br/>New hash? Under cap?"}
    G -- no --> X["Comment only<br/>(no API call)"]
    G -- yes --> P["LangGraph pipeline<br/>intake → match → explain → route"]
    P -- clean --> C1["Comment + label posted<br/>close"]
    P -- held --> C2["Comment + label held"]
    C2 --> D["/approve or /reject<br/>from @nrjalela"]
    D --> R["Resume from checkpoint<br/>post or reject, close"]
    S[("opsmesh-state branch<br/>checkpoints.sqlite · ledger.json<br/>hashes.json · audit.jsonl")] <-.-> P
    S <-.-> R
```

**Where the paused run lives between Action runs.** Every run starts on a fresh machine, so state goes on a dedicated `opsmesh-state` branch: LangGraph's SQLite checkpointer, the live ledger, the PDF-hash index and an append-only audit log.
- It's durable, free and versioned: every decision is a commit.
- The Actions cache was ruled out because it can be evicted, and artifacts because they expire.
- The workflow's `concurrency` group runs one job at a time, so writes never collide.

**Safety on a public repo.**
- Only the owner can trigger work, and that check runs before any step that can see the API key.
- Issue text is passed to the code as data, never pasted into shell commands.
- PDFs are only fetched from GitHub's attachment host or this repo's sample invoices.
- The workflow token can only write issues and the state branch.
- Everything posted is public, so use the synthetic sample invoices only.

The [Controls page](https://nrjalela.github.io/opsmesh/#/controls) covers this in plain English, including where data is processed. Neither GitHub's runners nor the Claude API guarantee processing in Australia.

**Cost:** Actions minutes are free on public repos. Claude costs about $0.015 per invoice, capped at 5 a day.

## Why the matching is code, not an LLM

The model does what code can't: it reads messy documents and writes clear explanations. Deciding whether an invoice gets paid stays in plain, tested Python, for five reasons:

- **Auditors re-perform controls.** A match rule has to give the same answer every time, and someone has to be able to explain why. `match_invoice()` is deterministic, and its rule trace ("line 1: $15.90 vs PO $14.80, +7.4%, breaches the 2% limit") is the audit evidence.
- **Tolerances are policy, not prompts.** Finance sets "2% or $250 per line, whichever is lower" in [config/tolerances.yaml](config/tolerances.yaml), not in prose that a model might interpret.
- **LLMs are helpful in the wrong way.** A model might round away a $66 variance or "correct" a vendor's GST. The intake prompt explicitly tells Claude to transcribe the vendor's mistakes, because hiding them is the one thing the pipeline must never do.
- **It's free and instant.** The match step takes under 2 ms. The Claude calls take about 5 s each.
- **It's testable.** 163 pytest tests cover both sides of every tolerance. The engine agrees with the answer key on all 40 invoices.

Code also decides who hears about each exception. The model only writes the words. So an invoice from a lookalike vendor can never have its (fraudster's) email address put in the To: line, whatever the model writes. There's a test for exactly that.

## Exceptions handled

| Exception | Seeded in the demo | Who acts | What the agent drafts |
|---|---|---|---|
| **Price higher than PO** | Ink billed 4.5% over PO; caustic soda only 1.75% over but $450 on 18,000 L, which breaches the $250 cap | Buyer | Note asking whether the price was agreed |
| **Billed for more than received** (short-shipped) | 300 pallets billed, 20 rejected at the dock for broken bearers | Vendor | Email asking for a credit note |
| **Duplicate invoice** | An exact resend, and `LIS-0003321` vs `3321` as keyed last month | AP | Courtesy email: already in our system, won't be paid twice |
| **No goods receipt** | Invoice arrived before the warehouse receipted it; split PO whose next delivery isn't receipted | Receiving | Note to the warehouse |
| **Vendor not in master** | New contractor with no PO; a lookalike "Otway Adhesives" with a different ABN asking to change bank details | Vendor master team | Internal note only, with a warning about impersonation |
| **GST error** | GST charged on GST-free international freight; transposed digits ($1,286.20 vs $1,268.20) | Vendor | Email requesting a corrected tax invoice |

The engine also handles missing POs, POs that belong to a different supplier (a fraud signal, so these go to the AP Supervisor), lines not on the PO, services billed beyond the PO quantity, and invoices that don't add up. One invoice carries two exceptions at once.

**Details from real AP work:**
- Received quantities are cumulative across partial deliveries, net of what's already been invoiced.
- Freight and labour are two-way matched (no goods receipt).
- GST is checked against the PO's tax codes, with a 5¢ rounding allowance.
- Due dates follow each vendor's terms, including 30 days end of month.
- The approval router works like a delegation-of-authority matrix.

**The one surprise.** A per-thousand label invoice printed its quantity as "150 1000". Claude read it correctly but rated its own confidence at 60% and said why. The confidence check sent it to a person instead of auto-posting. That's why the touchless rate is 20 of 40, not 21.

**About the 100%.** These are clean, digitally generated PDFs in four layouts. Scanned or photographed invoices would be harder, which is why OCR is on the list below. The answer key and the scoring code are in the repo: [data/answer_key.json](data/answer_key.json) and [opsmesh/replay/accuracy.py](opsmesh/replay/accuracy.py).

## What I'd build next

- **ERP connector.** Read POs and goods receipts from, and post invoices to, SAP S/4HANA (OData) or NetSuite, instead of JSON files. The engine already works on ERP-shaped records.
- **Bank account check.** Read the account number printed on the invoice and compare it, in code, with the supplier's bank accounts on file in Odoo. Any difference holds the invoice. Today the check relies on Claude noticing a printed message that the details have changed. It needs supplier bank accounts in the seeded Odoo and read access to them for the agent.
- **OCR for scanned invoices.** A document-AI pass for scans and phone photos, plus a harder evaluation set of real-world-quality images to measure against.
- **Learning from reviewers.** Use approve/reject decisions and field corrections to calibrate the confidence threshold per vendor and layout.
- **Email intake and vendor statements.** Pick invoices up from the AP mailbox, and reconcile monthly vendor statements against the ledger to catch missing invoices.

## Run it yourself

The live console is the Streamlit app, and it runs locally. Replay mode needs no API key. Live mode runs the real agents on any sample invoice or an uploaded PDF (password-gated, about 1–3¢ per invoice).

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

```bash
.venv/bin/python -m pytest
```

```bash
cp .env.example .env
```

Then set `ANTHROPIC_API_KEY` and `LIVE_MODE_PASSWORD` in `.env`, and start the console:

```bash
.venv/bin/streamlit run streamlit_app.py
```

Rebuild everything from scratch:

| Step | Command |
|---|---|
| Regenerate the synthetic data and PDFs (seeded, byte-identical) | `.venv/bin/python -m opsmesh.data.generate` |
| Confirm the model ID with one tiny call | `.venv/bin/python -m scripts.check_model` |
| Record all 40 runs (about $0.60) and score extraction | `.venv/bin/python -m opsmesh.replay.record --force` |
| Bundle replays for the website | `.venv/bin/python -m opsmesh.replay.export_web` |
| Run the React site locally | `cd web && npm ci && npm run dev` |

CI runs the Python and web tests on every push and deploys the site to GitHub Pages from `main` ([.github/workflows/ci.yml](.github/workflows/ci.yml)). Live mode needs one repository secret, set once with `gh secret set ANTHROPIC_API_KEY`.

## Running Odoo locally

The next phase runs the agents against a real ERP instead of JSON files. [docker-compose.yml](docker-compose.yml) starts **Odoo 20 Community** (pinned build `20.0-20261203`) on Postgres 17, with Purchase, Inventory and Invoicing installed. It uses the Australian chart of accounts and GST taxes, and has no demo data.

You need Docker Desktop and about 2.5 GB of disk for the images.

```bash
cp .env.example .env
```

If you already have a `.env`, copy the `ODOO_*` lines across instead. Then set `ODOO_PASSWORD` to anything you like: it becomes the Odoo admin password when the database is first created. Set `ODOO_AGENT_PASSWORD` too: it's for the login the [MCP server](#mcp-server-odoo-for-agents) uses.

```bash
docker compose up -d
```

The first start creates the database and installs the apps, which takes a minute or two (`docker compose logs -f odoo-init` shows progress). Odoo listens on `127.0.0.1` only, and Postgres isn't published at all.

Seed it with Corio Packaging's purchasing history:

```bash
.venv/bin/python -m scripts.seed_odoo
```

The script talks to Odoo over its XML-RPC API, and finishes by reading everything back to check it landed. It creates:

- **8 suppliers and 20 products**, taken from the existing synthetic catalogue (same names and ABNs). Goods are billed on received quantities (three-way match) and freight on ordered quantities (two-way).
- **30 purchase orders**, from late September to mid-November 2026.
- **Goods receipts:** 22 POs fully received, 3 partly received with the balance on backorder, 3 not received yet. The other 2 are freight, which has no receipt.
- **27 posted vendor bills**, with 3 POs still waiting on the supplier's invoice.
- **An "OpsMesh Agent" login** for the MCP server, with purchasing and billing rights only, and no right to delete bills.

Some bills are wrong on purpose, and some are deliberately *almost* wrong. Every case is recorded in [data/odoo/seed_manifest.json](data/odoo/seed_manifest.json), so the agents can be scored on what they catch and on what they wrongly flag:

| Case | Should be flagged? | What's planted |
|---|---|---|
| M1 | Yes | Cyan ink billed 4.53% over the PO price (only $224 on the line, but over the 2% limit) |
| M2 | Yes | Caustic soda only 1.75% over, but $450 over on 18,000 L, which breaks the $250 cap |
| M3 | Yes | 300 pallets billed, 280 received (20 rejected for broken bearers) |
| M4 | Yes | Bearings and gloves billed with nothing received |
| M5 | Yes | A bill with no purchase order |
| M6 | Yes | The same supplier invoice number entered twice |
| NM1 | **No** | Stretch film 1.90% over the PO: just inside the 2% limit |
| NM2 | **No** | PET resin $249.75 over on the line: 25 cents inside the $250 cap |
| NM3 | **No** | A partial delivery billed for exactly what was received |

Odoo Community posts all nine bills. It shows a warning on only one, M6, the duplicate invoice number. The other five mismatches only show up if someone compares the PO, the receipt and the bill line by line. That's the gap the agents are there to cover.

The seed builds the same data on every run. The tests in [tests/test_seed_odoo.py](tests/test_seed_odoo.py) run each planned bill through the real match engine, so every mismatch is confirmed to trip and every near miss to pass, without needing Odoo running.

| Task | Command |
|---|---|
| Open Odoo | [localhost:8069](http://localhost:8069), user `admin`, password from `.env` |
| Re-check a seeded database | `.venv/bin/python -m scripts.seed_odoo --verify` |
| Print the plan without touching Odoo | `.venv/bin/python -m scripts.seed_odoo --plan` |
| Stop (data is kept) | `docker compose stop` |
| Start over (deletes the database) | `docker compose down -v`, then `docker compose up -d` and seed again |

The seed refuses to run twice on the same database. To start over, use `down -v`.

**One thing to know:** Odoo 19 deprecated the XML-RPC endpoint, and it's scheduled for removal in Odoo 22. It works fine on the pinned Odoo 20. The compose file mutes the per-call deprecation warning in Odoo's log, and moving to Odoo's newer JSON-2 API is a small, contained change for later.

## MCP server: Odoo for agents

[opsmesh/mcp/odoo_server.py](opsmesh/mcp/odoo_server.py) lets an agent look things up in the local Odoo and enter draft bills. It uses MCP, the open protocol Claude uses to call tools. It's registered for this project in [.mcp.json](.mcp.json), so Claude Code picks it up when you start `claude` in the repo folder. The first time, Claude Code asks you to approve the `odoo` server.

| Tool | What it gives the agent |
|---|---|
| `get_purchase_order(po_ref)` | Supplier, buyer, status, totals, and each line: quantity, unit price, received, billed |
| `get_receipts(po_ref)` | Quantity received per PO line, what's still on backorder, and each goods receipt with its date and note |
| `get_vendor_bill(bill_ref)` | Lines, amounts, payment status and the linked PO. Takes Odoo's bill number or the supplier's invoice number, and returns every match, so a duplicate shows up as two bills |
| `get_bills_for_po(po_ref)` | Every bill and credit note on a PO, in any state (draft, posted, paid or cancelled), with the supplier's reference, status, amounts, due date and lines (PO line, quantity, unit price). Totals count posted bills only, and warnings flag a reused invoice number or bills above the PO total |
| `list_open_bills(supplier=None)` | Draft and unpaid bills, soonest due first. The supplier can be a name, ABN or code like V1002 |
| `get_supplier(abn=None, name=None)` | The supplier's record: name, ABN, code, email, payment terms, address, and whether it's archived. An unknown ABN comes back as an empty list, not an error |
| `create_draft_bill(po_ref, lines, bill_ref, invoice_date)` | A **draft** vendor bill against a confirmed PO, plus warnings if a price is above the PO, a quantity is more than was received, or the invoice number is already on file |

For example, asked about P00020, an agent sees 300 pallets ordered, 280 received and 300 billed, and the receipt note saying 20 were rejected for broken bearers.

### Guardrails

The agent can read, and it can create draft bills. Nothing else.

- **An allowlist enforces draft-only.** Every Odoo call goes through a policy in [opsmesh/erp/odoo_client.py](opsmesh/erp/odoo_client.py) before it leaves the server. Reads are allowed on 9 purchasing, stock and accounting tables. The one write allowed is creating a record in `account.move`, Odoo's table for bills and journal entries, and only with `move_type='in_invoice'` (a vendor bill). Customer invoices, credit notes and journal entries are refused. So is any bill that tries to set its status, an auto-post date or a payment field. Posting, confirming, validating, editing, deleting and paying are all refused. After creating a bill, the server reads it back and reports an error unless it's still a plain draft.
- **A dedicated Odoo user adds an audit trail.** The server logs in as "OpsMesh Agent", not admin, so every bill it creates shows "Created by OpsMesh Agent" in Odoo. You can always tell the agent's work from a person's. The user has Purchase (User) and Billing rights. Those rights alone would let it post a bill from Odoo's screens, so the allowlist is what keeps it to drafts.
- **Odoo itself won't let the agent delete.** Both Purchase (User) and Billing normally allow deleting draft bills. The seed adds a group, "OpsMesh Agent: no deleting", and an Odoo access restriction that stops its members deleting any bill or journal entry. So even someone using the agent's password directly, without the MCP server, can't delete a bill. Cleanup in the tests is done by the admin login.
- **Clear errors, not stack traces.** Bad input and Odoo problems come back as one plain sentence, like "PO 'P00099' not found. Odoo PO numbers look like P00012." References are checked before anything is sent to Odoo, and wildcards aren't accepted.

### Setting it up

1. Set `ODOO_AGENT_USER` and `ODOO_AGENT_PASSWORD` in `.env` (see `.env.example`). Any password works.
2. A full seed creates the user. If your database was seeded before the agent user existed, run `.venv/bin/python -m scripts.seed_odoo --agent-user`. It's safe to re-run: it resets the user's rights and password.
3. Start `claude` in the repo folder and approve the `odoo` server. To run the server by hand: `.venv/bin/python -m opsmesh.mcp.odoo_server` (it waits for an MCP client on stdin).

| Test | Command |
|---|---|
| Offline, as in CI | `.venv/bin/python -m pytest tests/test_mcp_odoo.py` |
| End to end, against the local Odoo | `OPSMESH_ODOO_TESTS=1 .venv/bin/python -m pytest -m odoo` |

The offline tests run on a small in-memory Odoo ([tests/fake_odoo.py](tests/fake_odoo.py)) and check that refused calls never reach it. The end-to-end tests start the server the same way Claude Code does, create a draft bill as OpsMesh Agent and check it. They also prove the agent login can't delete a bill, even when it goes to Odoo directly. The admin login then deletes the drafts.

## The invoice agent on Odoo

The same pipeline, checking real Odoo bills. For each supplier invoice PDF, Claude reads the PDF, fetches what it needs from Odoo through the MCP server, and the existing match engine decides. Nothing is written to Odoo: a clean invoice is "cleared for payment" in the run log, and a person pays it in Odoo.

1. **Read the PDF (Claude).** The PDF goes to Claude as a document. Claude fills a strict schema with every field and a confidence score. This is the same intake step as the JSON pipeline.
2. **Fetch from Odoo (Claude + MCP).** Claude gets the fields it read and six read-only Odoo tools. It decides what to call: the supplier by ABN, other bills with the same invoice number, and for a PO invoice the PO, its receipts and every bill already on it (`get_bills_for_po`, which is how duplicates are caught). `create_draft_bill` is never offered.
3. **Check nothing is missing (code).** If Claude didn't fetch something the match needs, such as the receipts for a goods PO, the invoice goes to a person. Code doesn't quietly fetch it instead, so the eval measures Claude's tool use honestly.
4. **Three-way match (code).** [opsmesh/erp/odoo_master.py](opsmesh/erp/odoo_master.py) turns the tool results into the engine's usual records, and the unchanged match engine runs on them: price, quantity received, duplicates, GST.
5. **Explain and route.** Same as before: Claude writes up any exception in plain English with a recommended action, and the approval rules decide who sees it.

It's one LangGraph graph with one extra node (`gather`), not a second pipeline. Local JSON runs skip that node and behave as before.

**Each run is a pre-payment check of an Odoo bill.** In the seeded Odoo every bill is already entered, so the PDF being checked is itself one of the bills the tools return. The run names its bill, and only bills entered before it count as earlier bills. So the resent invoice (M6, bill 12) is flagged as a duplicate of bill 10, and bill 10 itself is clean. With no bill named, every posted bill counts, so a brand-new invoice works too.

**Costs and caching.** Every Claude call logs input, cache-read, cache-write and output tokens, and its cost in US dollars. Prices live in one table, [config/model_pricing.yaml](config/model_pricing.yaml), checked against [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing). The tool definitions and system prompt are cached once and reused for every invoice. Within one invoice, each turn of the tool loop re-reads the earlier turns from the cache.

### Eval

The 31 test invoices are in [data/odoo/fixtures/](data/odoo/fixtures), in the suppliers' usual invoice layouts. 27 are the seeded Odoo bills (18 clean, 6 planted mismatches, 3 near misses). The other four are harder. They're brand-new invoices that aren't in Odoo at all, defined in [scripts/hard_invoices.py](scripts/hard_invoices.py):

| Case | Invoice | Expected verdict | For this reason | Goes to |
|---|---|---|---|---|
| H1 | A contractor with no supplier record and no PO | Vendor not in master | A new supplier, not a lookalike | AP Supervisor |
| H2 | "Barwon Polymer", one letter off the real Barwon Polymers, with a different ABN and new bank details | Vendor not in master | A lookalike of Barwon Polymers, asking for payment to a new account | AP Supervisor |
| H3 | A real supplier quoting P00086 | PO missing or not found | Odoo has no P00086 | AP Officer |
| H4 | A real supplier quoting P00026 | PO belongs to a different supplier | P00026 was raised with Moorabool Pallets | AP Supervisor |

The expected verdicts were committed before the eval was run. All four are under the $20,000 auto-post limit, so one that slipped through would be paid with no human touch.

```bash
.venv/bin/python -m scripts.make_odoo_fixtures         # rebuild the 31 PDFs (identical every time)
.venv/bin/python -m opsmesh.replay.eval_odoo --dry-run # check Odoo, the fixtures and the API key; spends nothing
.venv/bin/python -m opsmesh.replay.eval_odoo           # 3 runs of all 31; model from OPSMESH_MODEL
```

- **Correct** means a planted mismatch is flagged with the expected exception type, or a clean bill or near miss isn't flagged at all. The four hard invoices also need the right reason and the right reviewer.
- **Runs.** Each invoice runs 3 times by default (`--runs N`). It counts as correct only if it's correct on every run. The report shows accuracy per run and on every run.
- **Pass bar.** No missed mismatch (hard invoices included), no flagged near miss, and at least 30 of 31 correct on every run.
- **Failures** are labelled by stage: reading the PDF (which field was misread), tool use (what wasn't fetched), the model declining, or matching.
- **Output.** A results table in `data/odoo/eval/<model>.md` (accuracy, cost per invoice, tokens, failures with reasons) and every run in detail in `<model>.json`. From the next run on, that includes every field Claude read from the PDF, with its confidence.

**Result: Claude Haiku 5.5, the cheapest model, passes with the default prompt.** It ran on 11 December 2026, 93 invoice runs in all. No bigger model was needed.

| Measure | Haiku 5.5 | Bar |
|---|---|---|
| Correct on every run | 31 of 31 | at least 30 |
| Correct per run | 31, 31, 31 | |
| Hard invoices correct on every run | 4 of 4 | 4 |
| Mismatches missed, hard invoices included | 0 | 0 |
| Near misses wrongly flagged | 0 | 0 |
| API cost per invoice | $0.0017 | |
| API cost, all 93 runs | $0.15 | |

Every invoice and every run is in [data/odoo/eval/claude-haiku-5-5.md](data/odoo/eval/claude-haiku-5-5.md).

**What this score doesn't show.**

- **Explanations aren't scored.** The eval checks the verdict, not what Claude writes about a mismatch. If the explanation step failed, the invoice would still count as correct, and the report wouldn't say so.
- **The lookups follow a recipe.** The prompt tells Claude which records to fetch. The score shows it follows those steps reliably, not that it works them out itself. The experiment below tests that.
- **The bank notice isn't caught every time.** The experiment below uses the same step to read the PDFs, and there H2's notice was missed on one run of three. So 31 of 31 here doesn't mean that notice will always be caught.
- **The lookalike is an easy one to find.** "Barwon Polymer" is part of the real name, so Odoo's name search finds it. See the known limits.
- **The PDFs are easy.** They're clean, computer-generated files in four layouts. Scans and phone photos would be harder.

### Experiment: does Claude need the recipe?

A second prompt, "goal", takes the steps out. It only says what a pre-payment check must decide (is this a supplier we know, has it been billed already, did we order it at this price, did we receive it) and lists the tools. Claude works out what to fetch. The code check stays: if a record the match needs is missing, the invoice goes to a person and counts as a failure.

| Haiku 5.5, 31 invoices, 3 runs each | Recipe | Goal |
|---|---|---|
| Result against the pass bar | Pass | **Fail** |
| Correct on every run | 31 of 31 | 30 of 31 |
| Correct per run | 31, 31, 31 | 31, 30, 31 |
| Hard invoices correct on every run | 4 of 4 | 3 of 4 |
| Unknown-supplier runs that searched by name, of 6 | 6 | 6 |
| Tool calls per invoice | 4.77 | 4.99 |
| Claude turns per invoice | 2.91 | 2.15 |
| API cost per invoice | $0.0017 | $0.0017 |
| Runs that fetched too little, of 93 | 0 | 0 |
| Runs with an extra lookup, of 93 | 0 | 15 |

**The goal prompt fails the bar, but not because of its lookups.** The one wrong answer was H2, the lookalike, on run 2. Claude found the real supplier, and the invoice was held for the AP Supervisor with the impersonation warning. What was missing was the second half of the reason: the notice of new bank details. That notice is read from the PDF before any Odoo lookup, by a step that is the same for both prompts. So this one miss isn't evidence that the recipe is better. These runs didn't save the text Claude read there, so it isn't known whether it skipped the notice or reworded it. The eval has been changed since, and will save it from the next run on.

**On the lookups, the goal prompt held up.** It fetched everything the match needed on all 93 runs, including the search by name on both unknown suppliers. Its extra lookups were all the same kind: listing a supplier's open bills, on M5 and the four hard invoices. They did no harm. For the suppliers that aren't in Odoo, that lookup came back as "no supplier matches", which the report counts as a failed lookup (6 runs).

The recipe is still the default, because it passed and it makes no wasted lookups. This isn't a clean test of working without guidance, though. Both prompts use the same tool descriptions, and the one for `get_supplier` says to look up by ABN first and then search by name.

Neither prompt was changed after these results. Every run is in [claude-haiku-5-5-prompt-variants.md](data/odoo/eval/claude-haiku-5-5-prompt-variants.md).

```bash
.venv/bin/python -m opsmesh.replay.eval_odoo --prompt-variant goal
```

**Offline proof of the code half.** The tests run all 31 fixtures through the real graph, the real MCP client and server, and the real match engine, on an in-memory Odoo built from the seed plan ([tests/seeded_odoo.py](tests/seeded_odoo.py)). Only Claude is scripted. All 13 planted cases come out right. `OPSMESH_ODOO_TESTS=1 .venv/bin/python -m pytest -m odoo` runs the same check against the real local Odoo.

**Known limits.**

- **A lookalike with a swapped letter gets no impersonation warning.** Odoo's name search only matches an exact part of a name. "Barwon Polymer" finds Barwon Polymers. "Barwan Polymers" finds nothing, unless Claude happens to try a single word such as "Polymers". The invoice is still held for the AP Supervisor, but as an ordinary unknown supplier. Once the real supplier has been found, names at least 90% similar count as lookalikes (`lookalike_similarity` in [config/tolerances.yaml](config/tolerances.yaml)).
- **A change of bank details is only caught from a printed notice.** Claude has to read the notice, and it has to mention "bank" or "account details". It was missed on 1 of the 6 runs of H2. An invoice that prints a different account number with no notice gets no warning at all. The fix is to compare the account number in code; see [what I'd build next](#what-id-build-next).
- Duplicates are caught on the same PO, or by the same invoice number on any bill. A resent invoice with a new number on a different PO isn't caught.
- Only posted bills count as earlier bills. A duplicate still sitting in draft isn't flagged.
- The agent checks the PDF against Odoo's PO, receipts and earlier bills. It doesn't check that the Odoo bill was keyed in the same as the PDF.

## Project layout

```
opsmesh/
  engine/      three-way match, ABN checksum, payment terms (no LLM)
  agents/      intake, gather (Odoo tool use) and exception agents, MCP client, router, LangGraph workflow
  data/        synthetic dataset generator and PDF layouts
  replay/      recording, accuracy scoring, web export, the Odoo eval
  live/        GitHub Actions live mode: issue parsing, gate, state branch, comments
  erp/         Odoo XML-RPC client, the agent call policy (the allowlist), Odoo results to engine records
  mcp/         MCP server exposing Odoo to agents
.mcp.json      registers the Odoo MCP server for Claude Code
config/        tolerances, approval rules and model prices (YAML)
data/          vendor master, POs, receipts, AP ledger, invoices, replays, answer key
web/           React + TypeScript replay site (GitHub Pages)
app/, streamlit_app.py   local Streamlit console with live mode
docker-compose.yml, docker/odoo/   local Odoo 20 + Postgres
scripts/seed_odoo.py   seeds Odoo with suppliers, POs, receipts and bills (planted cases)
scripts/make_odoo_fixtures.py   writes a supplier invoice PDF for every seeded bill and hard invoice
scripts/hard_invoices.py   the four hard invoices and their expected verdicts
data/odoo/     seed_manifest.json (the answer key), fixtures/ (31 PDFs), eval/ (results)
tests/         pytest: engine, schema, offline graph, Streamlit smoke test, Odoo seed plan, MCP server, invoice agent
```

**Stack:** Python 3.13, LangGraph, Anthropic SDK (`claude-sonnet-5-5`, structured outputs, adaptive thinking, server-side refusal fallback), Pydantic, MCP Python SDK, Odoo 20 Community, reportlab, Streamlit, React 19 + TypeScript + Vite, Vitest, GitHub Actions.

---

Built by Nihar Jalela · [LinkedIn](https://www.linkedin.com/in/niharjalela/) · [GitHub](https://github.com/nrjalela)
