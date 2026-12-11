# Invoice agent eval: claude-haiku-5-5

Run on 2026-12-11 against the local Odoo: 31 supplier invoice PDFs, 3 runs each. Each run is a pre-payment check: Claude reads the PDF, fetches the supplier, PO, receipts and earlier bills through the Odoo MCP server, and the deterministic three-way match decides. The answer key is data/odoo/seed_manifest.json.

## Result: PASS

| Measure | Result | Bar |
|---|---|---|
| Correct on every run | 31 of 31 | at least 30 |
| Mismatches missed, hard invoices included (any run) | 0 | 0 |
| Near misses flagged (any run) | 0 | 0 |
| Hard invoices correct on every run | 4 of 4 | 4 |
| Correct per run | 31, 31, 31 of 31 | |
| Exactly the expected exception, per run | 31, 31, 31 of 31 | |
| Same verdict on every run | 31 of 31 | |
| Cost per invoice (mean of all runs) | $0.0017 | |
| Total cost, all runs | $0.15 | |

## Tokens per invoice (mean)

| Input (not cached) | Cache read | Cache write | Output | Share of prompt read from cache |
|---|---|---|---|---|
| 2,302 | 11,773 | 1,393 | 2,282 | 76% |

Prices per million tokens: input $0.1, output $0.5, cache write $0.125, cache read $0.01 (config/model_pricing.yaml, checked 2026-12-09 against https://platform.claude.com/docs/en/about-claude/pricing).

## Every invoice

| Invoice | Case | Expected | Run 1 | Run 2 | Run 3 | Cost per run |
|---|---|---|---|---|---|---|
| ODOO-001 MP-6705 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0017 |
| ODOO-002 CBF-8684 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0017 |
| ODOO-003 INV-003779 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-004 HCC/03063 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0016 |
| ODOO-005 BP-07536 | NM2 | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0014 |
| ODOO-006 BIC-08600 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-007 BP-07544 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0013 |
| ODOO-008 NSF007750 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-009 HCC/03069 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0014 |
| ODOO-010 INV-003789 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0017 |
| ODOO-011 HCC/03086 | M2 | price higher than po | ✓ price higher than po | ✓ price higher than po | ✓ price higher than po | $0.0020 |
| ODOO-012 INV-003789 | M6 | duplicate invoice | ✓ duplicate invoice | ✓ duplicate invoice | ✓ duplicate invoice | $0.0021 |
| ODOO-013 BIC-08622 | M1 | price higher than po | ✓ price higher than po | ✓ price higher than po | ✓ price higher than po | $0.0020 |
| ODOO-014 LIS-0008429 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0013 |
| ODOO-015 NSF007769 | NM1 | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-016 BIC-08649 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-017 MP-6736 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0016 |
| ODOO-018 CBF-8717 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0014 |
| ODOO-019 BP-07577 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0017 |
| ODOO-020 NSF007791 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-021 LIS-0008433 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0016 |
| ODOO-022 LIS-0008440 | M5 | po missing or not found | ✓ po missing or not found | ✓ po missing or not found | ✓ po missing or not found | $0.0017 |
| ODOO-023 MP-6776 | M3 | billed for more than we received | ✓ billed for more than we received | ✓ billed for more than we received | ✓ billed for more than we received | $0.0021 |
| ODOO-024 INV-003808 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0016 |
| ODOO-025 INV-003817 | NM3 | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0015 |
| ODOO-026 LIS-0008446 | M4 | no goods receipt yet | ✓ no goods receipt yet | ✓ no goods receipt yet | ✓ no goods receipt yet | $0.0023 |
| ODOO-027 HCC/03094 | clean | not flagged | ✓ not flagged | ✓ not flagged | ✓ not flagged | $0.0014 |
| HARD-01 GPM-0167 | H1 | vendor not in master | ✓ vendor not in master | ✓ vendor not in master | ✓ vendor not in master | $0.0021 |
| HARD-02 BP-07612 | H2 | vendor not in master | ✓ vendor not in master | ✓ vendor not in master | ✓ vendor not in master | $0.0018 |
| HARD-03 NSF007824 | H3 | po missing or not found | ✓ po missing or not found | ✓ po missing or not found | ✓ po missing or not found | $0.0016 |
| HARD-04 NSF007839 | H4 | po belongs to a different supplier | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier | $0.0019 |

## Failures

None.
