"use client";

import Link from "next/link";
import { ArrowRight, ClipboardCheck, Upload } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import { QueueActivity } from "@/components/queue-status";
import { SystemStatus } from "@/components/system-status";
import {
  Badge,
  Card,
  EmptyState,
  ErrorState,
  LinkButton,
  SectionTitle,
  Skeleton,
  SkeletonStats,
  SkeletonTable,
  Stat,
  StatusBadge,
  Table,
  Td,
  Th,
} from "@/components/ui";
import {
  formatMoney,
  formatRelative,
  humanise,
  reviewReasonCopy,
} from "@/lib/format";
import {
  useBatches,
  useCostSummary,
  useInvoiceStats,
  useQueueDepth,
  useReviewSummary,
} from "@/lib/hooks";

export default function DashboardPage() {
  const stats = useInvoiceStats();
  const review = useReviewSummary();
  const cost = useCostSummary(30);
  const queue = useQueueDepth();
  const batches = useBatches({ limit: 5 });

  const byStatus = stats.data?.by_status ?? {};
  const inFlight = Object.entries(byStatus)
    .filter(
      ([status]) =>
        !["pushed", "rejected", "needs_review", "failed"].includes(status),
    )
    .reduce((sum, [, count]) => sum + count, 0);

  return (
    <>
      <PageHeader
        title="Dashboard"
        description="Invoice PDFs in, ready-to-approve QuickBooks Bills out."
        actions={
          <>
            <LinkButton href="/review" variant="secondary">
              <ClipboardCheck className="h-4 w-4" />
              Review queue
            </LinkButton>
            <LinkButton href="/upload" variant="primary">
              <Upload className="h-4 w-4" />
              Upload invoices
            </LinkButton>
          </>
        }
      />

      {/*
        The four headline numbers arrive from four independent queries. Showing
        the grid with em-dashes in it while they land reads as "the answer is
        nothing"; the skeleton reads as "the answer is coming", and occupies the
        identical space so nothing below it moves.
      */}
      {stats.isLoading && review.isLoading && cost.isLoading ? (
        <div className="mb-8">
          <SkeletonStats />
        </div>
      ) : (
        <div className="animate-fade-rise mb-8 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <Stat
            label="Needs review"
            value={review.data?.open_total ?? "—"}
            tone={(review.data?.open_total ?? 0) > 0 ? "warn" : "neutral"}
            hint="Open tasks waiting on a human"
          />
          <Stat
            label="In flight"
            value={stats.isLoading ? "—" : inFlight}
            tone={inFlight > 0 ? "info" : "neutral"}
            hint="Between extraction and push"
          />
          <Stat
            label="Pushed to QuickBooks"
            value={byStatus.pushed ?? 0}
            tone={(byStatus.pushed ?? 0) > 0 ? "ok" : "neutral"}
            hint={
              stats.data
                ? `${formatMoney(stats.data.pushed_value)} total value`
                : "As unpaid Bills"
            }
          />
          <Stat
            label="Cost per invoice"
            value={
              cost.data
                ? `$${Number(cost.data.cost_per_invoice_usd).toFixed(4)}`
                : "—"
            }
            hint={
              cost.data
                ? `${cost.data.llm_calls} LLM calls over ${cost.data.window_days} days`
                : "Last 30 days"
            }
          />
        </div>
      )}

      <div className="grid gap-8 xl:grid-cols-[1.4fr_1fr]">
        <div className="min-w-0 space-y-8">
          <section>
            <SectionTitle
              action={
                <Link
                  href="/batches"
                  className="inline-flex items-center gap-1 text-xs font-medium text-accent hover:underline"
                >
                  All batches <ArrowRight className="h-3 w-3" />
                </Link>
              }
            >
              Recent batches
            </SectionTitle>

            {batches.isLoading ? (
              <SkeletonTable rows={4} cols={4} />
            ) : batches.error ? (
              <ErrorState error={batches.error} />
            ) : !batches.data?.length ? (
              <EmptyState
                title="No batches yet"
                icon={<Upload className="h-5 w-5" />}
              >
                Upload a PDF or a zip of PDFs to start the pipeline.
              </EmptyState>
            ) : (
              <Table>
                <thead>
                  <tr>
                    <Th>Batch</Th>
                    <Th align="right">Documents</Th>
                    <Th>Status</Th>
                    <Th align="right">Created</Th>
                  </tr>
                </thead>
                <tbody>
                  {batches.data.map((batch) => (
                    <tr key={batch.id} className="hover:bg-raised">
                      <Td>
                        <Link
                          href={`/batches/${batch.id}`}
                          className="font-medium text-accent hover:underline"
                        >
                          {batch.source_filename ??
                            `Batch ${batch.id.slice(0, 8)}`}
                        </Link>
                        <div className="mt-0.5 text-xs text-ink-faint">
                          {humanise(batch.extraction_mode)}
                        </div>
                      </Td>
                      <Td align="right" className="tnum">
                        {batch.document_count}
                      </Td>
                      <Td>
                        <StatusBadge status={batch.status} />
                      </Td>
                      <Td align="right" className="text-xs text-ink-muted">
                        {formatRelative(batch.created_at)}
                      </Td>
                    </tr>
                  ))}
                </tbody>
              </Table>
            )}
          </section>

          <section>
            <SectionTitle>Review queue by reason</SectionTitle>
            {review.isLoading ? (
              <SkeletonTable rows={2} cols={3} />
            ) : !review.data || review.data.open_total === 0 ? (
              <EmptyState
                title="Nothing waiting on a human"
                icon={<ClipboardCheck className="h-5 w-5" />}
              >
                Every invoice processed so far cleared the confidence
                thresholds.
              </EmptyState>
            ) : (
              <div className="flex flex-wrap gap-2">
                {Object.entries(review.data.by_reason)
                  .sort((a, b) => b[1] - a[1])
                  .map(([reason, count]) => (
                    <Link
                      key={reason}
                      href={`/review?reason=${reason}`}
                      className="rounded-lg border border-line bg-surface px-3 py-2 transition hover:border-accent-line hover:bg-accent-soft"
                      title={reviewReasonCopy(reason).blurb}
                    >
                      <span className="text-sm text-ink">
                        {reviewReasonCopy(reason).label}
                      </span>
                      <span className="tnum ml-2 text-sm font-semibold text-warn">
                        {count}
                      </span>
                    </Link>
                  ))}
              </div>
            )}
          </section>
        </div>

        <div className="min-w-0 space-y-8">
          <section>
            <SectionTitle>System status</SectionTitle>
            <SystemStatus />
          </section>

          <section>
            <SectionTitle action={<QueueActivity />}>Job queue</SectionTitle>
            <Card>
              {queue.isLoading ? (
                <div className="space-y-2.5">
                  <Skeleton className="h-4 w-full" />
                  <Skeleton className="h-4 w-2/3" />
                </div>
              ) : queue.error ? (
                <ErrorState error={queue.error} />
              ) : (
                <div className="space-y-2.5 text-sm">
                  {Object.entries(queue.data?.by_status ?? {}).length === 0 && (
                    <p className="text-ink-muted">The queue is empty.</p>
                  )}
                  {Object.entries(queue.data?.by_status ?? {}).map(
                    ([status, count]) => (
                      <div
                        key={status}
                        className="flex items-center justify-between"
                      >
                        <Badge
                          tone={
                            status === "dead_letter" || status === "failed"
                              ? "danger"
                              : status === "running"
                                ? "info"
                                : "neutral"
                          }
                        >
                          {status.replace(/_/g, " ")}
                        </Badge>
                        <span className="tnum font-medium">{count}</span>
                      </div>
                    ),
                  )}
                  {queue.data?.oldest_queued_seconds != null && (
                    <p className="border-t border-line pt-2.5 text-xs text-ink-faint">
                      Oldest queued job:{" "}
                      {Math.round(queue.data.oldest_queued_seconds)}s ago
                    </p>
                  )}
                </div>
              )}
            </Card>
          </section>

          {cost.data && cost.data.by_model.length > 0 && (
            <section>
              <SectionTitle>
                LLM spend by model · {cost.data.window_days}d
              </SectionTitle>
              <Card>
                <div className="space-y-2.5 text-sm">
                  {cost.data.by_model.map((row) => (
                    <div
                      key={row.model}
                      className="flex items-baseline justify-between gap-3"
                    >
                      <span className="truncate font-mono text-xs text-ink-muted">
                        {row.model}
                      </span>
                      <span className="tnum shrink-0 font-medium">
                        ${Number(row.cost_usd).toFixed(4)}
                      </span>
                    </div>
                  ))}
                  <div className="flex items-baseline justify-between border-t border-line pt-2.5">
                    <span className="text-xs text-ink-faint">Total</span>
                    <span className="tnum font-semibold">
                      ${Number(cost.data.total_cost_usd).toFixed(4)}
                    </span>
                  </div>
                </div>
              </Card>
            </section>
          )}
        </div>
      </div>
    </>
  );
}
