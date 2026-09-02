/**
 * Shared between the sign-in page and its server actions.
 *
 * These live here rather than in `actions.ts` because a `"use server"` module may
 * only export async functions. Exporting a plain `const` from one does not just
 * fail for that binding — it invalidates the whole module, and every action in it
 * silently becomes unimportable ("The module has no exports at all"). Type
 * exports are fine, since they are erased before that rule is applied.
 */

/** Better Auth's default minimum password length. */
export const MIN_PASSWORD_LENGTH = 8;

/**
 * How long an emailed code stays valid, observed on this Neon Auth instance:
 * `expiresAt - createdAt` on `neon_auth.verification` is exactly 300s.
 */
export const OTP_TTL_SECONDS = 300;
