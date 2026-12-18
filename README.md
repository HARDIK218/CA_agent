# Indian CA Document Chase, Deterministic Pre-Filing Validation & Maker-Checker System

Built by **OrvixFlo** for Indian Chartered Accountant (CA) firms to automate monthly compliance document chasing, encrypted PDF unlocking, multi-bill splitting, Indian financial data normalization, 5-layer deterministic `Decimal` & GST validation, and draft-only TallyPrime XML / Zoho Books syncing—backed by a React Maker-Checker review cockpit.

---

## Executive Summary (For OrvixFlo Case Study / Website)

### The Client Problem
Indian CA practices manage monthly GSTR-1, GSTR-3B, TDS, and bookkeeping compliance across dozens of SMB, corporate, and individual clients. Every month, staff spend hours on repetitive, error-prone manual work:
- Chasing clients over WhatsApp and email for bank statements, purchase invoices, sales invoices, and expense receipts—often losing track of what is still pending.
- Opening password-protected bank PDFs (locked with PAN, DOB, or customer-ID combinations), splitting bundled multi-invoice PDFs, and re-keying blurry or multi-page scans.
- Reconciling messy Indian formats (`₹ 1,25,000.50` lakh/crore grouping, `DD/MM/YYYY` dates, single `Amount` + `DR/CR` columns, reverse-chronological exports, and Overdraft/CC `Dr` negative running balances).
- Catching GST state-code errors (`CGST+SGST` vs `IGST`), rounding mismatches, duplicate invoices, and unrecognized vendor ledgers that break TallyPrime imports.

### What OrvixFlo Built
We engineered a **deterministic-first, audit-ready pre-filing automation platform** built strictly on a pure Python backend and a TypeScript React Maker-Checker UI:
- **Compliance Calendar & Polite Automated Chasing:** Automatically seeds `PENDING` checklists 15 days ahead of each client's `internal_due_date`, sends **one consolidated missing-document message** per client/period on **Day 1, Day 4, and Day 7**, respects **Mon–Sat 09:30–19:30 IST** business hours, switches automatically between WhatsApp 24-hour session messages and approved Meta Templates, and escalates unresolved items on **Day 10** (`ESCALATED`) to stop client messaging and flag for a human phone call.
- **Zero-LLM Math Guarantee:** LLMs are never permitted to add numbers, check running balances, or validate GST splits. Every calculation executes in pure Python `decimal.Decimal` across **5 deterministic validation layers**.
- **Draft-Only Accounting Integration:** The system never auto-posts finalized entries into live books. Verified entries export strictly as **Draft / Optional TallyPrime XML vouchers** (`<ISOPTIONAL>Yes</ISOPTIONAL>`) or **Zoho Books `draft` records**, with every voucher narration linked to the archived source PDF (`YYYY-MM_ClientName_DocType.pdf`).
- **Maker-Checker Cockpit:** A traffic-light React dashboard (**Green** `VERIFIED`/`SYNCED`, **Yellow** `NEEDS_REVIEW`, **Red** `ESCALATED`) where CA reviewers inspect the original PDF side-by-side with exact failing rows, fix values inline, quick-create or assign Tally ledgers, re-run deterministic math checks, and export draft XML in one click — plus an interactive **WhatsApp Inbound Demo** simulator showing real Meta Cloud API payloads and the 8-node LangGraph execution trace live.
- **Recorded Walkthrough Video:** See [`demo_walkthrough.mp4`](./demo_walkthrough.mp4) (`36.6s`, `1440×900`) for a live capture covering WhatsApp encrypted PDF ingestion, side-by-side exception correction, TallyPrime Draft XML export, and Tally Ledger Master import.

---

## Key Trust & Control Guarantees

1. **Zero Binary Float Drift (`decimal.Decimal` Everywhere):** Every rupee, quantity, discount, tax rate, and running balance uses `decimal.Decimal`—eliminating floating-point rounding errors.
2. **AES-256 Encrypted Client Credentials:** Client PDF passwords stored in `client_credentials` are encrypted at rest via `cryptography.fernet`.
3. **Webhook Idempotency & Burst Debounce:** Duplicate WhatsApp/Email webhook deliveries are dropped via `provider_message_id` in `webhook_events`; `X-Hub-Signature-256` HMAC-SHA256 verifies Meta payloads; inbound media is persisted immediately to object storage; and rapid multi-photo uploads are grouped over a 60-second Redis burst debounce (`debounce:{client_id}`).
4. **Full Audit Trail (`audit_logs`):** Every automated unlock, rejection, reminder, escalation, CA inline edit/approval, ledger import, and draft sync is logged with actor, action, details, and timestamp.
5. **Suspense Protection for Unseen Vendors:** Unmatched counterparties are tagged `is_new_vendor = True` (`Suspense / New Vendor`) and **blocked** from Tally XML generation until a CA maps or creates an exact `client_ledgers` match.

---

## System Architecture

```mermaid
flowchart LR
    WA[WhatsApp Cloud API / Email] --> API[FastAPI Webhooks + HMAC + Idempotency]
    API --> S3[(MinIO / S3 / Local Storage)]
    API --> DEB[Redis 60s Burst Debounce]
    API --> CEL[Celery Worker + IST Beat Scheduler]
    CEL --> LG[8-Node LangGraph Pipeline]
    LG --> DB[(PostgreSQL 16 + Alembic)]
    UI[React + Vite + Tailwind v4 Cockpit] <--> API
    API --> EXP[Draft Sync: TallyPrime XML / Zoho Draft / Archive]
```

### The 8-Node LangGraph Processing Pipeline (`backend/app/graph/`)

1. **Node 1 — `node_unlock_pdf.py` (`pikepdf`):** Attempts stored Fernet-decrypted passwords from `client_credentials`, then falls back to deterministic Indian bank password patterns (`PAN`, `DOB` `DDMMYYYY`/`DDMMYY`, `first4_name + DDMM`, `account_last4`, `first4_name + account_last4`), persisting newly discovered passwords encrypted. Halts with `ERR_PDF_LOCKED` and a polite client message if still locked.
2. **Node 2 — `node_preflight.py`:** Computes `file_sha256` on unlocked bytes to block duplicate uploads per `(client_id, filing_period, file_sha256)` (`ERR_DUPLICATE_FILE`), and checks page count, blank pages, resolution, readable text layer, and Laplacian blur score (`ERR_UNREADABLE_SCAN`).
3. **Node 3 — `node_split_classify.py`:** Detects multi-bill PDF boundaries (`Tax Invoice` headers / changing invoice numbers), slices bundled PDFs into child PDFs linked via `parent_request_id`, classifies into `BANK_STATEMENT`, `GST_PURCHASE_INVOICE`, `GST_SALES_INVOICE`, `SIMPLE_RECEIPT`, or `UNKNOWN`, and flags `ERR_WRONG_DOC_TYPE` on mismatches.
4. **Node 4 — `node_extract.py`:** Invokes swappable `OCRProvider` (`ocr_base.py` — LlamaParse default with OpenAI Vision fallback and `MockOCRProvider` for tests).
5. **Node 5 — `node_normalize.py`:**
   - **Multi-Page Bank Table Stitcher:** Strips repeated page headers/footers/disclaimers and merges continuation narration lines into the preceding transaction.
   - **3-Tier Column Resolver:** Seeded Indian dictionary (`column_aliases`) → `rapidfuzz` fuzzy match (`>= 88`) → constrained LLM auto-learn (sends only unmatched headers + max 2 sample rows, saved as `AUTO_LEARNED` and promoted to `VERIFIED` upon CA approval).
   - **Indian Data Normalizer:** Parses `₹`/`Rs.`/`INR` lakh/crore grouping commas into `Decimal`, splits single `Amount` + `DR/CR` into `debit`/`credit`, parses `dayfirst=True` dates into `YYYY-MM-DD`, normalizes reverse-chronological statements to chronological order, and parses OD/CC trailing `Dr`/`Cr` balances (e.g., `4,50,000.00 Dr` → `Decimal("-450000.00")`).
6. **Node 6 — `node_validate_math.py` (5-Layer Deterministic Validator):**
   - *Layer 1:* Bank row-by-row running balance (`balance[i-1] + credit[i] - debit[i] == balance[i]`, flagging exact `row_index` on `ERR_ROW_BALANCE_MISMATCH`).
   - *Layer 2:* Bank opening/closing & printed debits/credits summary cross-check (`ERR_SUMMARY_MISMATCH`).
   - *Layer 3:* Invoice line math (`(qty * unit_price) - discount == line_total`), grand total check (`±₹0.01` rounding tolerance), 15-char Indian GSTIN regex (`ERR_INVALID_GSTIN`, skipping buyer GSTIN for `INDIVIDUAL` / `SIMPLE_RECEIPT`), intra-state `CGST == SGST & IGST == 0` vs inter-state `IGST > 0`, and `Reverse Charge (RCM)` / `Exempt` / `Zero Rated` zero-tax guardrails (`ERR_MISSING_TAX`).
   - *Layer 4:* Filing period bounds (`ERR_OUT_OF_PERIOD`), bank date continuity (`ERR_INCOMPLETE_PERIOD`), and `txn_hash` SHA-256 duplicate detection (`ERR_DUPLICATE_TRANSACTION`).
   - *Layer 5:* Strict Pydantic v2 canonical schema gate (`ERR_SCHEMA_MISSING_FIELD`).
7. **Node 7 — `node_map_ledgers.py`:** Matches vendor GSTIN/name and GST tax heads (`Input/Output CGST/SGST/IGST`) against `client_ledgers`; routes unmatched counterparties to `"Suspense / New Vendor"` (`is_new_vendor = True`).
8. **Node 8 — `node_route.py`:** Sets `VERIFIED` if `errors == []` and no unresolved `is_new_vendor` blockers; otherwise routes to `NEEDS_REVIEW`, persisting `error_codes`, `canonical_payload`, `extracted_transactions`, and `audit_logs`.

---

## Maker-Checker Dashboard Features (`frontend/`)

Built with **React 18 + Vite + TypeScript + Tailwind CSS v4 + `shadcn/ui`**:
- **Traffic-Light Overview:** Client & period filters, KPI summary cards, per-client completion progress bars, and status tabs (`VERIFIED`/`SYNCED`, `NEEDS_REVIEW`, `ESCALATED`, `PENDING`).
- **Side-by-Side Exception Review:** Embedded PDF `<iframe>` viewer on the left; structured error alerts, highlighted failing rows in an inline editable table, raw JSON editor toggle, **Assign New Vendor Ledger** dropdown, **Quick-Create Ledger** modal, and **Re-Run Math Check & Approve** on the right.
- **One-Click Draft Sync:** Export **TallyPrime Draft XML** (`YYYY-MM_ClientName_TallyDraft.xml` with `<ISOPTIONAL>Yes</ISOPTIONAL>`, `YYYYMMDD` dates, deterministic `GUID`/`REMOTEID`, XML-escaped party names, and zero-sum ledger lines) or push **Zoho Books** `draft` bills/entries, automatically archiving the source PDF as `YYYY-MM_ClientName_DocType.pdf`.
- **Tally Master Importer:** Drag-and-drop CSV or Tally Master XML upload syncing `client_ledgers` idempotently.
- **WhatsApp Inbound Demo (`frontend/src/components/WhatsAppSimulator.tsx`):** Interactive chat simulator wired to `POST /api/demo/whatsapp-upload` (or ready sample files in `demo_samples/`) showing real-time unlocking, 8-node LangGraph trace events, and Meta webhook payloads.

---

## Repository Structure

```text
├── docker-compose.yml                  # PostgreSQL 16, Redis 7, MinIO
├── .env.example                        # Environment configuration template
├── pyproject.toml / requirements.txt   # Python 3.12 dependencies & pytest config
├── alembic.ini                         # Alembic migration config
├── backend/app/
│   ├── main.py                         # FastAPI app, CORS, WhatsApp & Email webhooks
│   ├── config.py                       # Pydantic Settings loader
│   ├── core/security.py                # AES-256 Fernet encryption helpers
│   ├── db/
│   │   ├── models.py                   # 8 SQLAlchemy 2.0 ORM tables
│   │   ├── schemas.py                  # Canonical Pydantic v2 schemas (StrictDecimal)
│   │   ├── session.py                  # Async engine & session dependency
│   │   ├── seed.py                     # Indian column_aliases seeder CLI
│   │   └── migrations/versions/        # Alembic migrations (0001 -> 0003)
│   ├── adapters/
│   │   ├── storage.py                  # StorageBackend ABC (S3/MinIO, LocalDisk, InMemory)
│   │   ├── ocr_base.py                 # OCRProvider ABC (LlamaParse, Vision, Mock)
│   │   ├── whatsapp.py                 # Meta Cloud API (24h session vs Template)
│   │   ├── email.py                    # Resend / SMTP HTML + text checklist templates
│   │   ├── tally_xml.py                # ElementTree TallyPrime Draft XML exporter
│   │   ├── zoho_books.py               # Zoho Books draft adapter
│   │   └── gdrive.py                   # YYYY-MM_ClientName_DocType.pdf archiver
│   ├── graph/                          # Compiled 8-node LangGraph StateGraph
│   ├── routers/dashboard.py            # Maker-Checker & Sync REST APIs
│   ├── scheduler/                      # Celery Beat + IST quiet-hours & Day 1/4/7/10 loop
│   └── services/
│       ├── debounce.py                 # Redis 60s burst debounce
│       └── whatsapp_ingest.py          # Shared webhook download, debounce & pipeline runner
├── demo_samples/                       # Ready encrypted, valid, GST-error, bundled & blurry samples
├── demo_walkthrough.mp4                # Recorded end-to-end live UI & pipeline walkthrough (36.6s)
├── frontend/                           # React + Vite + TypeScript + Tailwind v4 SPA
├── scripts/
│   ├── seed_demo_data.py               # Idempotent demo client & traffic-light seeder
│   └── generate_demo_pdfs.py           # Generates demo_samples/ PDF & blurry PNG fixtures
└── tests/                              # 55 pytest unit, scheduler, sync & E2E tests
```

---

## Quickstart

### 1. Backend Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

#### Option A — Full Production Stack (PostgreSQL 16 + Redis 7 + MinIO)
```bash
docker compose up -d
.venv/bin/alembic upgrade head
.venv/bin/python -m scripts.seed_demo_data
.venv/bin/uvicorn backend.app.main:app --reload --port 8000
# Optional Celery worker + Beat scheduler:
.venv/bin/celery -A backend.app.scheduler.celery_app worker -B --loglevel=info
```

#### Option B — Zero-Docker Local Demo (SQLite + Local Disk Storage)
```bash
DATABASE_URL="sqlite+aiosqlite:///./demo.db" STORAGE_BACKEND=local .venv/bin/python -m scripts.seed_demo_data
DATABASE_URL="sqlite+aiosqlite:///./demo.db" STORAGE_BACKEND=local .venv/bin/uvicorn backend.app.main:app --reload --port 8000
```

### 2. Frontend Setup (React + Vite)
```bash
cd frontend
npm install
npm run dev
```
Open **http://localhost:5173** in your browser.

---

## Verification & Test Coverage

- **Backend Automated Suite:** `.venv/bin/pytest -v` — **55/55 tests passing**, covering:
  - Encrypted PDF unlocking (DB Fernet credentials, Indian PAN/DOB/name rules, `ERR_PDF_LOCKED` halt).
  - Indian lakh/crore `Decimal` normalization, `dayfirst=True` dates, `DR/CR` splits, reverse-chronological detection, OD/CC negative `Dr` balances, table stitching, and 3-tier column resolution + alias promotion.
  - 5-layer bank & GST validation (row-level error pinpointing, GSTIN regex, intra-state vs inter-state splits, `Round Off`, RCM/Exempt, `txn_hash` duplicates).
  - Complete 8-node LangGraph E2E flows (happy path, duplicate file, blurry/blank reject, math mismatch, new-vendor suspense, multi-bill PDF splitter, webhooks + 60s burst debounce).
  - WhatsApp `GET` challenge & `X-Hub-Signature-256` HMAC verification, 24h session vs template switching, consolidated checklists, Day 1/4/7/10 state machine, and Mon–Sat `09:30–19:30 IST` quiet-hours deferral.
  - TallyPrime XML escaping/zero-sum/`ISOPTIONAL=Yes`/deterministic `GUID`, Zoho draft payloads, Google Drive file naming, CSV/XML ledger importer, and `revalidate-and-approve`.
- **PostgreSQL 16 Alembic Migrations:** Verified `alembic upgrade head` (`0001_initial_schema` → `0002_seed_indian_column_aliases` → `0003_phase3_scheduler_fields`) and `alembic check`.
- **Frontend Production Build:** `cd frontend && npm run build` (`tsc -b && vite build`) passes cleanly with zero TypeScript or bundle errors.
