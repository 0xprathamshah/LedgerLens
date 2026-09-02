# LedgerLens

Invoice PDFs in, ready-to-approve QuickBooks Bills out. See [PROJECT.md](PROJECT.md)
for the full design brief.

---

## Setup

### 1. Python environment — **virtualenv first, always**

Never `pip install` globally. Create and activate the venv, then install into it.

```powershell
# Windows / PowerShell — from the repo root
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-dev.txt      # use requirements.txt in production
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
```

Every command below assumes the venv is **activated**. If your prompt does not start
with `(.venv)`, activate it first.

### 2. Configure

```powershell
Copy-Item .env.example .env
python tools/generate_key.py       # prints an ENCRYPTION_KEY to paste into .env
```

Fill in `.env`. The minimum to get the API running is `DATABASE_URL` and
`ENCRYPTION_KEY`; the rest unlock features as you add them.

| Key | Needed for |
|---|---|
| `DATABASE_URL` | everything |
| `ENCRYPTION_KEY` | QuickBooks token storage |
| `NEON_AUTH_BASE_URL` | sign-in |
| `OPENROUTER_API_KEY` | extraction, GL coding |
| `LLAMA_CLOUD_API_KEY` | Agentic OCR extraction mode |
| `QBO_CLIENT_ID`, `QBO_CLIENT_SECRET` | vendor/COA sync and bill push |

### 3. Database

`pg_trgm` and `pgcrypto` must exist before migrations run — `init_db.py` does both
steps in order.

```powershell
python tools/init_db.py            # installs extensions, then `alembic upgrade head`
python tools/check_env.py          # verifies config, connectivity, extensions, migrations
```

### 4. Run

```powershell
# API — http://localhost:8000  (docs at /docs outside production)
uvicorn app.main:app --reload --app-dir backend
```

```powershell
# Frontend — http://localhost:3000
cd frontend
Copy-Item .env.local.example .env.local     # then fill in NEON_AUTH_BASE_URL + cookie secret
npm run dev
```

### 5. Grant yourself access

Sign-up is disabled by design — at the identity provider, not just in the UI.

1. Create the user in the Neon Console: **Project → Branch → Auth → Users**.
2. Insert the matching profile row so the API will authorise them:

```sql
insert into app_user_profile (id, auth_user_id, email, role, is_active, created_at, updated_at)
values (gen_random_uuid(), '<the neon_auth user id>', 'you@example.com', 'admin', true, now(), now());
```

A verified token with no `app_user_profile` row is rejected — authentication is not
authorisation.

---

## Layout

```
backend/app/       FastAPI application
  core/            config, logging, crypto, error taxonomy
  db/              SQLAlchemy models, enums, session
  llm/             OpenRouter client, circuit breaker, chunker, strict schemas
  parsing/         LlamaParse, PDF utilities, invoice segmentation
  matching/        vendor fuzzy matcher, GL coder
  validation/      deterministic rule engine
  quickbooks/      OAuth, API client, mappers, rate limiter
  workers/         durable Postgres job queue
  storage/         local / S3 object storage
backend/alembic/   migrations
frontend/          Next.js app
tools/             CLI entrypoints (WAT layer 3)
workflows/         SOPs (WAT layer 1)
tests/             unit + integration
```

---

## Development

```powershell
pytest                      # all tests
pytest tests/unit -q        # fast, no database needed
ruff check . --fix          # lint
ruff format .               # format
mypy backend                # type check
```

### Adding a dependency

```powershell
pip install <package>
pip freeze > requirements.txt
```

### Creating a migration

```powershell
alembic revision --autogenerate -m "describe the change"
# review the generated file before applying — autogenerate misses index predicates
alembic upgrade head
```

---

## Troubleshooting

**Database connection hangs then times out, but Neon says the project is healthy.**
Neon publishes both A and AAAA records. On a network with no working IPv6 route,
Python resolves the AAAA record first and every connection blocks for the full socket
timeout before falling back.

```powershell
python tools/check_net.py
```

If IPv4 is reachable and IPv6 is not, set `DB_PREFER_IPV4=true` in `.env`.

---

## Rules that are not negotiable

These are correctness constraints, not style preferences. Config validation and
tests enforce them.

1. **`temperature = 0`** on every LLM call. Financial extraction must be reproducible.
2. **10,000 input tokens max** per LLM call. `Settings` refuses to start if the
   configured budget could exceed it.
3. **Chunks are page-atomic.** Whole contiguous pages only — never a fraction of a
   page. A page that cannot fit escalates to Human Review; it is never truncated.
4. **Money is `Decimal`**, stored as `NUMERIC(18,4)`. Never float.
5. **Vendors are never auto-created.** Below the confidence threshold → Human Review.
6. **Secrets live in `.env` only.** Never in the database unencrypted, never in logs.
