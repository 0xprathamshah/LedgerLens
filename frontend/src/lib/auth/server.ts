import { createNeonAuth } from "@neondatabase/auth/next/server";

/**
 * Neon Managed Better Auth — server instance.
 *
 * SIGN-IN ONLY. There is no sign-up route in this app, and `allow_sign_up` is
 * disabled in the Neon Auth project config, so registration is closed at the
 * identity provider itself rather than merely hidden in the UI. Users are created
 * manually in the Neon Console (Auth → Users).
 *
 * Provides `.handler()` for the API route, `.middleware()` for route protection,
 * and `.getSession()` for server components and actions.
 */
export const auth = createNeonAuth({
  baseUrl: process.env.NEON_AUTH_BASE_URL!,
  cookies: {
    secret: process.env.NEON_AUTH_COOKIE_SECRET!,
  },
});
