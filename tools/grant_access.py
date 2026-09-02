"""Grant a Neon Auth account access to LedgerLens (WAT layer 3).

**This is the bootstrap tool.** Access is deliberately two-sided: signing in
proves *who* you are, but an `app_user_profile` row is what says you may use
this system at all, and only an admin can create one. That leaves a
chicken-and-egg on a fresh install — the `/api/admin/users` endpoint needs an
admin, and there is no admin yet. This tool is the way in, and after the first
admin exists everything else can be done from the Admin page in the UI.

Registration is closed at the identity provider (`allow_sign_up` is false), so
the account itself must already exist. Create it in the Neon Console under
**Auth → Users**, then run this.

Usage (with the venv activated):

    python tools/grant_access.py --list                     # who exists, both sides
    python tools/grant_access.py --email you@example.com --role admin
    python tools/grant_access.py --auth-user-id abc123 --role approver
    python tools/grant_access.py --email you@example.com --revoke

Re-running for an account that already has a profile updates its role rather
than failing, so this is safe to repeat.

Note the type seam: `neon_auth."user".id` is a native Postgres `uuid`, while
`app_user_profile.auth_user_id` is `varchar` — it holds the JWT `sub` claim,
which arrives over the wire as a string. Every query here casts with `::text` so
Python only ever sees the string form. Without that, asyncpg hands back a
`UUID` object and comparing it to the varchar column raises a `DataError`.
"""

from __future__ import annotations

import argparse

from sqlalchemy import select, text

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path.
from _common import die, field, heading, run
from app.db.enums import UserRole
from app.db.models import UserProfile
from app.db.session import session_scope


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--list", action="store_true", help="show all accounts and profiles")
    parser.add_argument("--email", help="Neon Auth account email to grant access to")
    parser.add_argument(
        "--auth-user-id",
        help="the account's Neon Auth id (the JWT `sub` claim), if you know it",
    )
    parser.add_argument(
        "--role",
        choices=[r.value for r in UserRole],
        default=UserRole.ADMIN.value,
        help="role to grant (default: admin, because the first grant has to be one)",
    )
    parser.add_argument("--revoke", action="store_true", help="deactivate instead of granting")
    return parser.parse_args()


async def list_accounts() -> int:
    """Show both sides of the access question, side by side.

    The two tables answer different questions and it is easy to look at one and
    conclude the wrong thing: `neon_auth.user` is *who can sign in*,
    `app_user_profile` is *who may use LedgerLens*. An account in the first with
    no row in the second signs in successfully and then sees nothing.
    """
    async with session_scope() as session:
        auth_users = (
            await session.execute(
                text(
                    'SELECT id::text, email, name, banned FROM neon_auth."user" '
                    'ORDER BY "createdAt"'
                )
            )
        ).all()
        profiles = {
            p.auth_user_id: p
            for p in (await session.execute(select(UserProfile))).scalars()
        }

    heading("Neon Auth accounts (who can sign in)")
    if not auth_users:
        print("  none — create one in the Neon Console under Auth → Users.")
        print("  Sign-up is disabled at the provider, so it cannot be done from the app.")
    for user_id, email, name, banned in auth_users:
        profile = profiles.get(user_id)
        access = (
            f"{profile.role}{'' if profile.is_active else ' (revoked)'}"
            if profile
            else "NO ACCESS — run this tool to grant it"
        )
        print(f"\n  {email or '(no email)'}{'  [BANNED]' if banned else ''}")
        field("name", name or "—", 14)
        field("auth user id", user_id, 14)
        field("ledgerlens", access, 14)

    orphaned = [p for auth_id, p in profiles.items() if auth_id not in {u[0] for u in auth_users}]
    if orphaned:
        heading("Profiles with no matching Neon Auth account")
        for profile in orphaned:
            print(f"  {profile.email or profile.auth_user_id} — {profile.role}")

    print()
    return 0


async def main() -> int:
    args = parse_args()

    if args.list:
        return await list_accounts()

    if not args.email and not args.auth_user_id:
        die("give --email or --auth-user-id, or --list to see what exists")

    async with session_scope() as session:
        # Resolve the account. Matching on email is the humane path; the auth id
        # is authoritative and is what actually gets stored, because an email can
        # be changed at the provider while the `sub` claim cannot.
        if args.auth_user_id:
            row = (
                await session.execute(
                    text(
                        'SELECT id::text, email, name FROM neon_auth."user" '
                        'WHERE id::text = :id'
                    ),
                    {"id": args.auth_user_id},
                )
            ).first()
        else:
            row = (
                await session.execute(
                    text(
                        'SELECT id::text, email, name FROM neon_auth."user" '
                        'WHERE lower(email) = :em'
                    ),
                    {"em": args.email.lower()},
                )
            ).first()

        if row is None:
            die(
                f"No Neon Auth account for {args.email or args.auth_user_id!r}. "
                "Create it in the Neon Console (Auth → Users) first — sign-up is "
                "disabled at the provider, so the app cannot create it. "
                "Run with --list to see what exists."
            )

        auth_user_id, email, name = row
        profile = (
            await session.execute(
                select(UserProfile).where(UserProfile.auth_user_id == auth_user_id)
            )
        ).scalar_one_or_none()

        if args.revoke:
            if profile is None:
                die(f"{email} has no LedgerLens profile to revoke")
            profile.is_active = False
            action = "revoked"
        elif profile is None:
            profile = UserProfile(
                auth_user_id=auth_user_id,
                email=email,
                display_name=name,
                role=UserRole(args.role),
                is_active=True,
            )
            session.add(profile)
            action = "granted"
        else:
            profile.role = UserRole(args.role)
            profile.is_active = True
            profile.email = email or profile.email
            profile.display_name = name or profile.display_name
            action = "updated"

        heading(f"Access {action}")
        field("email", email or "—")
        field("auth user id", auth_user_id)
        field("role", args.role if not args.revoke else str(profile.role))
        field("active", profile.is_active)

    print("\nSign in at http://localhost:3000 — the role takes effect on the next request.\n")
    return 0


if __name__ == "__main__":
    run(main)
