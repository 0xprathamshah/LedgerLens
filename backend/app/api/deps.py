"""Request dependencies: authentication and role checks (PROJECT.md §10).

Neon Managed Better Auth owns identity. Every request's JWT is verified
server-side against the project's JWKS — signature (EdDSA/Ed25519), issuer,
audience and expiry. Claims arriving from the client are never trusted.

There is **no sign-up path anywhere in this API**. Users are provisioned manually,
and `allow_sign_up` is disabled in the Neon Auth project config, so registration is
closed at the identity provider too — not just hidden in our UI.

Note that a verified token is still not access: the caller must also have an
`app_user_profile` row. Authentication answers "who are you"; authorisation is a
separate, explicit grant.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlparse

import jwt
from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AuthenticationError, AuthorizationError
from app.core.jwks import get_jwks_cache
from app.core.logging import get_logger
from app.db.enums import UserRole
from app.db.models import UserProfile
from app.db.session import get_db

log = get_logger(__name__)

_ROLE_RANK = {UserRole.VIEWER: 0, UserRole.APPROVER: 1, UserRole.ADMIN: 2}

# Neon Managed Better Auth signs with EdDSA (Ed25519) and expires tokens in 15 min.
_ALGORITHMS = ["EdDSA"]


@dataclass(frozen=True, slots=True)
class CurrentUser:
    auth_user_id: str
    email: str | None
    role: UserRole
    display_name: str | None = None

    def has_at_least(self, role: UserRole) -> bool:
        return _ROLE_RANK[self.role] >= _ROLE_RANK[role]


def _auth_origin() -> str:
    """Issuer and audience are the *origin* of the Neon Auth base URL.

    e.g. base URL `https://ep-x.neonauth.../neondb/auth` → origin
    `https://ep-x.neonauth...`. Getting this wrong is the most common cause of
    tokens being rejected.
    """
    parsed = urlparse(settings.neon_auth_base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _jwks_url() -> str:
    return settings.neon_auth_jwks_url or f"{settings.neon_auth_base_url.rstrip('/')}/.well-known/jwks.json"


async def decode_token(token: str) -> dict[str, Any]:
    settings.require("neon_auth_base_url")

    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("Malformed authentication token") from exc

    kid = header.get("kid")
    if not kid:
        raise AuthenticationError("Token header has no key id")

    key = await get_jwks_cache(_jwks_url()).get_key(kid)
    origin = _auth_origin()

    try:
        return jwt.decode(
            token,
            key=key,
            algorithms=_ALGORITHMS,
            issuer=origin,
            audience=origin,
            options={"require": ["exp", "sub"], "verify_signature": True, "verify_exp": True},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("Session expired — please sign in again") from exc
    except jwt.InvalidTokenError as exc:
        log.warning("auth.invalid_token", error=str(exc))
        raise AuthenticationError("Invalid authentication token") from exc


def _bearer(authorization: str | None) -> str:
    if not authorization:
        raise AuthenticationError("Missing Authorization header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthenticationError("Authorization header must be 'Bearer <token>'")
    return token


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db)],
    authorization: Annotated[str | None, Header()] = None,
) -> CurrentUser:
    claims = await decode_token(_bearer(authorization))

    auth_user_id = claims.get("sub")
    if not auth_user_id:
        raise AuthenticationError("Token has no subject claim")

    if claims.get("banned") is True:
        raise AuthorizationError("This account has been suspended")

    profile = (
        await session.execute(
            select(UserProfile).where(UserProfile.auth_user_id == auth_user_id)
        )
    ).scalar_one_or_none()

    if profile is None:
        log.warning("auth.no_profile", auth_user_id=auth_user_id)
        raise AuthorizationError(
            "No LedgerLens access has been granted for this account. Contact an administrator."
        )
    if not profile.is_active:
        raise AuthorizationError("This account has been deactivated")

    profile.last_seen_at = datetime.now(UTC)
    # Keep the local mirror fresh so the UI shows current names without a join
    # against the managed neon_auth schema.
    if claims.get("email") and profile.email != claims["email"]:
        profile.email = claims["email"]
    if claims.get("name") and profile.display_name != claims["name"]:
        profile.display_name = claims["name"]

    request.state.auth_user_id = auth_user_id

    return CurrentUser(
        auth_user_id=auth_user_id,
        email=profile.email,
        role=profile.role,
        display_name=profile.display_name,
    )


def require_role(minimum: UserRole):
    """Dependency factory enforcing a minimum role."""

    async def _check(
        user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> CurrentUser:
        if not user.has_at_least(minimum):
            raise AuthorizationError(
                f"This action requires the '{minimum}' role or higher; you have '{user.role}'"
            )
        return user

    return _check


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
AdminDep = Annotated[CurrentUser, Depends(require_role(UserRole.ADMIN))]
ApproverDep = Annotated[CurrentUser, Depends(require_role(UserRole.APPROVER))]
SessionDep = Annotated[AsyncSession, Depends(get_db)]
