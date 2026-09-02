"""Vendor and Chart of Accounts lookups.

Read-only mirrors of QuickBooks. These power the review UI's vendor picker and
GL account picker, so search has to be good enough that a reviewer can find
"Amazon Web Services" by typing "aws" — which is exactly what the matcher's
normaliser already does, so it is reused here rather than reimplemented.

Nothing here creates a vendor. Vendors come from QuickBooks via sync, never from
LedgerLens (PROJECT.md §6).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, or_, select

from app.api.deps import CurrentUserDep, SessionDep
from app.api.schemas import GLAccountOut, VendorOut
from app.core.errors import NotFoundError
from app.db.models import GLAccount, Vendor, VendorAlias
from app.matching.vendor_matcher import normalise
from app.pipeline import stages

router = APIRouter(tags=["masters"])


@router.get("/vendors", response_model=list[VendorOut])
async def list_vendors(
    session: SessionDep,
    _user: CurrentUserDep,
    search: Annotated[str | None, Query(max_length=200)] = None,
    active_only: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[VendorOut]:
    query = select(Vendor).order_by(Vendor.display_name).limit(limit).offset(offset)

    if active_only:
        query = query.where(Vendor.active.is_(True))

    if search:
        # Match against the display name *and* the normalised form, so a search
        # for "aws" finds "Amazon Web Services" the same way the matcher does.
        pattern = f"%{search.strip()}%"
        normalised = f"%{normalise(search)}%"
        query = query.where(
            or_(
                Vendor.display_name.ilike(pattern),
                Vendor.normalized_name.ilike(normalised),
            )
        )

    vendors = list((await session.execute(query)).scalars())

    alias_counts = dict(
        (
            await session.execute(
                select(VendorAlias.vendor_id, func.count(VendorAlias.id))
                .where(VendorAlias.vendor_id.in_([v.id for v in vendors] or [uuid.uuid4()]))
                .group_by(VendorAlias.vendor_id)
            )
        ).all()
    )

    return [
        VendorOut(
            id=v.id,
            qbo_vendor_id=v.qbo_vendor_id,
            display_name=v.display_name,
            normalized_name=v.normalized_name,
            currency=v.currency,
            active=v.active,
            default_gl_account_id=v.default_gl_account_id,
            alias_count=alias_counts.get(v.id, 0),
        )
        for v in vendors
    ]


@router.get("/vendors/{vendor_id}", response_model=VendorOut)
async def get_vendor(
    vendor_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep
) -> VendorOut:
    vendor = await session.get(Vendor, vendor_id)
    if vendor is None:
        raise NotFoundError(f"No vendor {vendor_id}")

    alias_count = (
        await session.execute(
            select(func.count(VendorAlias.id)).where(VendorAlias.vendor_id == vendor_id)
        )
    ).scalar_one()

    return VendorOut(
        id=vendor.id,
        qbo_vendor_id=vendor.qbo_vendor_id,
        display_name=vendor.display_name,
        normalized_name=vendor.normalized_name,
        currency=vendor.currency,
        active=vendor.active,
        default_gl_account_id=vendor.default_gl_account_id,
        alias_count=alias_count,
    )


@router.get("/accounts", response_model=list[GLAccountOut])
async def list_accounts(
    session: SessionDep,
    _user: CurrentUserDep,
    search: Annotated[str | None, Query(max_length=200)] = None,
    postable_only: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[GLAccountOut]:
    query = select(GLAccount).order_by(GLAccount.acct_num, GLAccount.name).limit(limit)

    if postable_only:
        query = query.where(GLAccount.active.is_(True), GLAccount.is_postable.is_(True))

    if search:
        pattern = f"%{search.strip()}%"
        query = query.where(
            or_(
                GLAccount.name.ilike(pattern),
                GLAccount.fully_qualified_name.ilike(pattern),
                GLAccount.acct_num.ilike(pattern),
            )
        )

    return [
        GLAccountOut.model_validate(row, from_attributes=True)
        for row in (await session.execute(query)).scalars()
    ]


@router.get("/masters/status")
async def masters_status(session: SessionDep, _user: CurrentUserDep) -> dict[str, object]:
    """Whether matching and coding have the data they need to run at all."""
    realm_id = await stages.active_realm_id(session)

    if realm_id is None:
        return {
            "realm_id": None,
            "vendor_count": 0,
            "account_count": 0,
            "ready": False,
            "message": "No QuickBooks company is connected.",
        }

    vendor_count = (
        await session.execute(
            select(func.count(Vendor.id)).where(
                Vendor.realm_id == realm_id, Vendor.active.is_(True)
            )
        )
    ).scalar_one()
    account_count = (
        await session.execute(
            select(func.count(GLAccount.id)).where(
                GLAccount.realm_id == realm_id,
                GLAccount.active.is_(True),
                GLAccount.is_postable.is_(True),
            )
        )
    ).scalar_one()

    ready = vendor_count > 0 and account_count > 0
    return {
        "realm_id": realm_id,
        "vendor_count": vendor_count,
        "account_count": account_count,
        "ready": ready,
        "message": (
            "Ready." if ready else "Run a QuickBooks sync before processing invoices."
        ),
    }
