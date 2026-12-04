# OpsMesh product brief

**One line:** a Claude agent reads supplier invoices and explains exceptions. Plain, tested code runs the three-way match and the approval rules. People approve anything risky.

All figures below come from the repo: the 40 recorded runs in [data/replays/](../data/replays/) (summary in `_summary.json`), [config/approval_rules.yaml](../config/approval_rules.yaml) and [config/tolerances.yaml](../config/tolerances.yaml). The company, Corio Packaging, and all its data are synthetic.

## Users

| Who | What they need from OpsMesh |
|---|---|
| **AP Officer** (primary user) | Clean invoices posted without keying, and a short queue of held invoices. Each one explains what's wrong, shows the rule trace, and comes with a drafted follow-up. |
| **AP Supervisor** | To sign off clean invoices from $20k to $100k, and anything from a vendor that isn't in the master. |
| **Finance Manager** | To sign off invoices over $100k, held or clean. |
| **Buyers, Receiving, Vendor master team** | A clear note when an exception is theirs to fix: price not agreed, goods not receipted, unknown or lookalike vendor. |
| **Suppliers** | One accurate email asking for a credit note or a corrected tax invoice, sent to the address on file. |

## Problem

A mid-sized manufacturer gets a steady stream of supplier invoices in many layouts. For each one, AP keys in the header and lines, then checks them against the PO and the goods receipt. The real work is the exceptions:

- prices above the PO
- billing for more than was received
- invoices with no goods receipt yet
- duplicates keyed under a slightly different number
- GST errors
- vendors that aren't in the master, including impersonation attempts

The rules are clear, but applying them by hand is slow and inconsistent. A model on its own can't be trusted to decide whether to pay, because it might round away a $66 variance or "fix" a vendor's GST. OpsMesh splits the work: the model reads and writes, the code decides, and a person approves.

## How it works (scope today)

The model is used in two places: **intake** (reading the PDF into a schema, with a confidence score on every field) and **exception explanation** (plain English plus a drafted email or note). Everything else is code:

- validation: ABN checksum, arithmetic, confidence threshold
- the three-way match, against the tolerances
- routing, through a delegation-of-authority matrix
- posting, with a due date from the vendor's payment terms

Anything that isn't clean, or is over $20,000, pauses for a person. Drafts are never sent automatically. The full step-by-step flow is in [p2p-flow.md](p2p-flow.md).

**Out of scope today:** raising and approving POs, goods receipting and payment runs. Those stay in the ERP. Master data currently comes from JSON in `data/master/`. A local Odoo 20 seeded with the same suppliers is ready ([README](../README.md#running-odoo-locally)), and connecting the agents to it is the next phase.

## Success metrics

| Metric | Definition | Recorded batch (40 invoices) | Target (proposed) |
|---|---|---|---|
| **% auto-matched** | Invoices whose three-way match finds no exception | **60%** (24 of 40) | The same as the share of invoices that are actually clean: never higher at the cost of missed exceptions |
| **% touchless** | Posted with no human touch: clean, at or under $20k, and every field read with high confidence | **50%** (20 of 40). The ceiling was 21: one clean invoice was held because the model rated its own confidence at 60% | Every clean invoice under the limit, minus genuine low-confidence reads |
| **Errors caught** | Exceptions the match flags that agree with the answer key | **17 exceptions on 16 invoices, 40 of 40 invoices agree.** Price 4, short shipped 4, no receipt 3, GST 2, duplicate 2, unknown vendor 2 | 100% of planted exceptions |
| **False positives** | Clean invoices wrongly flagged | 0 in the recorded batch. The Odoo seed adds 3 deliberate near misses plus 18 clean bills to measure this on the ERP ([seed_manifest.json](../data/odoo/seed_manifest.json)) | 0 of 21 on the Odoo seed. Not yet run with the agents |
| **Extraction accuracy** | Fields read from the PDF that match the answer key | **100%** (645 of 645) | 99% or better on clean PDFs. Scanned invoices still need a separate test set |
| **Machine time per invoice** | PDF received to posted (or queued), automated steps only | **5.3 s** on average for touchless invoices; **7.4 s** across all 40, including the extra Claude call to explain exceptions | Under 15 s |
| **Human minutes per invoice** | Reviewer time spent on each held invoice | **Not measured yet.** The pipeline records how long an invoice waits for a decision, not how long the person works on it. There's no manual-process baseline in the repo either | Time a manual baseline on the same 40 invoices, then track reviewer time in the inbox |
| **Cost per invoice** | Claude API spend | **$0.015** ($0.60 for the batch) | Under $0.05 |

**Value at stake in the batch:** $426,277 invoiced, of which $113,954 was held by exceptions until a person cleared it.

## Guardrails (not traded off for speed)

- Matching and routing stay deterministic and re-performable by an auditor.
- The model never chooses who receives an email. A lookalike vendor's address can't reach the To: line.
- Duplicates come with a "reject" recommendation, and held invoices over $100k always need the Finance Manager.
- Tolerances live in YAML, set by finance, not in prompts.
