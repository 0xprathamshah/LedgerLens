"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { ClipboardCheck } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import {
  Badge,
  EmptyState,
  ErrorState,
  SkeletonTable,
  Table,
  Td,
  Th,
  cn,
} from "@/components/ui";
import { formatMoney, formatRelative, reviewReasonCopy } from "@/lib/format";
import { useReviewSummary, useReviewTasks } from "@/lib/hooks";

export default function ReviewPage() {
  return (
    <Suspense fallback={<SkeletonTable rows={4} cols={4} />}>
      <ReviewQueue />
    </Suspense>
  );
}

function ReviewQueue() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const reason = searchParams.get("reason") ?? "";
  const showResolved = searchParams.get("status") === "all";

  const summary = useReviewSummary();
  const { data, isLoading, error } = useReviewTasks({
    status: showResolved ? "all" : "open",
    reason_code: reason || undefined,
    limit: 200,
  });

  function setFilter(next: { reason?: string; status?: string }) {
    const params = new URLSearchParams(searchParams.toString());
    for (const [key, value] of Object.entries(next)) {
      if (value) params.set(key, value);
      else params.delete(key);
    }
    router.replace(`/review${params.toString() ? `?${params}` : ""}`);
  }

  const byReason = summary.data?.by_reason ?? {};

  return (
    <>
      <PageHeader
        title="Human review"
        description="Everything the pipeline was not confident enough to decide on its own."
        actions={
          <button
            onClick={() => setFilter({ status: showResolved ? "" : "all" })}
            className="text-sm text-ink-muted hover:text-ink"
          >
            {showResolved ? "Show open only" : "Include resolved"}
          </button>
        }
      />

      {/* Reason chips — the queue is nearly always worked one reason at a time,
          because the fix for a vendor mismatch is a different motion from the fix
          for a failed arithmetic check. */}
      <div className="mb-5 flex flex-wrap gap-2">
        <Chip active={!reason} onClick={() => setFilter({ reason: "" })}>
          All
          <span className="tnum ml-1.5 opacity-70">{summary.data?.open_total ?? 0}</span>
        </Chip>
        {Object.entries(byReason)
          .sort((a, b) => b[1] - a[1])
          .map(([code, count]) => (
            <Chip
              key={code}
              active={reason === code}
              onClick={() => setFilter({ reason: code })}
              title={reviewReasonCopy(code).blurb}
            >
              {reviewReasonCopy(code).label}
              <span className="tnum ml-1.5 opacity-70">{count}</span>
            </Chip>
          ))}
      </div>

      {reason && (
        <p className="mb-4 max-w-2xl text-sm text-ink-muted">{reviewReasonCopy(reason).blurb}</p>
      )}

      {isLoading ? (
        <SkeletonTable rows={4} cols={4} />
      ) : error ? (
        <ErrorState error={error} />
      ) : !data?.length ? (
        <EmptyState
          title={reason ? "Nothing open for this reason" : "The queue is empty"}
          icon={<ClipboardCheck className="h-5 w-5" />}
        >
          Every invoice processed so far cleared the confidence thresholds.
        </EmptyState>
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Invoice</Th>
              <Th>Vendor</Th>
              <Th>Reason</Th>
              <Th align="right">Total</Th>
              <Th>State</Th>
              <Th align="right">Opened</Th>
            </tr>
          </thead>
          <tbody>
            {data.map((task) => (
              <tr key={task.id} className="hover:bg-raised">
                <Td>
                  <Link
                    href={`/review/${task.id}`}
                    className="font-medium text-accent hover:underline"
                  >
                    {task.invoice_number ?? "(no number)"}
                  </Link>
                  {task.filename && (
                    <div className="mt-0.5 max-w-56 truncate text-xs text-ink-faint">
                      {task.filename}
                    </div>
                  )}
                </Td>
                <Td className="max-w-48 truncate">{task.vendor_raw ?? "—"}</Td>
                <Td>
                  <Badge tone="warn">{reviewReasonCopy(task.reason_code).label}</Badge>
                  {task.detail && (
                    <div className="mt-1 max-w-md text-xs text-ink-muted">{task.detail}</div>
                  )}
                </Td>
                <Td align="right" className="tnum">
                  {formatMoney(task.invoice_total, task.invoice_currency)}
                </Td>
                <Td>
                  <Badge
                    tone={
                      task.status === "open"
                        ? "warn"
                        : task.status === "in_progress"
                          ? "info"
                          : "ok"
                    }
                  >
                    {task.status.replace(/_/g, " ")}
                  </Badge>
                </Td>
                <Td align="right" className="text-xs whitespace-nowrap text-ink-muted">
                  {formatRelative(task.created_at)}
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
    </>
  );
}

function Chip({
  children,
  active,
  onClick,
  title,
}: {
  children: React.ReactNode;
  active: boolean;
  onClick: () => void;
  title?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      className={cn(
        "rounded-full border px-3 py-1.5 text-xs font-medium transition",
        active
          ? "border-accent bg-accent-soft text-accent"
          : "border-line bg-surface text-ink-muted hover:border-line-strong hover:text-ink",
      )}
    >
      {children}
    </button>
  );
}
