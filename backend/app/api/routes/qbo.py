"""QuickBooks connection management (PROJECT.md §9, §10).

The OAuth callback is the one endpoint here that cannot require a Bearer token —
Intuit redirects the user's browser to it, and a browser redirect carries no
Authorization header. It is protected instead by the `state` parameter, which is
generated when the connect URL is issued, stored server-side, and must come back
unchanged. Without that check anyone who can reach the callback could bind an
arbitrary QuickBooks company to this installation.

The pending-state store is in-process and short-lived on purpose: a connect flow
that takes longer than ten minutes should be restarted, and there is no reason to
persist a CSRF nonce across a deploy.
"""

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from app.api.deps import AdminDep, CurrentUserDep, SessionDep
from app.api.schemas import QBOConnectOut, QBOStatusOut
from app.core import audit
from app.core.config import settings
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.enums import JobType
from app.db.models import GLAccount, QBOConnection, Vendor
from app.quickbooks import oauth, sync
from app.workers import queue

log = get_logger(__name__)

router = APIRouter(prefix="/qbo", tags=["quickbooks"])

# state -> (issued_at, auth_user_id). Entries expire; see `_purge_expired`.
_PENDING_STATES: dict[str, tuple[float, str]] = {}
_STATE_TTL_SECONDS = 600


def _purge_expired() -> None:
    cutoff = time.monotonic() - _STATE_TTL_SECONDS
    for state, (issued_at, _) in list(_PENDING_STATES.items()):
        if issued_at < cutoff:
            _PENDING_STATES.pop(state, None)


@router.get("/status", response_model=QBOStatusOut)
async def status(session: SessionDep, _user: CurrentUserDep) -> QBOStatusOut:
    connection = await oauth.active_connection(session)
    if connection is None:
        return QBOStatusOut(connected=False)

    vendor_count = (
        await session.execute(
            select(func.count(Vendor.id)).where(Vendor.realm_id == connection.realm_id)
        )
    ).scalar_one()
    account_count = (
        await session.execute(
            select(func.count(GLAccount.id)).where(GLAccount.realm_id == connection.realm_id)
        )
    ).scalar_one()

    return QBOStatusOut(
        connected=True,
        realm_id=connection.realm_id,
        company_name=connection.company_name,
        environment=connection.environment,
        home_currency=connection.home_currency,
        multicurrency_enabled=connection.multicurrency_enabled,
        last_masters_sync_at=connection.last_masters_sync_at,
        access_expires_at=connection.access_expires_at,
        vendor_count=vendor_count,
        account_count=account_count,
    )


@router.get("/connect", response_model=QBOConnectOut)
async def connect(user: AdminDep) -> QBOConnectOut:
    """Issue the Intuit consent URL and remember the CSRF state."""
    settings.require("qbo_client_id", "qbo_client_secret", "qbo_redirect_uri")

    _purge_expired()
    url, state = oauth.authorize_url()
    _PENDING_STATES[state] = (time.monotonic(), user.auth_user_id)

    log.info("qbo.connect_initiated", user=user.auth_user_id)
    return QBOConnectOut(authorize_url=url, state=state)


@router.get("/callback")
async def callback(
    session: SessionDep,
    code: Annotated[str | None, Query()] = None,
    realmId: Annotated[str | None, Query()] = None,  # noqa: N803 - Intuit's parameter name
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Intuit's redirect target.

    Unauthenticated by necessity — a browser redirect carries no Bearer token —
    so `state` is the only thing standing between this endpoint and an attacker
    binding their own QuickBooks company to this installation. It is verified
    before anything is written.
    """
    frontend = settings.cors_origin_list[0] if settings.cors_origin_list else "http://localhost:3000"

    if error:
        log.warning("qbo.callback_error", error=error)
        return RedirectResponse(f"{frontend}/settings?qbo_error={error}")

    if not code or not realmId:
        return RedirectResponse(f"{frontend}/settings?qbo_error=missing_code")

    _purge_expired()
    if not state or state not in _PENDING_STATES:
        # Either forged, or the flow was started more than ten minutes ago.
        log.warning("qbo.callback_bad_state", has_state=bool(state))
        return RedirectResponse(f"{frontend}/settings?qbo_error=invalid_state")

    _issued_at, initiated_by = _PENDING_STATES.pop(state)

    try:
        tokens = await oauth.exchange_code(code)
    except Exception as exc:
        log.error("qbo.token_exchange_failed", error=str(exc))
        return RedirectResponse(f"{frontend}/settings?qbo_error=token_exchange_failed")

    await oauth.save_connection(session, realm_id=realmId, tokens=tokens)
    await session.flush()

    # Pull company profile and masters straight away: an empty vendor list makes
    # every invoice fail matching, which looks like a bug rather than a setup step.
    try:
        await sync.sync_company_profile(session, realm_id=realmId)
    except Exception as exc:
        log.warning("qbo.profile_sync_failed", error=str(exc))

    await queue.enqueue(
        session,
        JobType.SYNC_QBO_MASTERS,
        {"realm_id": realmId, "full": True},
        dedupe_key=_sync_dedupe_key(realmId, full=True),
        priority=10,
    )

    await audit.record(
        session,
        actor=initiated_by,
        action="qbo.connected",
        entity_type="qbo_connection",
        entity_id=realmId,
        after={"realm_id": realmId, "environment": settings.qbo_environment},
    )

    log.info("qbo.connected", realm_id=realmId, user=initiated_by)
    return RedirectResponse(f"{frontend}/settings?qbo_connected=1")


@router.post("/sync")
async def trigger_sync(
    session: SessionDep,
    user: AdminDep,
    full: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Queue a master-data sync. `full=true` forces a complete reconcile."""
    connection = await oauth.active_connection(session)
    if connection is None:
        raise NotFoundError("No QuickBooks company is connected.")

    mode = "full" if full else "incremental"
    job = await queue.enqueue(
        session,
        JobType.SYNC_QBO_MASTERS,
        {"realm_id": connection.realm_id, "full": full},
        # A full sync is a full sync however it was asked for, so this is the same
        # key the connect callback uses. Pressing *Sync* moments after connecting
        # used to enqueue a second, identical reconcile under `…:initial`, and the
        # two raced each other into a unique-constraint violation.
        dedupe_key=_sync_dedupe_key(connection.realm_id, full=full),
        priority=20,
    )

    log.info(
        "qbo.sync_queued",
        realm_id=connection.realm_id, full=full,
        user=user.auth_user_id, deduped=job is None,
    )
    # `queued: false` is not a failure — it means a sync for this realm is already
    # queued or running, which is what the caller wanted to happen anyway.
    return {
        "queued": job is not None,
        "realm_id": connection.realm_id,
        "mode": mode,
        "message": (
            f"A {mode} sync is already in progress."
            if job is None
            else f"A {mode} sync has been queued."
        ),
    }


def _sync_dedupe_key(realm_id: str, *, full: bool) -> str:
    """One key per (realm, mode), so redundant requests collapse into one job."""
    return f"sync:{realm_id}:{'full' if full else 'incremental'}"


@router.delete("/connection")
async def disconnect(session: SessionDep, user: AdminDep) -> dict[str, Any]:
    """Revoke the tokens at Intuit and deactivate the local connection."""
    connection = await oauth.active_connection(session)
    if connection is None:
        raise NotFoundError("No QuickBooks company is connected.")

    realm_id = connection.realm_id
    await oauth.disconnect(session, realm_id)

    await audit.record(
        session,
        actor=user.auth_user_id,
        action="qbo.disconnected",
        entity_type="qbo_connection",
        entity_id=realm_id,
    )

    log.info("qbo.disconnected", realm_id=realm_id, user=user.auth_user_id)
    return {"disconnected": True, "realm_id": realm_id}


@router.post("/reconnect")
async def reconnect(session: SessionDep, user: AdminDep) -> QBOConnectOut:
    """Re-authorise an expired connection without losing its history.

    Separate from `/connect` only so the UI can offer a distinct call to action
    when a refresh token has expired; the flow is identical.
    """
    existing = (
        await session.execute(select(QBOConnection).order_by(QBOConnection.created_at.desc()))
    ).scalars().first()
    if existing is None:
        raise NotFoundError("There is no QuickBooks connection to re-authorise.")

    return await connect(user)


@router.get("/environment")
async def environment(_user: CurrentUserDep) -> dict[str, Any]:
    """What this installation is pointed at — sandbox or production.

    Surfaced in the UI because pushing a real bill into a sandbox (or worse, a
    test bill into production) is an expensive mistake to discover late.
    """
    if not settings.qbo_client_id:
        raise ValidationError("QuickBooks is not configured on this server.")
    return {
        "environment": settings.qbo_environment,
        "api_base": settings.qbo_api_base,
        "redirect_uri": settings.qbo_redirect_uri,
        "minor_version": settings.qbo_minor_version,
    }
