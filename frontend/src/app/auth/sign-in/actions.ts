"use server";

import { headers } from "next/headers";
import { redirect } from "next/navigation";

import { auth } from "@/lib/auth/server";

import { MIN_PASSWORD_LENGTH, OTP_TTL_SECONDS } from "./constants";

/**
 * Sign-in and password-reset server actions.
 *
 * There is deliberately no sign-up action: accounts are provisioned by an
 * administrator in the Neon Console, and `allow_sign_up` is disabled at the
 * identity provider itself.
 *
 * The reset flow is email-OTP rather than a reset link, because this Neon Auth
 * instance has `email_verification_method: "otp"` and no magic-link plugin. It
 * doubles as the way a *newly provisioned* account gets its first password: the
 * console creates the user and a `credential` account row but leaves
 * `password` NULL, and `/email-otp/reset-password` sets it rather than requiring
 * an existing one. So "Forgot password" is also "Set my password".
 *
 * The OTP is what makes this safe. Without it, letting an account with no
 * password set one would be unauthenticated account takeover — anyone who knew
 * an admin's email address could claim it. Receiving the code proves the caller
 * controls the mailbox.
 */

const AUTH_BASE = process.env.NEON_AUTH_BASE_URL;

/**
 * Better Auth rejects `/email-otp/reset-password` with `MISSING_ORIGIN` unless the
 * request carries an `Origin` header ("Origin header is required when callbackURL
 * is not an absolute URL"). A server-side `fetch` sends none, so we forward the
 * origin of the request that triggered the action. Deriving it from the incoming
 * headers rather than hardcoding means dev and production both work — but a
 * deployed domain must also be added to Neon Auth's `trusted_origins`
 * (`allow_localhost` already covers development).
 */
async function requestOrigin(): Promise<string> {
  const incoming = await headers();
  const origin = incoming.get("origin");
  if (origin) return origin;

  const host = incoming.get("host") ?? "localhost:3000";
  const proto = incoming.get("x-forwarded-proto") ?? (host.startsWith("localhost") ? "http" : "https");
  return `${proto}://${host}`;
}

export type SignInState = { error: string } | null;
export type RequestCodeState = { error: string } | { sent: true; email: string } | null;
export type ResetState = { error: string } | null;

async function authPost(
  path: string,
  body: Record<string, unknown>,
): Promise<{ ok: true } | { ok: false; message: string }> {
  if (!AUTH_BASE) {
    return { ok: false, message: "Auth is not configured (NEON_AUTH_BASE_URL is unset)." };
  }

  let response: Response;
  try {
    response = await fetch(`${AUTH_BASE}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Origin: await requestOrigin(),
      },
      body: JSON.stringify(body),
      cache: "no-store",
    });
  } catch {
    return { ok: false, message: "Could not reach the authentication service." };
  }

  if (response.ok) return { ok: true };

  // Better Auth error bodies are `{ message, code }`.
  const detail = await response.json().catch(() => null);
  return {
    ok: false,
    message:
      typeof detail?.message === "string" && detail.message
        ? detail.message
        : `The request failed (${response.status}).`,
  };
}

/** Sign in with an existing password. */
export async function signInWithEmail(
  _prevState: SignInState,
  formData: FormData,
): Promise<SignInState> {
  const email = (formData.get("email") as string | null)?.trim();
  const password = formData.get("password") as string | null;

  if (!email || !password) {
    return { error: "Enter both your email address and password." };
  }

  const { error } = await auth.signIn.email({ email, password });

  if (error) {
    // Deliberately generic: distinguishing "no such user" from "wrong password"
    // hands an attacker a way to enumerate valid accounts.
    return {
      error:
        "That email and password combination was not recognised. If you have never set a " +
        "password, use “Forgot password?” below.",
    };
  }

  redirect("/");
}

/** Email a 6-digit code that authorises setting a new password. */
export async function requestResetCode(
  _prevState: RequestCodeState,
  formData: FormData,
): Promise<RequestCodeState> {
  const email = (formData.get("email") as string | null)?.trim();
  if (!email) return { error: "Enter your email address." };

  const result = await authPost("/forget-password/email-otp", { email });

  // A wrong or unknown address is reported as success on purpose — the response
  // must not reveal which addresses have accounts. An address with no account
  // simply never receives a code, and no code means no reset.
  if (!result.ok) return { error: result.message };

  return { sent: true, email };
}

/**
 * Verify the code, set the password, and sign in — so the user lands in the app
 * rather than being bounced back to a login form they just proved themselves at.
 */
export async function resetPassword(
  _prevState: ResetState,
  formData: FormData,
): Promise<ResetState> {
  const email = (formData.get("email") as string | null)?.trim();
  const otp = (formData.get("otp") as string | null)?.trim();
  const password = formData.get("password") as string | null;
  const confirm = formData.get("confirm") as string | null;

  if (!email || !otp || !password) {
    return { error: "Enter the code from your email and a new password." };
  }
  if (password !== confirm) {
    return { error: "The two passwords do not match." };
  }
  if (password.length < MIN_PASSWORD_LENGTH) {
    return { error: `Use at least ${MIN_PASSWORD_LENGTH} characters.` };
  }

  const reset = await authPost("/email-otp/reset-password", { email, otp, password });
  if (!reset.ok) {
    return {
      error:
        `${reset.message} Codes expire after ${Math.round(OTP_TTL_SECONDS / 60)} minutes — ` +
        "request a new one if yours has gone stale.",
    };
  }

  const { error } = await auth.signIn.email({ email, password });
  if (error) {
    // The password *was* changed; only the convenience sign-in failed. Say so,
    // rather than implying the reset did not happen and inviting a second one.
    return {
      error: "Your password was updated, but signing in failed. Try signing in with it now.",
    };
  }

  redirect("/");
}
