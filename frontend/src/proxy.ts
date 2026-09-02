import { auth } from "@/lib/auth/server";

/**
 * Route protection. `proxy.ts` is the Next.js 16 replacement for `middleware.ts`.
 *
 * This is a UX guard, not the security boundary — the FastAPI backend
 * independently verifies the JWT on every request, so a user who bypasses this
 * still reaches an API that refuses them.
 */
export default auth.middleware({
  loginUrl: "/auth/sign-in",
});

export const config = {
  matcher: [
    /*
     * Protect everything except:
     *  - /auth/*      (the sign-in page itself)
     *  - /api/auth/*  (the auth proxy route)
     *  - /pdfjs/*     (the PDF.js runtime — see below)
     *  - Next.js internals and static assets
     *
     * `/pdfjs/*` is the PDF.js worker, font metrics, CMaps and wasm decoders,
     * copied out of `node_modules` by `scripts/copy-pdfjs-assets.mjs`. They are
     * library code, not user data, and gating them fails in a way that is very
     * hard to read: the request 307s to the sign-in page, the browser loads that
     * HTML *as the worker script*, and PDF.js reports a syntax error in a file
     * nobody wrote. The documents themselves stay authenticated — they come from
     * the FastAPI backend with a Bearer token, never from here.
     */
    "/((?!auth|api/auth|pdfjs|_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp)$).*)",
  ],
};
