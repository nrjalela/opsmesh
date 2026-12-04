# Procure-to-pay flow

How an invoice moves through Corio Packaging's procure-to-pay process, and which steps are the Claude agent, plain code, or a person. The flow follows the LangGraph workflow in [opsmesh/agents/graph.py](../opsmesh/agents/graph.py) and the rules in [config/approval_rules.yaml](../config/approval_rules.yaml) and [config/tolerances.yaml](../config/tolerances.yaml).

```mermaid
flowchart TD
    subgraph ERP["In the ERP"]
        NEED["Need for goods or services"]:::erp --> PO["Buyer raises the PO<br/>approved in the ERP"]:::erp
        PO --> GR["Warehouse posts the goods receipt<br/>goods only: freight and labour have none"]:::erp
    end

    PO -. "order sent" .-> SUP["Supplier sends an invoice PDF"]:::erp

    subgraph PIPE["OpsMesh pipeline"]
        IN["Intake agent<br/>Claude reads the PDF into a schema<br/>with a confidence score per field"]:::agent
        VA["Validate<br/>ABN checksum, arithmetic,<br/>every field at least 80% confident"]:::code
        MA["Three-way match<br/>PO vs goods receipt vs invoice<br/>price within 2% and $250 per line"]:::code
        EX["Exception agent<br/>Claude explains the problem and drafts<br/>the email or note; code picks the recipient"]:::agent
        RO{"Approval router<br/>amount, exceptions, confidence"}:::code
        IN --> VA --> MA
        MA -- "exceptions" --> EX --> RO
        MA -- "clean" --> RO
    end

    SUP --> IN
    PO -. "price, quantity, tax codes" .-> MA
    GR -. "quantity received" .-> MA

    subgraph PEOPLE["People"]
        HR{{"Human approval<br/>run pauses (LangGraph interrupt)<br/>approve or reject, with a note"}}:::human
        SEND["Reviewer sends the drafted follow-up<br/>never sent automatically"]:::human
    end

    RO -- "clean, at most $20,000,<br/>confident read" --> POST["Post to the AP ledger<br/>due date from payment terms"]:::code
    RO -- "anything else" --> HR
    HR -- "approve" --> POST
    HR -- "reject" --> REJ["Rejected: not posted"]:::code
    EX -.-> SEND
    POST --> PAY["Payment run on the due date<br/>in the ERP"]:::erp

    classDef agent fill:#ede4f7,stroke:#6b3fa0,color:#2a1640,stroke-width:2px
    classDef code fill:#e3eef8,stroke:#2f6690,color:#10263a
    classDef human fill:#fde8cf,stroke:#b4651b,color:#3d2300,stroke-width:2px
    classDef erp fill:#eeeeea,stroke:#8a8a80,color:#2b2b28
```

**Key:** purple = Claude agent · blue = plain, tested code · orange = a person · grey = in the ERP, outside OpsMesh today.

The agent never decides whether an invoice gets paid. It reads the document and writes words. The match, the routing, the recipient of every draft and the posting are all code. A person makes the call on everything the rules don't clear.

## Steps

| Step | Who | What happens | Where |
|---|---|---|---|
| Raise PO | Buyer | The PO is raised and approved in the ERP before anything is bought | ERP |
| Goods receipt | Warehouse | The quantity received is posted per PO line. Partial deliveries add up over time | ERP |
| Intake | **Agent** | Claude turns the PDF into a validated Pydantic schema with a confidence score on every field. It's told to copy the vendor's mistakes as printed, not fix them | [intake.py](../opsmesh/agents/intake.py) |
| Validate | Code | ABN checksum, line and total arithmetic, and the 80% field-confidence threshold | [graph.py](../opsmesh/agents/graph.py) `validate_node` |
| Three-way match | Code | Arithmetic, vendor, duplicate, PO, then per line: price vs PO, quantity vs received (goods) or ordered (services), then GST | [matching.py](../opsmesh/engine/matching.py) |
| Explain | **Agent** | Runs only when there are exceptions. It explains each one in plain English and drafts one email or note per recipient. Code has already chosen the recipients | [exceptions.py](../opsmesh/agents/exceptions.py) |
| Route | Code | Delegation-of-authority rules (see the table below). The run either posts or pauses | [router.py](../opsmesh/agents/router.py) |
| Approve or reject | **Person** | The run pauses at a LangGraph `interrupt` and resumes with the decision and a note. That's the Approve/Reject form in the local console, or `/approve` and `/reject` comments in [live mode](../README.md#live-mode-a-real-invoice-through-the-real-pipeline-github-actions) | [ui.py](../app/ui.py), [live/](../opsmesh/live/) |
| Post | Code | Gets a document number and a due date from the vendor's terms (NET14, NET30, or 30 days end of month) | [graph.py](../opsmesh/agents/graph.py) `finalise` |
| Pay | ERP | The payment run picks the invoice up on its due date | ERP |

## Who approves what

From [config/approval_rules.yaml](../config/approval_rules.yaml). When more than one rule applies, the most senior role wins.

| Situation | Goes to | The router suggests |
|---|---|---|
| Clean match, total at most $20,000, every field read confidently | **Nobody: posts automatically** | — |
| Clean match, over $20,000 up to $100,000 | AP Supervisor | Approve |
| Clean match, over $100,000 | Finance Manager | Approve |
| Any match exception (price, short shipped, no goods receipt, GST, duplicate, PO problems, invoice doesn't add up) | AP Officer | Resolve first (duplicates: reject) |
| Vendor not in the master (new supplier or possible impersonation) | AP Supervisor | Resolve first |
| Held by an exception and over $100,000 | Finance Manager as well | Resolve first |
| A field below 80% confidence, a field that couldn't be read, or an automation error | AP Officer | Resolve first |

**In the recorded 40-invoice batch:** 20 posted with no human touch. The other 20 went to a person: 15 to an AP Officer, 4 to an AP Supervisor, 1 to the Finance Manager. Of those 20, 16 were held by exceptions, 3 were clean but over the auto-post limit, and 1 was a low-confidence read.

## Who fixes each exception

Code decides who has to act, and that decides the type of draft. Emails go to the vendor's address *on file*, never one printed on the invoice.

| Exception | Who acts | Draft |
|---|---|---|
| Price higher than PO | Buyer | Internal note: was the price agreed? If so, amend the PO; if not, AP asks for a credit note |
| Billed for more than received | Vendor | Email asking for a credit note for the shortfall |
| Duplicate invoice | AP | Courtesy email to the vendor: already in our system, won't be paid twice |
| No goods receipt yet | Receiving | Internal note: confirm whether the goods arrived and post the receipt |
| Vendor not in master | Vendor master team | Internal note. Lookalikes get an impersonation warning: don't pay, don't change bank details |
| GST doesn't add up, invoice doesn't add up | Vendor | Email asking for a corrected tax invoice |
| PO missing, line not on PO, billed more than ordered | Buyer | Internal note to fix the PO |

## Next: the same flow on Odoo

Today the match reads POs, receipts and the AP ledger from `data/master/*.json`. In the next phase, the grey ERP boxes become a real system: the local Odoo 20 (Purchase, Inventory, Invoicing) in [docker-compose.yml](../docker-compose.yml), seeded by [scripts/seed_odoo.py](../scripts/seed_odoo.py). The agents will read POs and goods receipts from Odoo and check the vendor bills there. The six planted mismatches and three near misses in [seed_manifest.json](../data/odoo/seed_manifest.json) are the answer key.
