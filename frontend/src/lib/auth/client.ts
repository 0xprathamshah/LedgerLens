"use client";

import { createAuthClient } from "@neondatabase/auth/next";

/**
 * Browser-side auth client.
 *
 * Also the source of the JWT used to call the FastAPI backend: `authClient.token()`
 * returns a short-lived (15 min) EdDSA token that the backend verifies against the
 * Neon Auth JWKS. Session cookies are HTTP-only and belong to the Next.js origin,
 * so they cannot be used to authenticate a cross-origin API call.
 */
export const authClient = createAuthClient();
