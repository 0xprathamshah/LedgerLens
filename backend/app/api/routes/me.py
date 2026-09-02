"""Who the caller is, as far as LedgerLens is concerned.

A verified Neon Auth token says *which account* is calling. It does not say what
that account may do here — the role lives in `app_user_profile`, which only an
admin can write. The frontend needs the answer to decide what to render (an
admin nav entry, an Approve button, a read-only review screen), so this endpoint
exists to hand it over.

The UI's use of this is presentation only. Every mutating route re-derives the
role server-side through `ApproverDep` / `AdminDep`, so hiding a button is a
courtesy and never the control — a viewer who calls `POST /approve` directly
still gets a 403.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUserDep
from app.api.schemas import ApiModel

router = APIRouter(tags=["me"])


class MeOut(ApiModel):
    auth_user_id: str
    email: str | None = None
    display_name: str | None = None
    role: str
    can_approve: bool
    is_admin: bool


@router.get("/me", response_model=MeOut)
async def me(user: CurrentUserDep) -> MeOut:
    """The caller's profile and effective permissions.

    Reaching this route at all already proves the token verified *and* that an
    admin has granted an `app_user_profile` row — `get_current_user` raises
    otherwise. So a 200 here is the UI's signal that the account is fully
    provisioned, not merely signed in.
    """
    from app.db.enums import UserRole

    return MeOut(
        auth_user_id=user.auth_user_id,
        email=user.email,
        display_name=user.display_name,
        role=str(user.role),
        can_approve=user.has_at_least(UserRole.APPROVER),
        is_admin=user.has_at_least(UserRole.ADMIN),
    )
