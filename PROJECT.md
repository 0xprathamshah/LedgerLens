# LedgerLens — Invoice → QuickBooks Bill Automation

**Status:** design brief (v2) · **Owner:** shahpratham481 · **Last updated:** 2026-08-25

LedgerLens ingests vendor invoice PDFs, extracts them into strict JSON, matches the vendor
against QuickBooks, proposes a GL code, runs deterministic arithmetic/duplicate validation,
and pushes a **ready-to-approve unpaid Bill** into QuickBooks. Anything the system isn't
confident about lands in a Human Review queue instead of being guessed at.

---

## 1. Product pipeline

```
┌──────────┐   ┌───────────┐   ┌─────────┐   ┌────────────┐   ┌──────────┐   ┌───────────┐   ┌────────┐
│ 1 Ingest │──▶│ 2 Dedupe  │──▶│ 3 Parse │──▶│ 4 Extract  │──▶│ 5 Vendor │──▶│ 6 GL code │──▶│ 7 Valid│
│  upload  │   │ file hash │   │ (agentic│   │  strict    │   │  fuzzy   │   │  LLM+COA  │   │  ate   │
│  pdf/zip │   │           │   │  OCR)   │   │  JSON      │   │  match   │   │  +history │   │ (code) │
└──────────┘   └───────────┘   └─────────┘   └────────────┘   └──────────┘   └───────────┘   └───┬────┘
                                                                                                 │
                                            ┌───────────────┐   ┌──────────────┐   ┌─────────────▼──┐
                                            │ 10 Review UI  │◀──│ 9 Human      │◀──│ 8 Push to QBO  │
                                            │ approve/edit  │   │   Review Q   │   │ POST /bill     │
                                            └───────────────┘   └──────────────┘   └────────────────┘
```

### Stage 1 — Ingest
Beautiful upload UI. Accepts a single PDF, multiple PDFs, or a `.zip` of PDFs (v1 scope —
**no email watcher**). Non-PDF files, or a zip containing non-PDF entries, are rejected with a
clear per-file message: *"Sorry — intake only accepts PDF files. Skipped: `foo.docx`."*
The rest of the batch still processes; we never fail a whole batch over one bad file.

### Stage 2 — Duplicate check (file-level)
Hash the file, look it up in `document`. Already successfully processed → warn the user with a
link to the existing invoice and stop. Previously *failed* → allow reprocessing.

> **Note on hashing:** the original brief said MD5. We store **both** `md5` (as specified, for
> interop/reporting) and `sha256`, and use **sha256 as the authoritative uniqueness key** —
> MD5 is collision-prone and this is a financial dedupe gate.

### Stage 3 — Parse (Agentic OCR path only)
LlamaParse **Agentic tier** converts the PDF to per-page Markdown. This is the path that
handles blurry scans, small type, multi-column layouts and dense tables. Parse output is
cached forever keyed by file hash — re-uploading the same PDF never re-parses.

### Stage 4 — Extract
Feed content to the LLM, get back **strict JSON** — no prose, schema-enforced:
`vendor_name, invoice_number, invoice_date, due_date, currency, subtotal, tax, shipping,
discount, total, line_items[]`.

Two selectable extraction modes (a UI setting, per-batch with an org default):

| Mode | How | Cost | Best for |
|---|---|---|---|
| **LLM Vision** (default) | Render pages → images → vision LLM → JSON | Cheap | Clean, digitally-generated PDFs |
| **Agentic OCR** | LlamaParse `agentic` → Markdown → LLM → JSON | Costlier | Scans, blurry/small text, rich tables |

Both modes converge on the identical JSON schema so everything downstream is mode-agnostic.

### Stage 5 — Vendor match
Fuzzy-match the extracted vendor name against the synced QuickBooks vendor list.
`"AMZN Mktp US"` and `"Amazon Web Services"` are **not** the same vendor — see §6 for the
guardrails that stop exactly that failure. Below threshold → Human Review. **Never auto-create
a vendor.**

### Stage 6 — GL code
Give the LLM the real Chart of Accounts from QuickBooks plus this vendor's last 3 codings.
It returns one account, a confidence score, and a one-line reason. Constrained to the supplied
account IDs — a hallucinated account ID is a hard validation failure.

### Stage 7 — Validate
**Deterministic code, zero AI.** This is where real systems live or die. Do line items sum to
subtotal? Does subtotal + tax = total? Have we seen this invoice number from this vendor
before? Full rule table in §8.

### Stage 8 — Push
`POST /v3/company/{realmId}/bill`. Bills land **unpaid** by default — that is our
"ready-to-approve draft". Idempotent (§9), so a retry never creates a second bill.

### Stage 9/10 — Human Review + Review UI
A dedicated **Human Review** tab where every flagged item is triaged: invoice preview
side-by-side with proposed vendor, proposed GL account, confidence, reason, and
Approve / Edit / Reject. Every human decision is written back as training signal
(vendor aliases, vendor coding history) so the same invoice never needs review twice.

---

## 2. Tech stack

| Layer | Choice | Why |
|---|---|---|
| Database | **Neon Postgres** (serverless) — project `dry-poetry-02845789` | Branching for dev/CI, `pg_trgm` for fuzzy match, doubles as the job queue |
| Auth | **Neon Managed Better Auth** — *sign-in only* | Managed sessions + JWKS; users provisioned manually |
| Backend | **Python 3.12 + FastAPI**, fully async | Async I/O is the whole game here — every stage is a network call |
| DB access | SQLAlchemy 2.0 async + `asyncpg`, Alembic migrations | Typed models, versioned schema |
| Queue | **Postgres-backed** (`FOR UPDATE SKIP LOCKED`) | No Redis/broker to operate; transactional with the data it drives |
| PDF | PyMuPDF (`pymupdf`) | Page count, page rasterisation, page splitting, encryption detection |
| Agentic OCR | **LlamaParse, `tier="agentic"`** via `llama_cloud` | Best-in-class on visually rich / low-quality scans |
| LLM gateway | **OpenRouter** | One key, model fallback, structured outputs |
| Fuzzy match | `pg_trgm` + RapidFuzz | Cheap SQL candidate generation, precise Python rescoring |
| Frontend | **Next.js 15 (App Router) + TypeScript + Tailwind + shadcn/ui** | Neon Auth's SDK is Next.js-first; needed for a genuinely good UI |
| Object storage | S3-compatible (R2/S3), SSE enabled | PDFs never live in Postgres |

> **Decision to confirm:** "python automation and the UI as well" is read as *Python for the
> automation backend, plus a UI* — not a Python-rendered UI. Next.js is chosen because Neon
> Auth ships a first-class Next.js SDK and the brief calls for a beautiful UI. If you'd rather
> keep it single-stack, the fallback is Streamlit/Reflex, but auth and the review UX get worse.
> Say the word and this flips.
>
> **Auth note:** the Neon project already has **Managed Better Auth** provisioned
> (`@neondatabase/auth`), with `allow_sign_up` already set to `false`. Stack Auth is Neon's
> *legacy* auth implementation and is not used here.

---

## 3. Environment setup — virtualenv first, always

**Never `pip install` globally. Always create and activate the venv first.**

```powershell
# from the repo root — Windows / PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Every tool in `tools/` and every worker is run **with `.venv` activated**. New dependency →
`pip install X` → `pip freeze > requirements.txt` → commit. `.venv/` is gitignored.

Frontend:
```powershell
cd frontend; npm install; npm run dev
```

### `requirements.txt` (core)
```
fastapi, uvicorn[standard], pydantic, pydantic-settings
sqlalchemy[asyncio], asyncpg, alembic
httpx, tenacity, python-jose[cryptography], cryptography
llama-cloud                      # LlamaParse agentic tier
pymupdf, pypdf
rapidfuzz, python-dateutil, babel
tiktoken                         # token accounting for the chunker
python-multipart, boto3
structlog, prometheus-client
pytest, pytest-asyncio, respx, ruff, mypy
```

### `.env` (all secrets live here and nowhere else)
```
DATABASE_URL=postgresql+asyncpg://...neon.tech/ledgerlens?ssl=require
NEON_AUTH_BASE_URL=https://ep-xxx.neonauth.<region>.aws.neon.tech/neondb/auth
OPENROUTER_API_KEY=
OPENROUTER_PRIMARY_MODEL=google/gemini-3.7-flash
OPENROUTER_FALLBACK_MODEL=google/gemini-3.1-flash-lite
LLAMA_CLOUD_API_KEY=
LLAMAPARSE_TIER=agentic
LLAMAPARSE_VERSION=latest          # pin to a dated version in prod
QBO_CLIENT_ID=
QBO_CLIENT_SECRET=
QBO_REDIRECT_URI=
QBO_ENVIRONMENT=sandbox            # sandbox | production
ENCRYPTION_KEY=                    # AES-256 key for token-at-rest encryption
S3_BUCKET= / S3_ENDPOINT= / S3_ACCESS_KEY= / S3_SECRET_KEY=
LLM_MAX_INPUT_TOKENS=10000
```

---

## 4. LLM layer — OpenRouter, temperature 0, circuit breaker

### 4.1 Model configuration
- **Primary:** `google/gemini-3.7-flash`
- **Fallback:** `google/gemini-3.1-flash-lite` (must stay vision-capable — it also covers the LLM-Vision extraction path)
- **`temperature = 0`** on every single call. Also `top_p = 1`, fixed `seed` where the provider supports it.
- `response_format: { type: "json_schema", strict: true }` — schema-enforced JSON, no prose.
- `provider: { require_parameters: true }` so OpenRouter only routes to providers that actually honour temperature + structured outputs.
- OpenRouter's own cross-model fallback is **disabled** — we own the fallback logic, because we need the circuit breaker to see the failure.

### 4.2 Circuit breaker (per model)

```
        ┌────────┐  failures exceed threshold   ┌──────┐
        │ CLOSED │ ───────────────────────────▶ │ OPEN │
        └────────┘                              └──┬───┘
             ▲                                     │ cooldown elapsed
             │ probe succeeds              ┌───────▼─────┐
             └──────────────────────────── │  HALF_OPEN  │ ── probe fails ──▶ OPEN (longer cooldown)
                                           └─────────────┘
```

| Setting | Value |
|---|---|
| Trip condition | 5 consecutive failures **or** ≥50% failure rate over a rolling 20-call window (min 10 calls) |
| Cooldown | 30s, exponential ×2 up to 5 min |
| HALF_OPEN | Exactly 1 probe call allowed through |
| Counts as failure | 5xx, timeout, connection error, 429 after retry budget exhausted, JSON unparseable after one repair attempt |
| **Not** a failure | 400 (our bug), 401 (config), content-policy refusal → these route to review/alerting, they must not trip the breaker |
| State storage | `circuit_state` table in Postgres + 2s in-process cache → **shared across all workers**, doesn't reset on restart |

**Fallback chain:** primary → (breaker OPEN or call failed) → fallback model → (both OPEN) →
job is **re-queued with backoff, not failed**, and a system-health banner appears in the UI.
Inside each model attempt: 3 retries, exponential backoff + jitter, honour `Retry-After`.

Every attempt is written to `llm_call_log` (model, tokens, cost, latency, attempt #, circuit
state, outcome) — that table is the cost dashboard and the post-mortem trail.

**Structured-output repair ladder:** schema violation → 1 repair call with the validator error
appended → still bad → fallback model → still bad → `NEEDS_REVIEW` with the raw output attached.
We never accept partially-parsed financial data.

---

## 5. Chunking — the critical path

**Hard rule: max 10,000 input tokens per LLM call.** Never more.

**Hard rule: chunks are page-atomic.** A chunk is always a set of *whole, contiguous pages*.
Never 6.5 pages, never half a page's content. Full page content or nothing.

**Hard rule: chunking is conditional, not automatic.** A 1–3 page invoice fits in one call and
gets one call. Chunking machinery only engages when the budget is actually exceeded.

### 5.1 Token budget accounting
```
LLM_MAX_INPUT_TOKENS      = 10,000   (hard cap)
– system prompt + JSON schema + few-shot   ≈ 1,200
– continuation context header (§5.4)       ≈   300
────────────────────────────────────────────────────
= CONTENT_BUDGET                           ≈ 8,500   (configurable, default 8,000 for headroom)
```
- **Agentic OCR path:** count tokens per page of Markdown with `tiktoken`.
- **LLM Vision path:** image tokens count too. Estimate per rendered page at the configured DPI,
  then **calibrate against the `prompt_tokens` the API actually returns** and store the running
  average per model. In practice this puts vision chunks at ~2–4 pages.
- Output tokens are budgeted separately via `max_tokens`; they don't eat the input budget.

### 5.2 Two different problems, don't conflate them
A 200-page PDF is almost never one 200-page invoice — it's usually **many invoices in one file**.
These are handled by two distinct mechanisms:

**(a) Segmentation — split the PDF into logical invoices.**
Runs first, on the parsed Markdown. Cheap deterministic pass over per-page headers/footers
looking for invoice-number changes, vendor-block changes, `Page 1 of N` resets, and
terminal `TOTAL DUE` lines. Ambiguous boundaries get one cheap LLM pass over **page headers
only** (never full page bodies) to confirm. Output: N logical invoices, each a page range.
Low-confidence segmentation → the whole document goes to Human Review with a page-range editor.

**(b) Chunked extraction — only when one logical invoice still exceeds the budget.**
Typically a single invoice with a very long line-item table.

### 5.3 Chunking decision tree (per logical invoice)
```
measure per-page token cost
        │
        ├─ total ≤ CONTENT_BUDGET ────────────▶ SINGLE CALL, no chunking      ← the common case
        │
        ├─ total > CONTENT_BUDGET ────────────▶ greedy-pack contiguous whole
        │                                        pages into chunks ≤ budget
        │
        └─ a SINGLE page alone > CONTENT_BUDGET
                 │
                 ├─ retry that page with a leaner parse (tables-only, strip repeated
                 │  headers/footers/boilerplate)
                 │
                 └─ still over → flag PAGE_TOO_LARGE → Human Review
                    (we never silently truncate a page — truncation loses line items,
                     and a lost line item is a wrong invoice total)
```

### 5.4 Merging chunk results
- **Chunk 1** extracts the header fields (vendor, invoice number, dates, currency) *and* its line items.
- **Chunks 2..N** receive a compact **context header** — vendor, invoice number, currency, and the
  detected line-item column headers — so continuation tables parse correctly. They return
  **line items only**.
- Merge is deterministic: line items concatenated in page order, deduped on
  `(page_no, line_no, description, amount)`.
- **Cross-chunk agreement check:** if a later chunk reports a conflicting invoice number or
  vendor, that's a segmentation error → `NEEDS_REVIEW`, not a silent overwrite.
- Totals from the final chunk (where `TOTAL` normally lives) win; §8 validation then verifies
  the merged line items actually sum to that total. A merge bug can't reach QuickBooks.
- Chunks of the same invoice run **in parallel** under a bounded semaphore; the merge itself
  is ordered and deterministic.

### 5.5 The GL-coding call obeys the same budget
The Chart of Accounts can be hundreds of rows. If COA + line items > budget: pre-filter the COA
by trigram relevance to the line descriptions, cap at ~80 accounts, and **always** include the
vendor's historical accounts and any account the vendor defaults to.

---

## 6. Vendor matching

**Pipeline:** normalise → generate candidates → rescore → threshold.

1. **Normalise** — uppercase; strip legal suffixes (`INC`, `LLC`, `LTD`, `CORP`, `GMBH`, `PVT`,
   `PTY`); strip payment-processor noise (`AMZN Mktp`, `SQ *`, `TST*`, `PAYPAL *`, `POS DEBIT`);
   collapse punctuation and whitespace.
2. **Candidates** — exact hit on `vendor_alias` (short-circuits to 1.0), plus top-20 by
   `pg_trgm similarity()` on `normalized_name`.
3. **Rescore** — RapidFuzz blend of `token_set_ratio` / `partial_ratio` / trigram, with a
   penalty when numeric tokens differ.
4. **Thresholds** — `≥ 0.92` auto-match · `0.75–0.92` review with ranked top-5 · `< 0.75`
   review with no suggestion. **Never auto-create a vendor.**

**The AMZN-vs-AWS guardrail** (the failure mode called out in the brief):
- **Ambiguity rule** — if the top two candidates score within `0.05` of each other, force review
  regardless of how high the absolute score is. High confidence in the *wrong* one of two
  near-identical names is the actual danger.
- **Brand-family blocklist** — a curated table of known-distinct pairs under the same brand
  (`Amazon Marketplace` ≠ `Amazon Web Services`, etc.) that can never auto-match to each other.
- **Learning loop** — every human resolution writes a `vendor_alias` row, so `"AMZN Mktp US"`
  is an exact hit forever after and never gets fuzzy-matched again.

---

## 7. GL coding

**Prompt inputs:** active COA (id, `acct_num`, name, type, classification) · this vendor's last
3 codings with dates · the invoice line items and memo.
**Output per line (or per invoice for single-code invoices):**
`{ gl_account_id, confidence: 0-1, reason: "<one line>" }`

- The returned `gl_account_id` **must** exist in the supplied list — validated in code, and a
  miss is a hard failure (repair ladder, then review).
- `confidence ≥ 0.85` → auto-apply. Below → Human Review with the LLM's reason shown.
- **History short-circuit:** if the vendor has ≥3 consistent historical codings, that account is
  proposed with high confidence and the LLM call becomes a cheap confirmation — cuts cost and
  variance on repeat vendors.

---

## 8. Validation — deterministic, no AI

All money is `Decimal` / `NUMERIC(18,4)`. **Never float.** Tolerance: `±0.02` or `±0.5%`,
whichever is larger (configurable).

| Code | Rule | Severity |
|---|---|---|
| V001 | `Σ line_items.amount == subtotal` | ERROR |
| V002 | `subtotal + tax + shipping − discount == total` | ERROR |
| V003 | Required fields present: vendor, invoice_number, invoice_date, total, currency | ERROR |
| V004 | `invoice_date` parses, not more than +1 day in the future | ERROR |
| V005 | `due_date >= invoice_date` | WARN |
| V006 | `currency` is ISO-4217 and matches the QBO vendor/home currency | ERROR |
| V007 | **Duplicate: `(vendor_id, invoice_number)` already exists** | ERROR (hard block) |
| V008 | Duplicate by file hash (re-asserted from stage 2) | ERROR |
| V009 | `total > 0`; no negative line amounts unless a credit memo is detected | ERROR |
| V010 | GL account exists, is active, and is postable | ERROR |
| V011 | Total vs vendor history: `> 5× median` or `> 3σ` | WARN → review |
| V012 | Per line: `qty × unit_price == amount` | WARN |

**ERROR** blocks the push and creates a review task. **WARN** pushes but the invoice is flagged
in the UI. Every rule result is persisted to `validation_result` so the review UI shows exactly
*which* check failed and by how much.

---

## 9. QuickBooks integration

**Auth** — OAuth 2.0 authorization-code flow. Access + refresh tokens **encrypted at rest**
(AES-GCM, key from `ENCRYPTION_KEY`). Refresh is guarded by a Postgres advisory lock so
concurrent workers can't race and invalidate each other's refresh token. Scoped per `realm_id`;
sandbox and production realms are separate rows.

**Sync jobs** — Vendors, Accounts (COA), Terms, TaxCodes, Currencies. Incremental via the CDC
endpoint (`/cdc?entities=Vendor,Account&changedSince=`) every 15 min, plus a nightly full
reconcile to catch drift.

**Push mapping**
```
Bill.DocNumber                       ← invoice_number
Bill.VendorRef                       ← matched vendor qbo_vendor_id
Bill.TxnDate / DueDate               ← invoice_date / due_date
Bill.CurrencyRef                     ← currency
Bill.Line[].AccountBasedExpenseLineDetail.AccountRef ← chosen GL account
Bill.PrivateNote                     ← "LedgerLens trace <invoice_id>"
```

**Idempotency (three layers — a retry must never create a second bill):**
1. `RequestId` query param on the POST — Intuit dedupes server-side.
2. Pre-flight query for an existing Bill with the same `DocNumber` + `VendorRef`.
3. `qbo_bill_id` is written to our DB **before** the invoice is marked pushed; on an ambiguous
   timeout we run a **reconcile query**, never a blind retry.

**Rate limits** — ~500 req/min and ~40 concurrent per realm → per-realm token-bucket limiter
shared across workers.

**Error taxonomy** — `401` → refresh once, retry once · `429` → backoff + honour headers ·
`5xx` → retry with backoff · `6xxx` business validation faults → **no retry**, map the Intuit
fault message into a review task so a human sees exactly what QuickBooks objected to.

**Note on "unapproved":** QuickBooks Bills have no native approval state — a Bill simply lands
**unpaid** in AP. That unpaid Bill *is* the ready-to-approve draft. Approval lives in LedgerLens.

*Phase 2:* attach the source PDF to the Bill via the Attachable API.

---

## 10. Security

- **Auth: sign-in only.** Neon Managed Better Auth with `allow_sign_up: false` set in the
  Neon project config — registration is closed **at the identity provider**, not merely
  hidden in our UI, and there is no sign-up route or server action in the app. Users are
  provisioned manually in the Neon Console (Auth → Users). The Python API verifies every
  request's JWT against the Neon Auth **JWKS** endpoint server-side (EdDSA / Ed25519,
  15-minute expiry, issuer and audience both equal to the Auth URL's *origin*);
  client-supplied claims are never trusted. A verified token is still not access — the
  caller must also hold an `app_user_profile` row, which only an admin can create.
- **RBAC** — `admin` (settings, QBO connection, user roles) · `approver` (approve/edit/push) ·
  `viewer` (read-only).
- **Upload hardening** — magic-byte sniff (`%PDF-`) not just extension · per-file and per-batch
  size caps · **zip-bomb defence** (entry count cap, uncompressed-ratio cap, no nested zips) ·
  **zip-slip defence** (reject absolute paths and `..`) · encrypted PDFs rejected with a clear
  message · embedded JS never executed.
- **Storage** — PDFs in object storage with server-side encryption; access via short-TTL
  presigned URLs. Postgres stores keys, never blobs.
- **Database** — TLS required, least-privilege app role (no superuser, no DDL at runtime),
  parameterised queries only.
- **Secrets** — `.env` / platform secret store only. Never in the DB unencrypted, never in
  source, never in logs.
- **PII / financial data in logs** — invoice content is sensitive. Structured logs carry IDs and
  hashes, not invoice text. `llm_call_log` stores token counts and metadata; raw prompts go to a
  separate short-retention, admin-only table for debugging.
- **Web** — strict CSP, security headers, CSRF protection, per-user rate limiting.
- **Audit** — every state transition and every human decision is written to `audit_log`
  (actor, action, before, after, timestamp). Financial systems need an answer to "who changed this".

---

## 11. Scale & reliability

- **Async end to end** — FastAPI + `httpx` + `asyncpg`. No blocking calls on the event loop;
  PyMuPDF work runs in a thread pool.
- **Durable job queue in Postgres** — `SELECT ... FOR UPDATE SKIP LOCKED`, visibility timeout,
  bounded attempts, dead-letter on exhaustion. At-least-once delivery, so **every stage handler
  is idempotent** — re-running a stage produces the same result, never a duplicate side effect.
- **Resumable pipeline** — each stage is its own job with its own status. A worker crash mid-batch
  resumes from the last completed stage; nothing is reprocessed from scratch.
- **Independent concurrency limits** per external dependency (LlamaParse / OpenRouter / QBO), so
  a slow QuickBooks realm can't starve extraction.
- **Streaming** — uploads stream to object storage; PDFs are processed page-by-page. A 500-page
  file never sits in memory whole.
- **Caching** — parse results cached by file hash indefinitely (LlamaParse's own 48h cache is
  free; ours is permanent). Re-uploads cost nothing.
- **Progress** — batch progress streamed to the UI (SSE), with per-document stage status.
- **Observability** — structured logs (`structlog`), Prometheus metrics (queue depth, stage
  latency, LLM cost/tokens, circuit state, QBO error rates), and a cost-per-invoice figure
  surfaced in the admin UI.

---

## 12. Data model (Neon Postgres)

```
neon_auth.*            user, session, account, jwks, organization, member, invitation,
                       verification  (managed by Neon Managed Better Auth — never migrated
                       by us; Alembic explicitly skips this schema)
app_user_profile       auth_user_id (= JWT `sub`), email, display_name, role, is_active

batch                  id, user_id, source_filename, status, doc_count, counts_by_status
document               id, batch_id, filename, md5, sha256(unique), page_count, storage_key,
                       extraction_mode, status, error, created_at
parse_cache            sha256(pk), tier, version, markdown_by_page jsonb, parsed_at

invoice                id, document_id, page_range, vendor_raw, vendor_id, invoice_number,
                       invoice_date, due_date, currency, subtotal, tax, shipping, discount,
                       total, extraction_model, extraction_confidence, raw_json, status
invoice_line_item      invoice_id, page_no, line_no, description, quantity, unit_price,
                       amount, gl_account_id, gl_confidence, gl_reason

vendor                 id, qbo_vendor_id, display_name, normalized_name,
                       default_gl_account_id, currency, active
vendor_alias           vendor_id, alias_normalized(unique), source(human|qbo), created_by
vendor_coding_history  vendor_id, gl_account_id, invoice_id, coded_at, coded_by
gl_account             id, qbo_account_id, acct_num, name, account_type, classification, active

validation_result      invoice_id, rule_code, severity, passed, message, details jsonb
review_task            invoice_id, reason_code, status, assigned_to, resolution, resolved_at

qbo_connection         realm_id, access_token_enc, refresh_token_enc, expires_at, environment
qbo_push               invoice_id, qbo_bill_id, doc_number, request_id, request/response jsonb,
                       status, attempt, pushed_at

job                    id, type, payload jsonb, status, priority, run_at, attempts,
                       max_attempts, locked_by, locked_at, last_error
circuit_state          model(pk), state, failure_count, window jsonb, opened_at, cooldown_until
llm_call_log           invoice_id, purpose, model, prompt_tokens, completion_tokens, cost_usd,
                       latency_ms, attempt, circuit_state, success
audit_log              actor, action, entity_type, entity_id, before jsonb, after jsonb, at
```

Extensions: `pg_trgm` (vendor matching), `pgcrypto`.

---

## 13. Repo layout

Mapped onto the WAT framework from `CLAUDE.md` — `workflows/` holds the SOPs, `tools/` holds the
deterministic entrypoints, and `backend/app/` holds the library code those tools call.

```
LedgerLens/
├─ PROJECT.md  CLAUDE.md  requirements.txt  .env  .env.example
├─ .venv/                      # gitignored — always activated before running anything
├─ .tmp/                       # disposable intermediates
├─ workflows/                  # WAT L1 — SOPs
│  ├─ ingest_batch.md  extract_invoice.md  chunking_policy.md
│  ├─ vendor_match.md  gl_code.md  validate_invoice.md
│  ├─ push_to_quickbooks.md  sync_quickbooks_masters.md  human_review.md
├─ tools/                      # WAT L3 — deterministic CLI scripts
│  ├─ ingest_pdfs.py  parse_document.py  extract_invoice.py
│  ├─ match_vendor.py  code_gl.py  validate_invoice.py
│  ├─ push_bill.py  sync_qbo_masters.py  run_worker.py
├─ backend/
│  ├─ app/
│  │  ├─ main.py                api/          core/ (config, security, logging)
│  │  ├─ db/ (models, session)  pipeline/ (stage handlers)
│  │  ├─ llm/ (openrouter client, circuit_breaker, schemas, chunker, token_budget)
│  │  ├─ parsing/ (llamaparse, pdf_utils, segmentation)
│  │  ├─ matching/ (vendor_matcher, gl_coder)
│  │  ├─ validation/ (rules engine)
│  │  ├─ quickbooks/ (oauth, client, mappers, rate_limiter)
│  │  └─ workers/ (queue runner)
│  └─ alembic/
└─ frontend/                   # Next.js — upload, batches, review queue, human review, settings
```

---

## 14. Milestones

| # | Milestone | Done when |
|---|---|---|
| M0 | Scaffolding | venv + requirements, Neon project + Alembic baseline, Neon Auth sign-in working, Next.js shell |
| M1 | Ingest + dedupe | PDF/zip upload with full validation, hashing, duplicate warning, batch status UI |
| M2 | Extraction | LlamaParse agentic path + vision path, strict JSON schema, circuit breaker, **chunker + segmentation with tests** |
| M3 | Vendor + GL | QBO master sync, fuzzy matcher with the ambiguity guardrail, GL coder with history |
| M4 | Validation + Review UI | Full rule engine, review queue, approve/edit, alias + history learning loop |
| M5 | QBO push | OAuth, idempotent bill creation, rate limiting, error taxonomy, reconcile |
| M6 | Hardening | Load test at 500-PDF batches, metrics dashboard, cost per invoice, audit trail review |

---

## 15. Open questions

1. **Frontend stack** — confirm Next.js (see §2), or flip to a Python UI?
2. **Object storage** — S3, Cloudflare R2, or local disk for v1?
3. **QuickBooks** — sandbox first? Which company/realm for production?
4. **Multi-currency** — is the QBO company multi-currency enabled, or is everything home currency?
5. **Invoice-per-PDF assumption** — how often is one PDF actually many invoices? Drives how much
   effort segmentation (§5.2a) deserves in M2.
6. **Retention** — how long do we keep source PDFs and raw LLM payloads?
