"""Audit trail (PROJECT.md §10).

Financial systems need an answer to "who changed this, and to what". Every state
transition and every human decision lands here, append-only.

Two rules the callers rely on:

* **`before`/`after` are scrubbed.** An audit row is a record of *what changed*,
  not a second copy of the invoice. Nothing goes in that could not appear in a
  log line — no raw LLM payloads, no full page text.
* **Writing an audit row never fails the operation it describes.** A broken audit
  write must not roll back an approved invoice. Failures are logged loudly and
  swallowed; the alternative is a system that stops working because its diary
  jammed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import AuditLog

log = get_logger(__name__)

# Actor used when the pipeline acts on its own rather than on a human's behalf.
SYSTEM_ACTOR = "system:pipeline"

# Never copied into an audit row.
_EXCLUDED_FIELDS = {"raw_json", "markdown", "content", "prompt", "access_token_enc",
                    "refresh_token_enc", "request_payload", "response_payload"}

# Values longer than this are truncated; an audit row is a summary.
_MAX_VALUE_LENGTH = 500


def scrub(data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop sensitive keys and cap value sizes."""
    if data is None:
        return None
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in _EXCLUDED_FIELDS:
            continue
        if isinstance(value, (dict, list)):
            rendered = str(value)
            out[key] = rendered[:_MAX_VALUE_LENGTH]
        elif isinstance(value, str) and len(value) > _MAX_VALUE_LENGTH:
            out[key] = value[:_MAX_VALUE_LENGTH] + "…"
        elif isinstance(value, (uuid.UUID, datetime)):
            out[key] = str(value)
        else:
            out[key] = value
    return out


async def record(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    entity_type: str,
    entity_id: str | uuid.UUID,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> None:
    """Append one audit row. Never raises."""
    try:
        session.add(
            AuditLog(
                at=datetime.now(UTC),
                actor=actor[:128],
                action=action[:64],
                entity_type=entity_type[:64],
                entity_id=str(entity_id)[:64],
                before=scrub(before),
                after=scrub(after),
                ip_address=ip_address[:64] if ip_address else None,
            )
        )
    except Exception as exc:
        # A failed audit write must never roll back the change it describes.
        log.error(
            "audit.write_failed",
            action=action, entity_type=entity_type, entity_id=str(entity_id),
            error=str(exc),
        )


async def record_status_change(
    session: AsyncSession,
    *,
    actor: str,
    entity_type: str,
    entity_id: str | uuid.UUID,
    old_status: str | None,
    new_status: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Convenience wrapper for the most common audit event."""
    await record(
        session,
        actor=actor,
        action=f"{entity_type}.status_changed",
        entity_type=entity_type,
        entity_id=entity_id,
        before={"status": old_status},
        after={"status": new_status, **(detail or {})},
    )
