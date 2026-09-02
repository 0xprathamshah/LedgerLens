"""Admin: user provisioning and the audit trail (PROJECT.md §10).

**There is no sign-up anywhere in this system.** Neon Auth has `allow_sign_up`
disabled at the identity provider, and access here needs a second, separate grant
— an `app_user_profile` row that only an admin can create. A verified token with
no profile is authenticated but not authorised, and gets a 403.

That means provisioning is a two-step process by design:

1. An admin creates the user in the Neon Console (Auth → Users).
2. An admin grants them a role here, using the `auth_user_id` from step 1.

The split is deliberate: identity and authorisation are different decisions, and
one system compromised should not hand over both.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.api.deps import AdminDep, SessionDep
from app.api.schemas import UserProfileCreate, UserProfileOut, UserProfilePatch
from app.core import audit
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.enums import UserRole
from app.db.models import AuditLog, UserProfile

log = get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/users", response_model=list[UserProfileOut])
async def list_users(session: SessionDep, _admin: AdminDep) -> list[UserProfileOut]:
    rows = (
        await session.execute(select(UserProfile).order_by(UserProfile.created_at))
    ).scalars()
    return [_to_out(row) for row in rows]


@router.post("/users", response_model=UserProfileOut, status_code=201)
async def create_user(
    body: UserProfileCreate, session: SessionDep, admin: AdminDep
) -> UserProfileOut:
    """Grant an existing Neon Auth user access to LedgerLens.

    This does not create an identity — it authorises one that already exists.
    `auth_user_id` is the `sub` claim from Neon Auth, copied from the Neon Console.
    """
    role = _parse_role(body.role)

    existing = (
        await session.execute(
            select(UserProfile).where(UserProfile.auth_user_id == body.auth_user_id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"{body.auth_user_id} already has a LedgerLens profile.")

    profile = UserProfile(
        auth_user_id=body.auth_user_id,
        email=body.email,
        display_name=body.display_name,
        role=role,
        is_active=True,
    )
    session.add(profile)
    await session.flush()

    await audit.record(
        session,
        actor=admin.auth_user_id,
        action="user.granted_access",
        entity_type="app_user_profile",
        entity_id=profile.id,
        after={"auth_user_id": body.auth_user_id, "role": str(role)},
    )

    log.info(
        "admin.user_created",
        auth_user_id=body.auth_user_id, role=str(role), by=admin.auth_user_id,
    )
    return _to_out(profile)


@router.patch("/users/{profile_id}", response_model=UserProfileOut)
async def update_user(
    profile_id: uuid.UUID,
    body: UserProfilePatch,
    session: SessionDep,
    admin: AdminDep,
) -> UserProfileOut:
    profile = await session.get(UserProfile, profile_id)
    if profile is None:
        raise NotFoundError(f"No user profile {profile_id}")

    before = {"role": str(profile.role), "is_active": profile.is_active}

    if body.role is not None:
        new_role = _parse_role(body.role)
        # Refuse to strip the last admin: an installation with no admin cannot
        # grant anyone the admin role back, and recovery means editing the
        # database by hand.
        if profile.role is UserRole.ADMIN and new_role is not UserRole.ADMIN:
            await _assert_not_last_admin(session, profile.id)
        profile.role = new_role

    if body.is_active is not None:
        if not body.is_active and profile.role is UserRole.ADMIN:
            await _assert_not_last_admin(session, profile.id)
        profile.is_active = body.is_active

    if body.display_name is not None:
        profile.display_name = body.display_name

    await audit.record(
        session,
        actor=admin.auth_user_id,
        action="user.updated",
        entity_type="app_user_profile",
        entity_id=profile.id,
        before=before,
        after={"role": str(profile.role), "is_active": profile.is_active},
    )

    log.info("admin.user_updated", profile_id=str(profile_id), by=admin.auth_user_id)
    return _to_out(profile)


@router.delete("/users/{profile_id}", status_code=204)
async def revoke_user(
    profile_id: uuid.UUID, session: SessionDep, admin: AdminDep
) -> None:
    """Revoke LedgerLens access.

    Deactivates rather than deletes: audit rows reference the actor, and a
    deleted profile would leave "who approved this bill" unanswerable.
    """
    profile = await session.get(UserProfile, profile_id)
    if profile is None:
        raise NotFoundError(f"No user profile {profile_id}")

    if profile.role is UserRole.ADMIN:
        await _assert_not_last_admin(session, profile.id)

    profile.is_active = False

    await audit.record(
        session,
        actor=admin.auth_user_id,
        action="user.revoked",
        entity_type="app_user_profile",
        entity_id=profile.id,
        before={"is_active": True},
        after={"is_active": False},
    )
    log.info("admin.user_revoked", profile_id=str(profile_id), by=admin.auth_user_id)


async def _assert_not_last_admin(session, profile_id: uuid.UUID) -> None:
    from sqlalchemy import func

    remaining = (
        await session.execute(
            select(func.count(UserProfile.id)).where(
                UserProfile.role == UserRole.ADMIN,
                UserProfile.is_active.is_(True),
                UserProfile.id != profile_id,
            )
        )
    ).scalar_one()
    if remaining == 0:
        raise ConflictError(
            "This is the only active admin. Promote another user first, "
            "otherwise nobody can administer this installation."
        )


def _parse_role(raw: str) -> UserRole:
    try:
        return UserRole(raw)
    except ValueError:
        valid = ", ".join(r.value for r in UserRole)
        raise ValidationError(f"Unknown role {raw!r}. Expected one of: {valid}.") from None


def _to_out(profile: UserProfile) -> UserProfileOut:
    return UserProfileOut(
        id=profile.id,
        auth_user_id=profile.auth_user_id,
        email=profile.email,
        display_name=profile.display_name,
        role=str(profile.role),
        is_active=profile.is_active,
        last_seen_at=profile.last_seen_at,
        created_at=profile.created_at,
    )


@router.get("/audit")
async def list_audit(
    session: SessionDep,
    _admin: AdminDep,
    entity_type: Annotated[str | None, Query()] = None,
    entity_id: Annotated[str | None, Query()] = None,
    actor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    """The answer to "who changed this"."""
    query = select(AuditLog).order_by(AuditLog.at.desc()).limit(limit).offset(offset)

    if entity_type:
        query = query.where(AuditLog.entity_type == entity_type)
    if entity_id:
        query = query.where(AuditLog.entity_id == entity_id)
    if actor:
        query = query.where(AuditLog.actor == actor)

    return [
        {
            "id": str(row.id),
            "at": row.at.isoformat(),
            "actor": row.actor,
            "action": row.action,
            "entity_type": row.entity_type,
            "entity_id": row.entity_id,
            "before": row.before,
            "after": row.after,
        }
        for row in (await session.execute(query)).scalars()
    ]
