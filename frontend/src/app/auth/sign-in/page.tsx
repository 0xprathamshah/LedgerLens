"use client";

import { useActionState, useState } from "react";
import { AlertCircle, ArrowLeft, Loader2, MailCheck } from "lucide-react";

import {
  requestResetCode,
  resetPassword,
  signInWithEmail,
  type RequestCodeState,
  type ResetState,
  type SignInState,
} from "./actions";
import { OTP_TTL_SECONDS } from "./constants";

/**
 * Three steps in one page: sign in, request a code, set a new password.
 *
 * The reset path is also how a newly provisioned account gets its *first*
 * password — the Neon Console creates the user but never a credential, so
 * "Forgot password?" is the only way in for a brand-new account. The copy says
 * so, because a first-time user told to click "forgot" for a password they never
 * had will reasonably assume they are in the wrong place.
 */
type Step = "signin" | "request" | "reset";

const FIELD =
  "w-full rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink " +
  "placeholder:text-ink-faint focus:border-accent focus:outline-2 focus:outline-offset-0 " +
  "focus:outline-accent/30";

const SUBMIT =
  "flex w-full items-center justify-center gap-2 rounded-lg bg-accent px-3 py-2 text-sm " +
  "font-medium text-accent-ink transition hover:bg-accent-hover disabled:opacity-60";

export default function SignInPage() {
  const [step, setStep] = useState<Step>("signin");
  const [email, setEmail] = useState("");

  return (
    <main className="flex min-h-screen items-center justify-center bg-canvas px-6">
      <div className="w-full max-w-sm">
        <div className="mb-8 text-center">
          <h1 className="text-2xl font-semibold tracking-tight">LedgerLens</h1>
          <p className="mt-1 text-sm text-ink-muted">
            {step === "signin"
              ? "Sign in to continue"
              : step === "request"
                ? "Set or reset your password"
                : "Check your email"}
          </p>
        </div>

        <div className="rounded-xl border border-line bg-surface p-6">
          {step === "signin" && (
            <SignInForm
              email={email}
              onEmailChange={setEmail}
              onForgot={() => setStep("request")}
            />
          )}

          {step === "request" && (
            <RequestCodeForm
              email={email}
              onEmailChange={setEmail}
              onSent={(sentTo) => {
                setEmail(sentTo);
                setStep("reset");
              }}
              onBack={() => setStep("signin")}
            />
          )}

          {step === "reset" && (
            <ResetForm email={email} onBack={() => setStep("request")} />
          )}
        </div>

        <p className="mt-6 text-center text-xs text-ink-faint">
          Accounts are created by an administrator. Contact your admin if you need access.
        </p>
      </div>
    </main>
  );
}

function SignInForm({
  email,
  onEmailChange,
  onForgot,
}: {
  email: string;
  onEmailChange: (value: string) => void;
  onForgot: () => void;
}) {
  const [state, formAction, isPending] = useActionState<SignInState, FormData>(
    signInWithEmail,
    null,
  );

  return (
    <form action={formAction} className="space-y-4">
      <Field label="Email address" htmlFor="email">
        <input
          id="email"
          name="email"
          type="email"
          autoComplete="email"
          required
          value={email}
          onChange={(e) => onEmailChange(e.target.value)}
          className={FIELD}
        />
      </Field>

      <Field label="Password" htmlFor="password">
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          className={FIELD}
        />
      </Field>

      {state?.error && <ErrorNote>{state.error}</ErrorNote>}

      <button type="submit" disabled={isPending} className={SUBMIT}>
        {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
        {isPending ? "Signing in…" : "Sign in"}
      </button>

      <button
        type="button"
        onClick={onForgot}
        className="w-full text-center text-xs text-ink-muted underline-offset-2 hover:text-ink hover:underline"
      >
        Forgot password? Or setting one for the first time
      </button>
    </form>
  );
}

function RequestCodeForm({
  email,
  onEmailChange,
  onSent,
  onBack,
}: {
  email: string;
  onEmailChange: (value: string) => void;
  onSent: (email: string) => void;
  onBack: () => void;
}) {
  const [state, formAction, isPending] = useActionState<RequestCodeState, FormData>(
    async (prev, formData) => {
      const result = await requestResetCode(prev, formData);
      if (result && "sent" in result) onSent(result.email);
      return result;
    },
    null,
  );

  return (
    <form action={formAction} className="space-y-4">
      <p className="text-sm text-ink-muted">
        We&rsquo;ll email you a 6-digit code. Use this whether you have forgotten your
        password or have never set one.
      </p>

      <Field label="Email address" htmlFor="reset-email">
        <input
          id="reset-email"
          name="email"
          type="email"
          autoComplete="email"
          required
          autoFocus
          value={email}
          onChange={(e) => onEmailChange(e.target.value)}
          className={FIELD}
        />
      </Field>

      {state && "error" in state && <ErrorNote>{state.error}</ErrorNote>}

      <button type="submit" disabled={isPending} className={SUBMIT}>
        {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
        {isPending ? "Sending…" : "Email me a code"}
      </button>

      <BackButton onClick={onBack}>Back to sign in</BackButton>
    </form>
  );
}

function ResetForm({ email, onBack }: { email: string; onBack: () => void }) {
  const [state, formAction, isPending] = useActionState<ResetState, FormData>(
    resetPassword,
    null,
  );

  return (
    <form action={formAction} className="space-y-4">
      <input type="hidden" name="email" value={email} />

      <div className="flex items-start gap-2 rounded-lg border border-ok-line bg-ok-soft px-3 py-2 text-sm text-ok">
        <MailCheck className="mt-0.5 h-4 w-4 shrink-0" />
        <span>
          If <span className="font-medium">{email}</span> has an account, a code is on its
          way. It expires in {Math.round(OTP_TTL_SECONDS / 60)} minutes.
        </span>
      </div>

      <Field label="6-digit code" htmlFor="otp">
        <input
          id="otp"
          name="otp"
          inputMode="numeric"
          autoComplete="one-time-code"
          required
          autoFocus
          maxLength={6}
          placeholder="000000"
          className={`${FIELD} tnum tracking-[0.4em]`}
        />
      </Field>

      <Field label="New password" htmlFor="new-password">
        <input
          id="new-password"
          name="password"
          type="password"
          autoComplete="new-password"
          required
          minLength={8}
          className={FIELD}
        />
      </Field>

      <Field label="Confirm new password" htmlFor="confirm">
        <input
          id="confirm"
          name="confirm"
          type="password"
          autoComplete="new-password"
          required
          minLength={8}
          className={FIELD}
        />
      </Field>

      {state?.error && <ErrorNote>{state.error}</ErrorNote>}

      <button type="submit" disabled={isPending} className={SUBMIT}>
        {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
        {isPending ? "Saving…" : "Set password & sign in"}
      </button>

      <BackButton onClick={onBack}>Send a new code</BackButton>
    </form>
  );
}

function Field({
  label,
  htmlFor,
  children,
}: {
  label: string;
  htmlFor: string;
  children: React.ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <label htmlFor={htmlFor} className="block text-sm font-medium">
        {label}
      </label>
      {children}
    </div>
  );
}

function ErrorNote({ children }: { children: React.ReactNode }) {
  return (
    <div
      role="alert"
      className="flex items-start gap-2 rounded-lg border border-danger-line bg-danger-soft px-3 py-2 text-sm text-danger"
    >
      <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
      <span>{children}</span>
    </div>
  );
}

function BackButton({
  onClick,
  children,
}: {
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="flex w-full items-center justify-center gap-1.5 text-xs text-ink-muted hover:text-ink"
    >
      <ArrowLeft className="h-3 w-3" />
      {children}
    </button>
  );
}
