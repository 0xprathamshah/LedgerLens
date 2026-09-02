# Workflow: Set up a LedgerLens development environment

**Objective:** take a clean checkout to a state where the API serves requests, the
database is migrated, and the test suite passes.

## Inputs
- Python 3.12+ and Node 20+ on PATH
- A Neon project connection string
- (Optional, unlocks features) OpenRouter, LlamaCloud, QuickBooks credentials

## Steps

1. **Create and activate the virtualenv.** Do not skip and do not install globally.
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip
   pip install -r requirements-dev.txt
   ```
   Verify: the shell prompt starts with `(.venv)`.

2. **Create `.env`** from `.env.example`, then generate the encryption key:
   ```powershell
   Copy-Item .env.example .env
   python tools/generate_key.py
   ```
   Paste the printed `ENCRYPTION_KEY` into `.env`. Set `DATABASE_URL` to the Neon
   connection string, converted to the async driver:
   `postgresql+asyncpg://...?ssl=require`.

3. **Initialise the database.**
   ```powershell
   python tools/init_db.py
   ```
   This installs `pg_trgm` and `pgcrypto` *first*, then runs `alembic upgrade head`.
   Order matters: migrations create a GIN trigram index that fails without the
   extension.

4. **Verify.**
   ```powershell
   python tools/check_env.py
   pytest tests/unit -q
   ```

5. **Install and run the frontend.**
   ```powershell
   cd frontend
   Copy-Item .env.local.example .env.local
   npm install
   npm run dev
   ```
   Fill `.env.local` with `NEON_AUTH_BASE_URL` (the Auth URL, not the JWKS URL) and a
   `NEON_AUTH_COOKIE_SECRET` of at least 32 characters.

6. **Grant yourself access.** Sign-up is disabled at the identity provider
   (`allow_sign_up: false`), not merely hidden in the UI. Create the user in the Neon
   Console (Auth -> Users), then insert the matching `app_user_profile` row:

   ```sql
   insert into app_user_profile (id, auth_user_id, email, role, is_active, created_at, updated_at)
   values (gen_random_uuid(), '<neon_auth user id>', 'you@example.com', 'admin', true, now(), now());
   ```

   A verified token with no profile row is rejected — authentication is not authorisation.

## Expected outputs
- `python tools/check_env.py` reports no failures
- `uvicorn app.main:app --app-dir backend` serves `GET /api/health` → `{"status":"ok"}`
- `GET /api/health/ready` reports `database: ok` and both extensions installed

## Edge cases and gotchas

- **`DATABASE_URL` without `+asyncpg`** — SQLAlchemy picks the sync driver and every
  request fails with a greenlet error. The scheme must be `postgresql+asyncpg://`.
- **Neon drops idle connections.** The engine sets `pool_recycle=280` and
  `pool_pre_ping=True`. If you see random `ConnectionDoesNotExist` errors after an
  idle period, check those settings survived.
- **asyncpg statement cache vs. the Neon proxy.** Server-side prepared statements
  can bind to a stale backend through a pooler. `statement_cache_size=0` is set
  deliberately — do not "optimise" it away.
- **`alembic upgrade head` before extensions exist** fails on the trigram index.
  Use `tools/init_db.py` rather than calling alembic directly on a fresh database.
- **Connection hangs, then times out, but the database is fine.** Neon publishes both
  A and AAAA records. If the local network has no working IPv6 route, Python resolves
  the AAAA record first and every connection blocks for the full socket timeout (~60s)
  before falling back to IPv4 — which reads exactly like "the database is down".

  Diagnose:
  ```powershell
  python tools/check_net.py
  ```
  If it reports IPv4 reachable and IPv6 failing, set `DB_PREFER_IPV4=true` in `.env`.
  That installs an IPv4-preferring resolver (`app/core/net.py`) before any engine is
  created. It is opt-in because on an IPv6-only network it would be actively wrong.

  Confirmed on this machine 2026-08-25: IPv4 connected in 0.1s, IPv6 timed out at 10s.

- **Windows + `pip install` outside the venv** silently installs to the user site
  directory and the app then imports the wrong versions. If imports behave oddly,
  confirm with `python -c "import sys; print(sys.prefix)"` — it must point at `.venv`.

## Related
- [chunking_policy.md](chunking_policy.md) — the token-budget contract
- [PROJECT.md](../PROJECT.md) §3 (environment), §12 (data model)
