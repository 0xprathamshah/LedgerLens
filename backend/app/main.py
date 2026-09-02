"""FastAPI application entry point.

Run:  uvicorn app.main:app --reload --app-dir backend
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app.api.routes import (
    admin,
    batches,
    health,
    invoices,
    masters,
    me,
    metrics,
    qbo,
    review,
)
from app.core.config import settings
from app.core.errors import ConflictError, LedgerLensError
from app.core.logging import configure_logging, get_logger
from app.db.session import dispose_engine
from app.llm.openrouter import close_client
from app.parsing.llamaparse import close_client as close_llamaparse
from app.quickbooks.client import close_client as close_qbo
from app.workers.runner import Worker

configure_logging()
log = get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    log.info(
        "app.starting",
        env=settings.app_env,
        storage=settings.storage_backend,
        primary_model=settings.openrouter_primary_model,
    )

    # See `Settings.worker_embedded`: on by default so a queued job never sits
    # unclaimed just because nobody started `tools/run_worker.py` in a second
    # terminal (SUMMARY.md §12). Same `Worker` class either way — a dedicated
    # process is still supported and is what production should use instead.
    worker: Worker | None = None
    worker_task: asyncio.Task | None = None
    if settings.worker_embedded:
        worker = Worker(poll_interval=settings.worker_embedded_poll_interval_seconds)
        worker_task = asyncio.create_task(worker.run(), name="embedded-worker")
        log.info(
            "worker.embedded_started",
            concurrency=worker.concurrency,
            poll_interval=worker.poll_interval,
        )

    yield

    if worker is not None and worker_task is not None:
        worker.request_stop()
        await worker_task

    # Close every pooled client before the loop goes away, so a reload does not
    # leak sockets to OpenRouter, LlamaParse or Intuit.
    await close_client()
    await close_llamaparse()
    await close_qbo()
    await dispose_engine()
    log.info("app.stopped")


app = FastAPI(
    title="LedgerLens",
    description="Invoice → QuickBooks Bill automation",
    version="0.1.0",
    lifespan=lifespan,
    # No public schema in production.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/openapi.json",
)

# ── Middleware ────────────────────────────────────────────────────────────────
# `add_middleware` prepends, so these are listed innermost-first and the stack
# ends up: security_headers ▸ request_context ▸ CORS ▸ catch_unhandled ▸ routes.
#
# `catch_unhandled` sitting *inside* CORS is the whole point. Starlette runs the
# `Exception` handler in `ServerErrorMiddleware`, which is the outermost layer of
# all — outside `CORSMiddleware`. Any exception that reached it produced a 500
# with no `Access-Control-Allow-Origin` header, so the browser refused to read it
# and reported a CORS failure: `TypeError: Failed to fetch`, with the real error
# invisible in the console. Converting the exception to a response down here
# means the response travels back out through CORS like any other and the client
# sees the 500 it actually got.
@app.middleware("http")
async def catch_unhandled(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:  # deliberately total: nothing may escape past CORS
        return _render_error(exc)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Bind a request id to every log line emitted while handling this request."""
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        request_id=request_id, path=request.url.path, method=request.method
    )
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # The API serves JSON only; nothing here should ever execute or embed.
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    if settings.is_production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def _render_error(exc: Exception) -> JSONResponse:
    """Turn any exception into the API's error envelope.

    Shared by the exception handlers and by `catch_unhandled`, so a failure gets
    the same body whether it was raised inside a route (handled by Starlette's
    `ExceptionMiddleware`) or after it — a `yield` dependency's commit, most
    often — where only the middleware can still catch it.
    """
    if isinstance(exc, LedgerLensError):
        if exc.http_status >= 500:
            log.error("request.failed", code=exc.code, error=exc.message)
        else:
            log.info("request.rejected", code=exc.code, error=exc.message)
        return JSONResponse(status_code=exc.http_status, content={"error": exc.to_dict()})

    if isinstance(exc, IntegrityError):
        # A unique or foreign-key violation is the database refusing a write the
        # caller asked for: 409, not 500. Every such constraint is also guarded
        # in application code with a message that explains itself, so reaching
        # here means a guard was missed — worth the stack trace in the log.
        log.exception("request.integrity_error", error=str(exc))
        return JSONResponse(
            status_code=409,
            content={"error": ConflictError(_integrity_message(exc)).to_dict()},
        )

    # Never leak an internal message or stack trace to the client.
    log.exception("request.unhandled", error=str(exc))
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "An unexpected error occurred"}},
    )


# Constraint names are the only stable, safe thing in an `IntegrityError`: the
# driver's message quotes the offending row, which can be invoice data.
_CONSTRAINT_MESSAGES: dict[str, str] = {
    "uq_invoice_vendor_number": (
        "An invoice with this number already exists for this vendor. Paying it "
        "again would double-pay them."
    ),
    "document_sha256_key": "This exact file has already been uploaded.",
}


def _integrity_message(exc: IntegrityError) -> str:
    text = str(getattr(exc, "orig", exc))
    for constraint, message in _CONSTRAINT_MESSAGES.items():
        if constraint in text:
            return message
    return "That change conflicts with a record that already exists."


@app.exception_handler(LedgerLensError)
async def ledgerlens_error_handler(_: Request, exc: LedgerLensError) -> JSONResponse:
    return _render_error(exc)


@app.exception_handler(IntegrityError)
async def integrity_error_handler(_: Request, exc: IntegrityError) -> JSONResponse:
    return _render_error(exc)


@app.exception_handler(Exception)
async def unhandled_error_handler(_: Request, exc: Exception) -> JSONResponse:
    return _render_error(exc)


for _router in (
    health.router,
    me.router,
    batches.router,
    invoices.router,
    review.router,
    masters.router,
    qbo.router,
    admin.router,
    metrics.router,
):
    app.include_router(_router, prefix="/api")
