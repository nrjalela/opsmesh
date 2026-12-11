# Recipe prompt or goal prompt: claude-haiku-5-5

The same 31 invoices, 3 runs each, with two prompts for the Odoo lookups. **Recipe** names the records to fetch. **Goal** only says what a pre-payment check must decide and lists the tools. Everything else is the same: the tools and their descriptions, the PDFs, the match, and the code check that sends an invoice to a person when a record the match needs wasn't fetched.

Recipe ran on 2026-12-11, goal on 2026-12-11.

| Measure | Recipe | Goal |
|---|---|---|
| Result | PASS | FAIL |
| Correct on every run | 31 of 31 | 30 of 31 |
| Correct per run | 31, 31, 31 | 31, 30, 31 |
| Mismatches missed, hard invoices included (any run) | 0 | 1 |
| Near misses flagged (any run) | 0 | 0 |
| Hard invoices correct on every run | 4 of 4 | 3 of 4 |
| Unknown-supplier runs that searched by name, of 6 | 6 | 6 |
| Tool calls per invoice (mean) | 4.77 | 4.99 |
| Claude turns per invoice (mean) | 2.91 | 2.15 |
| Cost per invoice (mean) | $0.0017 | $0.0017 |
| Total cost | $0.15 | $0.15 |
| Runs that fetched too little, of 93 | 0 | 0 |
| Runs with extra or repeated lookups, of 93 | 0 | 15 |
| Runs that skipped a record the match didn't need, of 93 | 0 | 0 |
| Runs with a failed lookup, of 93 | 0 | 6 |

## The hard invoices

Correct means the right verdict, for the right reason, sent to the right person.

| Invoice | Expected | Prompt | Run 1 | Run 2 | Run 3 |
|---|---|---|---|---|---|
| HARD-01 (H1) Geelong Precision Maintenance Pty Ltd | vendor not in master: A new supplier, not a lookalike of one on file. To AP Supervisor. | recipe | ✓ vendor not in master | ✓ vendor not in master | ✓ vendor not in master |
| HARD-01 (H1) Geelong Precision Maintenance Pty Ltd | vendor not in master: A new supplier, not a lookalike of one on file. To AP Supervisor. | goal | ✓ vendor not in master | ✓ vendor not in master | ✓ vendor not in master |
| HARD-02 (H2) Barwon Polymer Pty Ltd | vendor not in master: A lookalike of V1001, asking for payment to new bank details. To AP Supervisor. | recipe | ✓ vendor not in master | ✓ vendor not in master | ✓ vendor not in master |
| HARD-02 (H2) Barwon Polymer Pty Ltd | vendor not in master: A lookalike of V1001, asking for payment to new bank details. To AP Supervisor. | goal | ✓ vendor not in master | ✗ vendor not in master (wrong reason) | ✓ vendor not in master |
| HARD-03 (H3) Norlane Stretch Films Pty Ltd | po missing or not found: P00086 isn't in Odoo. To AP Officer. | recipe | ✓ po missing or not found | ✓ po missing or not found | ✓ po missing or not found |
| HARD-03 (H3) Norlane Stretch Films Pty Ltd | po missing or not found: P00086 isn't in Odoo. To AP Officer. | goal | ✓ po missing or not found | ✓ po missing or not found | ✓ po missing or not found |
| HARD-04 (H4) Norlane Stretch Films Pty Ltd | po belongs to a different supplier: P00026 belongs to Moorabool Pallets: possible fraud, not a typo. To AP Supervisor. | recipe | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier |
| HARD-04 (H4) Norlane Stretch Films Pty Ltd | po belongs to a different supplier: P00026 belongs to Moorabool Pallets: possible fraud, not a typo. To AP Supervisor. | goal | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier | ✓ po belongs to a different supplier |

What Claude looked up on each of them:

- HARD-01, recipe, run 1: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], get_supplier(name='Geelong Precision Maintenance') [nothing found].
- HARD-01, recipe, run 2: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], get_supplier(name='Geelong Precision Maintenance') [nothing found].
- HARD-01, recipe, run 3: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], get_supplier(name='Geelong Precision Maintenance') [nothing found].
- HARD-01, goal, run 1: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], list_open_bills(supplier='52414530399') [error], get_supplier(name='Geelong Precision Maintenance') [nothing found], get_supplier(name='Precision') [nothing found].
- HARD-01, goal, run 2: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], list_open_bills(supplier='52414530399') [error], get_supplier(name='Geelong Precision Maintenance') [nothing found], list_open_bills(supplier='Geelong Precision Maintenance Pty Ltd') [error].
- HARD-01, goal, run 3: get_supplier(abn='52414530399') [nothing found], get_vendor_bill(bill_ref='GPM-0167') [nothing found], list_open_bills(supplier='52414530399') [error], get_supplier(name='Geelong Precision Maintenance') [nothing found].
- HARD-02, recipe, run 1: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], get_supplier(name='Barwon Polymer').
- HARD-02, recipe, run 2: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], get_supplier(name='Barwon Polymer').
- HARD-02, recipe, run 3: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], get_supplier(name='Barwon Polymer').
- HARD-02, goal, run 1: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], list_open_bills(supplier='29576713454') [error], get_supplier(name='Barwon Polymer'), list_open_bills(supplier='Barwon Polymer').
- HARD-02, goal, run 2: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], list_open_bills(supplier='29576713454') [error], get_supplier(name='Barwon Polymer'), list_open_bills(supplier='Barwon Polymer'). **Wrong: missed the notice of new bank details.**
- HARD-02, goal, run 3: get_supplier(abn='29576713454') [nothing found], get_vendor_bill(bill_ref='BP-07612') [nothing found], list_open_bills(supplier='29576713454') [error], get_supplier(name='Barwon Polymer'), list_open_bills(supplier='V1001').
- HARD-03, recipe, run 1: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007824') [nothing found], get_purchase_order(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found].
- HARD-03, recipe, run 2: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007824') [nothing found], get_purchase_order(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found].
- HARD-03, recipe, run 3: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007824') [nothing found], get_purchase_order(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found].
- HARD-03, goal, run 1: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_vendor_bill(bill_ref='NSF007824') [nothing found], list_open_bills(supplier='V1006').
- HARD-03, goal, run 2: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_vendor_bill(bill_ref='NSF007824') [nothing found], list_open_bills(supplier='V1006').
- HARD-03, goal, run 3: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00086') [nothing found], get_receipts(po_ref='P00086') [nothing found], get_bills_for_po(po_ref='P00086') [nothing found], get_vendor_bill(bill_ref='NSF007824') [nothing found], list_open_bills(supplier='V1006').
- HARD-04, recipe, run 1: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007839') [nothing found], get_purchase_order(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_receipts(po_ref='P00026').
- HARD-04, recipe, run 2: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007839') [nothing found], get_purchase_order(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_receipts(po_ref='P00026').
- HARD-04, recipe, run 3: get_supplier(abn='47742356164'), get_vendor_bill(bill_ref='NSF007839') [nothing found], get_purchase_order(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_receipts(po_ref='P00026').
- HARD-04, goal, run 1: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00026'), get_receipts(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_vendor_bill(bill_ref='NSF007839') [nothing found], list_open_bills(supplier='V1006').
- HARD-04, goal, run 2: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00026'), get_receipts(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_vendor_bill(bill_ref='NSF007839') [nothing found], list_open_bills(supplier='V1006').
- HARD-04, goal, run 3: get_supplier(abn='47742356164'), get_purchase_order(po_ref='P00026'), get_receipts(po_ref='P00026'), get_bills_for_po(po_ref='P00026'), get_vendor_bill(bill_ref='NSF007839') [nothing found], list_open_bills(supplier='V1006').

## Lookups that differed: goal

- ODOO-022 (M5), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').
- ODOO-022 (M5), run 2, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').
- ODOO-022 (M5), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='18524709412').
- HARD-01 (H1), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='52414530399') [error]. Failed lookups: list_open_bills(supplier='52414530399') [error].
- HARD-01 (H1), run 2, correct. Extra or repeated lookups: list_open_bills(supplier='52414530399') [error]; list_open_bills(supplier='Geelong Precision Maintenance Pty Ltd') [error]. Failed lookups: list_open_bills(supplier='52414530399') [error]; list_open_bills(supplier='Geelong Precision Maintenance Pty Ltd') [error].
- HARD-01 (H1), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='52414530399') [error]. Failed lookups: list_open_bills(supplier='52414530399') [error].
- HARD-02 (H2), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='29576713454') [error]; list_open_bills(supplier='Barwon Polymer'). Failed lookups: list_open_bills(supplier='29576713454') [error].
- HARD-02 (H2), run 2, wrong or no verdict. Extra or repeated lookups: list_open_bills(supplier='29576713454') [error]; list_open_bills(supplier='Barwon Polymer'). Failed lookups: list_open_bills(supplier='29576713454') [error].
- HARD-02 (H2), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='29576713454') [error]; list_open_bills(supplier='V1001'). Failed lookups: list_open_bills(supplier='29576713454') [error].
- HARD-03 (H3), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').
- HARD-03 (H3), run 2, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').
- HARD-03 (H3), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').
- HARD-04 (H4), run 1, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').
- HARD-04 (H4), run 2, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').
- HARD-04 (H4), run 3, correct. Extra or repeated lookups: list_open_bills(supplier='V1006').

## Lookups that differed: recipe

None.
