"use client";

/**
 * Small shared primitives.
 *
 * Deliberately hand-rolled rather than pulled from a component library: the app
 * needs about eight of these, and every one of them is a handful of lines over
 * the semantic tokens in `globals.css`. The value is that status colour is
 * decided *once*, in `STATUS_TONE`, so a `needs_review` chip looks identical on
 * the dashboard, the batch table and the review queue.
 */

import Link from "next/link";
import { AlertCircle, Inbox, Loader2, X } from "lucide-react";
import { useEffect, type ReactNode } from "react";

/** Join class names, dropping anything that is not a non-empty string. */
export function cn(...classes: unknown[]): string {
  return classes.filter((c): c is string => typeof c === "string" && c !== "").join(" ");
}

// ── Tone ──────────────────────────────────────────────────────────────────────
export type Tone = "neutral" | "ok" | "warn" | "danger" | "info" | "accent";

const TONE_CLASSES: Record<Tone, string> = {
  neutral: "bg-raised text-ink-muted border-line",
  ok: "bg-ok-soft text-ok border-ok-line",
  warn: "bg-warn-soft text-warn border-warn-line",
  danger: "bg-danger-soft text-danger border-danger-line",
  info: "bg-info-soft text-info border-info-line",
  accent: "bg-accent-soft text-accent border-accent-line",
};

/**
 * One mapping from a backend status string to a colour, used everywhere.
 *
 * `needs_review` is `warn` and not `danger` on purpose: it is the system working
 * as designed — something was uncertain and a human was asked — not a failure.
 * `danger` is reserved for things that actually went wrong.
 */
export const STATUS_TONE: Record<string, Tone> = {
  // batch
  pending: "neutral",
  processing: "info",
  completed: "ok",
  completed_with_errors: "warn",
  // document
  uploaded: "neutral",
  duplicate: "neutral",
  parsing: "info",
  parsed: "info",
  classifying: "info",
  segmenting: "info",
  segmented: "info",
  extracting: "info",
  // invoice
  extracted: "info",
  vendor_matching: "info",
  vendor_matched: "info",
  gl_coding: "info",
  gl_coded: "info",
  validating: "info",
  validated: "info",
  needs_review: "warn",
  approved: "accent",
  pushing: "info",
  pushed: "ok",
  rejected: "danger",
  failed: "danger",
  // circuit breaker
  closed: "ok",
  open: "danger",
  half_open: "warn",
};

export function toneFor(status: string | null | undefined): Tone {
  if (!status) return "neutral";
  return STATUS_TONE[status] ?? "neutral";
}

// ── Badge ─────────────────────────────────────────────────────────────────────
export function Badge({
  children,
  tone = "neutral",
  className,
}: {
  children: ReactNode;
  tone?: Tone;
  className?: string;
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium whitespace-nowrap",
        TONE_CLASSES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function StatusBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="text-ink-faint">—</span>;
  return <Badge tone={toneFor(status)}>{status.replace(/_/g, " ")}</Badge>;
}

// ── Button ────────────────────────────────────────────────────────────────────
type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

const BUTTON_CLASSES: Record<ButtonVariant, string> = {
  primary:
    "bg-accent text-accent-ink border-transparent hover:bg-accent-hover disabled:hover:bg-accent",
  secondary: "bg-surface text-ink border-line-strong hover:bg-raised",
  ghost: "bg-transparent text-ink-muted border-transparent hover:bg-raised hover:text-ink",
  danger: "bg-danger-soft text-danger border-danger-line hover:brightness-95",
};

export function Button({
  children,
  variant = "secondary",
  size = "md",
  pending = false,
  className,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: ButtonVariant;
  size?: "sm" | "md";
  pending?: boolean;
}) {
  return (
    <button
      {...props}
      disabled={props.disabled || pending}
      className={cn(
        "inline-flex items-center justify-center gap-1.5 rounded-lg border font-medium transition",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
        "disabled:cursor-not-allowed disabled:opacity-55",
        size === "sm" ? "px-2.5 py-1 text-xs" : "px-3.5 py-2 text-sm",
        BUTTON_CLASSES[variant],
        className,
      )}
    >
      {pending && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
      {children}
    </button>
  );
}

export function LinkButton({
  href,
  children,
  variant = "secondary",
  size = "md",
  className,
}: {
  href: string;
  children: ReactNode;
  variant?: ButtonVariant;
  size?: "sm" | "md";
  className?: string;
}) {
  return (
    <Link
      href={href}
      className={cn(
        "inline-flex items-center justify-center gap-1.5 rounded-lg border font-medium transition",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
        size === "sm" ? "px-2.5 py-1 text-xs" : "px-3.5 py-2 text-sm",
        BUTTON_CLASSES[variant],
        className,
      )}
    >
      {children}
    </Link>
  );
}

// ── Surfaces ──────────────────────────────────────────────────────────────────
export function Card({
  children,
  className,
  padded = true,
}: {
  children: ReactNode;
  className?: string;
  padded?: boolean;
}) {
  return (
    <div
      className={cn(
        "rounded-xl border border-line bg-surface",
        padded && "p-5",
        className,
      )}
    >
      {children}
    </div>
  );
}

export function SectionTitle({
  children,
  action,
}: {
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="mb-3 flex items-center justify-between gap-4">
      <h2 className="text-xs font-semibold tracking-wider text-ink-faint uppercase">{children}</h2>
      {action}
    </div>
  );
}

export function Stat({
  label,
  value,
  hint,
  tone = "neutral",
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  tone?: Tone;
}) {
  const valueTone =
    tone === "neutral"
      ? "text-ink"
      : tone === "ok"
        ? "text-ok"
        : tone === "warn"
          ? "text-warn"
          : tone === "danger"
            ? "text-danger"
            : tone === "info"
              ? "text-info"
              : "text-accent";

  return (
    <Card>
      <div className="text-xs font-medium text-ink-muted">{label}</div>
      <div className={cn("tnum mt-1.5 text-2xl font-semibold tracking-tight", valueTone)}>
        {value}
      </div>
      {hint && <div className="mt-1 text-xs text-ink-faint">{hint}</div>}
    </Card>
  );
}

// ── States ────────────────────────────────────────────────────────────────────
/**
 * Loading placeholders shaped like the content they stand in for.
 *
 * A spinner says "something is happening somewhere"; a skeleton says "a table
 * of six rows is arriving here". The second reserves the space, so the page
 * does not jump when the data lands — which is most of what makes an app feel
 * unfinished while it loads.
 */
export function Skeleton({ className }: { className?: string }) {
  return <div aria-hidden className={cn("skeleton", className)} />;
}

export function SkeletonTable({ rows = 5, cols = 4 }: { rows?: number; cols?: number }) {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-label="Loading"
      className="overflow-hidden rounded-xl border border-line bg-surface"
    >
      {Array.from({ length: rows }).map((_, row) => (
        <div
          key={row}
          className={cn(
            "flex items-center gap-4 px-4 py-3.5",
            row < rows - 1 && "border-b border-line",
          )}
        >
          {Array.from({ length: cols }).map((_, col) => (
            <Skeleton key={col} className={cn("h-3.5", col === 0 ? "w-[28%]" : "w-[16%]")} />
          ))}
        </div>
      ))}
    </div>
  );
}

export function SkeletonStats({ count = 4 }: { count?: number }) {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-label="Loading"
      className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4"
    >
      {Array.from({ length: count }).map((_, i) => (
        <Card key={i}>
          <Skeleton className="h-3 w-20" />
          <Skeleton className="mt-2.5 h-7 w-14" />
        </Card>
      ))}
    </div>
  );
}

export function Spinner({ label }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 py-8 text-sm text-ink-muted">
      <Loader2 className="h-4 w-4 animate-spin" />
      {label ?? "Loading…"}
    </div>
  );
}

export function ErrorState({ error, hint }: { error: unknown; hint?: ReactNode }) {
  const message = error instanceof Error ? error.message : String(error);
  return (
    <div className="rounded-xl border border-danger-line bg-danger-soft p-4 text-sm">
      <div className="flex items-center gap-2 font-medium text-danger">
        <AlertCircle className="h-4 w-4 shrink-0" />
        Something went wrong
      </div>
      <p className="mt-1 text-danger/85">{message}</p>
      {hint && <div className="mt-2 text-xs text-danger/75">{hint}</div>}
    </div>
  );
}

export function EmptyState({
  title,
  children,
  icon,
}: {
  title: string;
  children?: ReactNode;
  icon?: ReactNode;
}) {
  return (
    <div className="rounded-xl border border-dashed border-line-strong bg-raised px-6 py-12 text-center">
      <div className="mx-auto mb-3 flex h-10 w-10 items-center justify-center rounded-full bg-surface text-ink-faint">
        {icon ?? <Inbox className="h-5 w-5" />}
      </div>
      <p className="text-sm font-medium text-ink">{title}</p>
      {children && <div className="mx-auto mt-1 max-w-md text-sm text-ink-muted">{children}</div>}
    </div>
  );
}

// ── Form fields ───────────────────────────────────────────────────────────────
export function Field({
  label,
  hint,
  children,
  className,
}: {
  label: string;
  hint?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <label className={cn("block", className)}>
      <span className="mb-1 block text-xs font-medium text-ink-muted">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-xs text-ink-faint">{hint}</span>}
    </label>
  );
}

const CONTROL =
  "w-full rounded-lg border border-line bg-surface px-3 py-2 text-sm text-ink " +
  "placeholder:text-ink-faint focus:border-accent focus:outline-2 focus:outline-offset-0 " +
  "focus:outline-accent/30 disabled:opacity-60";

export function Input({
  className,
  ...props
}: React.InputHTMLAttributes<HTMLInputElement>) {
  return <input {...props} className={cn(CONTROL, className)} />;
}

export function Textarea({
  className,
  ...props
}: React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea {...props} className={cn(CONTROL, "resize-y", className)} />;
}

export function Select({
  className,
  children,
  ...props
}: React.SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <select {...props} className={cn(CONTROL, className)}>
      {children}
    </select>
  );
}

// ── Table ─────────────────────────────────────────────────────────────────────
export function Table({ children }: { children: ReactNode }) {
  return (
    // Wide tables scroll inside their own container; the page body never does.
    <div className="overflow-x-auto rounded-xl border border-line bg-surface">
      <table className="w-full min-w-[40rem] border-collapse text-sm">{children}</table>
    </div>
  );
}

export function Th({
  children,
  align = "left",
  className,
}: {
  children?: ReactNode;
  align?: "left" | "right" | "center";
  className?: string;
}) {
  return (
    <th
      className={cn(
        "border-b border-line px-4 py-2.5 text-xs font-semibold tracking-wide text-ink-faint uppercase",
        align === "right" && "text-right",
        align === "center" && "text-center",
        align === "left" && "text-left",
        className,
      )}
    >
      {children}
    </th>
  );
}

export function Td({
  children,
  align = "left",
  className,
}: {
  children?: ReactNode;
  align?: "left" | "right" | "center";
  className?: string;
}) {
  return (
    <td
      className={cn(
        "border-b border-line px-4 py-2.5 text-ink",
        align === "right" && "text-right",
        align === "center" && "text-center",
        className,
      )}
    >
      {children}
    </td>
  );
}

// ── Notice ────────────────────────────────────────────────────────────────────
export function Notice({
  tone = "info",
  title,
  children,
}: {
  tone?: Tone;
  title?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={cn("rounded-xl border p-4 text-sm", TONE_CLASSES[tone])}>
      {title && <div className="font-medium">{title}</div>}
      <div className={cn(title && "mt-1", "opacity-90")}>{children}</div>
    </div>
  );
}

// ── Modal ─────────────────────────────────────────────────────────────────────
/**
 * A centred dialog that can be stacked.
 *
 * `level` exists because the upload flow puts a file preview *on top of* the
 * review dialog. Each level raises the z-index and darkens its own backdrop, so
 * the dialog underneath stays visible as context rather than vanishing — the
 * point of the preview is to compare a file against the list it came from.
 *
 * Escape closes only the topmost dialog. Without that rule a single keypress
 * would collapse the whole stack, and closing the preview would silently throw
 * away the review the user was halfway through.
 *
 * Body scroll is locked while any dialog is open, and released only when the
 * last one closes — a counter, not a boolean, because the preview unmounting
 * must not re-enable scrolling behind the review dialog still on screen.
 */
let openModalCount = 0;

export function Modal({
  open,
  onClose,
  title,
  description,
  footer,
  children,
  level = 0,
  size = "lg",
  dismissible = true,
}: {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  description?: ReactNode;
  footer?: ReactNode;
  children: ReactNode;
  level?: number;
  size?: "md" | "lg" | "xl";
  /** False while work is in flight that closing would orphan. */
  dismissible?: boolean;
}) {
  useEffect(() => {
    if (!open) return;

    openModalCount += 1;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";

    return () => {
      openModalCount -= 1;
      if (openModalCount === 0) document.body.style.overflow = previous;
    };
  }, [open]);

  useEffect(() => {
    if (!open || !dismissible) return;

    // Only the topmost dialog reacts. `level` is the stack position, and the
    // deepest mounted one owns the key.
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (level < openModalCount - 1) return;
      event.stopPropagation();
      onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, dismissible, level, onClose]);

  if (!open) return null;

  const width =
    size === "xl" ? "max-w-6xl" : size === "md" ? "max-w-lg" : "max-w-3xl";

  return (
    <div
      className="fixed inset-0 flex items-center justify-center p-4 sm:p-6"
      style={{ zIndex: 50 + level * 10 }}
      role="dialog"
      aria-modal="true"
      aria-label={typeof title === "string" ? title : undefined}
    >
      <div
        className="absolute inset-0 bg-black/60 backdrop-blur-sm"
        onClick={dismissible ? onClose : undefined}
        aria-hidden="true"
      />
      <div
        className={cn(
          "animate-fade-rise relative flex max-h-full w-full flex-col overflow-hidden",
          "rounded-2xl border border-line bg-surface shadow-2xl",
          width,
        )}
      >
        <div className="flex items-start justify-between gap-4 border-b border-line px-5 py-4">
          <div className="min-w-0">
            <h2 className="truncate text-base font-semibold">{title}</h2>
            {description && (
              <p className="mt-0.5 text-sm text-ink-muted">{description}</p>
            )}
          </div>
          {dismissible && (
            <button
              type="button"
              onClick={onClose}
              aria-label="Close"
              className="shrink-0 rounded-lg p-1.5 text-ink-faint transition hover:bg-raised hover:text-ink"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">{children}</div>

        {footer && (
          <div className="border-t border-line bg-raised px-5 py-3.5">{footer}</div>
        )}
      </div>
    </div>
  );
}
