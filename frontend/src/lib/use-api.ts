"use client";

import { useCallback } from "react";

import { authClient } from "@/lib/auth/client";
import { apiFetch } from "@/lib/api";

/**
 * Calls the FastAPI backend with a fresh Neon Auth JWT.
 *
 * Tokens expire in 15 minutes, so we fetch one per call rather than caching —
 * `authClient.token()` reuses the live session cookie and is cheap. The backend
 * verifies the signature against the Neon Auth JWKS; the session cookie itself
 * belongs to the Next.js origin and cannot authenticate a cross-origin request.
 */
export function useAuthedFetch() {
  return useCallback(
    async <T,>(
      path: string,
      options: Omit<Parameters<typeof apiFetch<T>>[1], "accessToken"> = {},
    ): Promise<T> => {
      const { data, error } = await authClient.token();
      if (error || !data?.token) {
        throw new Error("Could not obtain an access token — try signing in again.");
      }
      return apiFetch<T>(path, { ...options, accessToken: data.token });
    },
    [],
  );
}
