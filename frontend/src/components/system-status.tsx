"use client";

import { AlertTriangle, CheckCircle2, XCircle } from "lucide-react";

import { Spinner } from "@/components/ui";
import { useReadiness } from "@/lib/hooks";

const LABELS: Record<string, string> = {
  openrouter: "OpenRouter (LLM)",
  llamaparse: "LlamaParse (Agentic OCR)",
  quickbooks: "QuickBooks",
  neon_auth: "Neon Auth",
  encryption_key: "Encryption key",
};

export function SystemStatus() {
  const { data, isLoading, isError, error } = useReadiness();

  if (isLoading) return <Spinner label="Checking backend…" />;

  if (isError) {
    return (
      <div className="rounded-xl border border-danger-line bg-danger-soft p-4 text-sm">
        <div className="flex items-center gap-2 font-medium text-danger">
          <XCircle className="h-4 w-4" />
          Cannot reach the API
        </div>
        <p className="mt-1 text-danger/85">
          {(error as Error).message}. Start it with{" "}
          <code className="rounded bg-danger-line/40 px-1 py-0.5 font-mono text-xs">
            uvicorn app.main:app --reload --app-dir backend
          </code>
        </p>
      </div>
    );
  }

  const dbOk = data!.checks.database === "ok";

  return (
    <div className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-surface">
      <Row
        ok={dbOk}
        label="Database (Neon Postgres)"
        detail={dbOk ? "connected" : data!.checks.database}
        required
      />
      {Object.entries(data!.checks.configured).map(([key, configured]) => (
        <Row
          key={key}
          ok={configured}
          label={LABELS[key] ?? key}
          detail={configured ? "configured" : "not configured"}
          // Without the encryption key, QuickBooks tokens cannot be stored at
          // rest at all — that is a hard stop, not a warning.
          required={key === "encryption_key"}
        />
      ))}
    </div>
  );
}

function Row({
  ok,
  label,
  detail,
  required,
}: {
  ok: boolean;
  label: string;
  detail: string;
  required?: boolean;
}) {
  const Icon = ok ? CheckCircle2 : required ? XCircle : AlertTriangle;
  const tone = ok ? "text-ok" : required ? "text-danger" : "text-warn";

  return (
    <div className="flex items-center justify-between gap-3 px-4 py-3">
      <div className="flex min-w-0 items-center gap-3">
        <Icon className={`h-4 w-4 shrink-0 ${tone}`} />
        <span className="truncate text-sm font-medium">{label}</span>
      </div>
      <span className="shrink-0 text-xs text-ink-muted">{detail}</span>
    </div>
  );
}
