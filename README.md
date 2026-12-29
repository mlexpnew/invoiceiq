# InvoiceIQ

![CI](https://github.com/mlexpnew/invoiceiq/actions/workflows/ci.yml/badge.svg?branch=main)

**Check GST purchase invoices and reconcile them with GSTR-2B before you claim ITC.**

Give it a folder of supplier PDFs and the GSTR-2B from the portal. It tells you which invoices are safe to post, which are wrong and why, which tax credit to claim now, and which suppliers to chase. The follow-up emails are already written.

![InvoiceIQ showing 24 invoices: 8 blocked, 16 ready to post, 10 with ITC claimable now](docs/issues.png)

## The problem

Every month, accounts teams and CA firms key purchase invoices into Tally, then match them by hand against GSTR-2B, the statement of what suppliers actually reported to the GST portal. Credit can only be claimed for invoices that appear there. The errors that cost money are routine and easy to miss at volume:

| What goes wrong | Cost | InvoiceIQ check |
|---|---|---|
| Supplier never filed the invoice | ITC claimed now, reversed later with interest | `missing_in_2b`, ITC on hold, email to supplier |
| Same invoice entered twice (reformatted number) | Double ITC claim | `DUPLICATE`, `POSSIBLE_DUPLICATE` |
| Wrong GSTIN, or billed to another entity | ITC not claimable | `GSTIN_INVALID` (checksum), `BUYER_MISMATCH` |
| Credit note or proforma booked as a purchase | ITC claimed on a document that gives none | `DOC_TYPE` |
| IGST on an intra-state supply (or the reverse) | Credit under the wrong head | `TAX_TYPE` |
| Arithmetic errors on the invoice | Overpaid tax | `LINE_MATH`, `TAX_MATH`, `TOTAL_MATH` |
| Old 12% / 28% slab after GST 2.0 (22 Sep 2025) | Likely wrong rate | `RATE_RETIRED` |
| Invoice older than the Section 16(4) window | Credit lapsed | `ITC_LAPSED`, `ITC_DEADLINE` |

**Who buys this:** CA firms doing monthly GST compliance for many clients, and finance teams at SMBs and D2C brands with high purchase volume.

## Try it

```bash
pip install -e ".[app]"
streamlit run app.py               # sample invoices are preloaded
```

```bash
invoiceiq data/samples --company-gstin 29AACCN4821K1Z9 \
  --gstr2b data/samples/gstr2b_oct2026.json --out review.xlsx --tally tally.xml
# 12 invoices: 9 ready to post, 3 blocked, 4 issues
# 6 matched in GSTR-2B: claim ITC now, hold the rest
# ITC at risk: Rs. 21,394.25
```

![A drafted email asking a supplier to report a missing invoice](docs/followups.png)

## System design

```mermaid
flowchart TD
    subgraph entry["Entry points"]
        UI["Streamlit demo<br/>app.py"]
        CLI["Command line<br/>cli.py"]
        API["FastAPI service<br/>api.py: keys, rate limit, size limits"]
    end

    subgraph core["Pipeline (pipeline.py), all in memory"]
        PDF["Read PDF text<br/>extract/pdf.py"]
        RULES["Find fields with rules<br/>extract/rules.py"]
        CHECK["GST checks<br/>validate.py, gstin.py, rates.py"]
        DUP["Duplicate check<br/>duplicates.py"]
        RECON["GSTR-2B reconciliation<br/>reconcile.py"]
    end

    entry -->|invoice PDFs| PDF
    PDF --> RULES
    RULES -->|"confidence 0.8 or more"| CHECK
    RULES -->|"below 0.8, if enabled"| LLM["LLM fallback<br/>extract/llm.py<br/>fills empty fields only"]
    LLM -->|"only values printed on the invoice"| CHECK
    CHECK --> DUP --> RECON
    PORTAL["GSTR-2B JSON or CSV"] --> RECON

    PDF -->|scanned or damaged| BLOCK
    CHECK -->|any error| BLOCK["Blocked<br/>never reaches Tally"]
    DUP -->|same invoice twice| BLOCK
    RECON -->|matched| CLAIM["Post, claim ITC now"]
    RECON -->|"missing, mismatched or not eligible"| HOLD["Post, hold ITC"]

    CLAIM --> TALLY["Tally XML<br/>export/tally.py"]
    HOLD -->|"tax goes to pending ledgers"| TALLY
    HOLD --> MAIL["Supplier emails<br/>followup.py"]
    BLOCK --> XLSX["Excel review workbook, every invoice<br/>export/excel.py"]
    CLAIM --> XLSX
    HOLD --> XLSX
```

Design choices that matter in finance:

| Choice | Why |
|---|---|
| Rules first, LLM only below a confidence threshold | Deterministic, free and fast for known layouts; the model is paid for only when needed |
| LLM is off by default | It sends invoice text to a provider, so the user must choose it |
| LLM fills empty fields only, with values printed on the invoice | An invented GSTIN or amount is dropped, including one planted by hidden text in a PDF |
| Every LLM-filled invoice is re-validated | A wrong total surfaces as `TOTAL_MATH` and is blocked |
| Fail closed | Anything uncertain is **blocked**, not posted |
| Posting and claiming are separate decisions | A purchase can be booked while its credit waits in `Input CGST - Pending 2B` |
| Official GSTIN check digit (mod 36) | Catches typos a format regex accepts |
| Files stay in memory | Client documents are never written to disk |

## Results

Client invoices cannot be published, so `python -m invoiceiq.evaluate` builds a synthetic benchmark: PDFs in several vendor layouts with errors injected at known places, plus a GSTR-2B with the gaps real portals show. CI runs it on every push and **fails if any score drops below 95%**.

### Known layouts (160 invoices, 5 layouts, 56 with injected errors)

| Metric | Score |
|---|---|
| Invoices with every field read correctly | 100% |
| Error detection precision / recall | 100% / 100% (11 error types) |
| Clean invoices wrongly blocked | 0 of 104 |
| GSTR-2B reconciliation accuracy | 100% (5 buckets, 160 entries) |
| Throughput | about 70 invoices/s, CPU only |

### Unseen layout: the honest number

A perfect score on layouts the reader was built for proves little. So one layout, modelled on the Tally Prime default print, is **held out**: written before the reader ever ran on it, and not tuned against.

| Metric (rules only, no LLM) | Score |
|---|---|
| Invoices with every field read correctly | 0% |
| Wrong readings flagged as low confidence | **60 of 60** |
| Invoices posted with wrong numbers | **0** (all blocked) |

The rules cannot read this layout: labels sit above their values, and line items carry no tax rate. The system knows it cannot, and posts nothing. The LLM fallback has not been scored yet; run `python -m invoiceiq.evaluate --llm groq` with a key to measure it.

### Error analysis log

| Round | Finding | Fix |
|---|---|---|
| 1 | Score 64%: `Inv #:` labels never matched, because `\b` cannot follow `#` | Label boundary changed to `(?!\w)` |
| 2 | First held-out layout ("ledger") scored 0% | Four generic wording gaps and a unit column in item rows |
| 3 | Second held-out layout (government e-invoice print) scored 0% | E-invoice labels, rates without `%`, and "Ack Date" no longer mistaken for the invoice date: now 100% and part of the known set |
| 4 | Third held-out layout (Tally Prime print) scores 0%, all blocked | Open |

## API

```bash
pip install -e ".[api]" && uvicorn invoiceiq.api:app      # or: docker build -t invoiceiq . && docker run -p 8000:8000 invoiceiq
```

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness |
| `POST /v1/invoices/check` | PDFs (+ optional GSTR-2B) in; invoices, issues, reconciliation and supplier emails as JSON |
| `POST /v1/invoices/export` | Same input; review workbook (base64) and Tally XML |

API keys via `INVOICEIQ_API_KEYS`, rate limit, 10 MB per file, 100 MB per request, 50 pages per PDF. OpenAPI docs at `/docs`. All settings are listed in [.env.example](.env.example).

## Development

```bash
uv sync --all-extras
uv run pytest
uv run ruff check .
```

CI tests Python 3.11 and 3.14 with locked dependencies, enforces 90% coverage, runs security lint rules, scans dependencies for known vulnerabilities, runs the benchmark, and builds and starts the Docker image.

## Limitations

- Text-layer PDFs only. Scanned invoices are blocked as `SCANNED_PDF`.
- Benchmark invoices are synthetic. Real vendor layouts vary more; expect the unseen-layout result until a layout is added.
- Duplicates are found within one batch. Invoices from earlier months are not remembered.
- HSN-to-rate mapping is not checked: a valid slab on the wrong product passes.
- Compensation cess is not reconciled. SEZ supplies, which carry IGST even inside one state, are blocked as `TAX_TYPE`.
- The Tally file is checked for structure and balance, but has not yet been imported into a live Tally. The ledgers it names, including the pending ones, must exist there.
- Not tax advice. A qualified accountant reviews every flagged item.

## Roadmap

Tally Prime layout · OCR for scanned invoices · score the LLM fallback · duplicate check across months · HSN rate lookup · multi-client workspace for CA firms.
