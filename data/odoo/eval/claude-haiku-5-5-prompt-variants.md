# Recipe prompt or goal prompt: claude-haiku-5-5

The same 27 invoices, 3 runs each, with two prompts for the Odoo lookups. **Recipe** names the records to fetch. **Goal** only says what a pre-payment check must decide and lists the tools. Everything else is the same: the tools and their descriptions, the PDFs, the match, and the code check that sends an invoice to a person when a record the match needs wasn't fetched.

Recipe ran on 2026-12-11, goal on 2026-12-11.

| Measure | Recipe | Goal |
|---|---|---|
| Result | PASS | PASS |
| Correct on every run | 27 of 27 | 27 of 27 |
| Correct per run | 27, 27, 27 | 27, 27, 27 |
| Planted mismatches missed (any run) | 0 | 0 |
| Near misses flagged (any run) | 0 | 0 |
| Tool calls per invoice (mean) | 4.89 | 4.93 |
| Claude turns per invoice (mean) | 2.84 | 2.00 |
| Cost per invoice (mean) | $0.0016 | $0.0016 |
| Total cost | $0.13 | $0.13 |
| Runs that fetched too little, of 81 | 0 | 0 |
| Runs with extra or repeated lookups, of 81 | 0 | 3 |
| Runs that skipped a record the match didn't need, of 81 | 0 | 0 |
| Runs with a failed lookup, of 81 | 0 | 0 |

## Lookups that differed: goal

- ODOO-022 (M5), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').
- ODOO-022 (M5), run 2, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').
- ODOO-022 (M5), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').

## Lookups that differed: recipe

None.
