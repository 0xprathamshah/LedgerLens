"use client";

import Link from "next/link";
import { use } from "react";
import { AlertTriangle, ArrowLeft, Clock, Radio } from "lucide-react";

import { CountsBar } from "@/app/(app)/batches/page";
import { PageHeader } from "@/components/app-shell";
import { QueueActivity } from "@/components/queue-status";
import {
  Badge,
  Card,
  EmptyState,
  ErrorState,
  Notice,
  SectionTitle,
  SkeletonStats,
  SkeletonTable,
  Stat,
  StatusBadge,
  Table,
  Td,
  Th,
} from "@/components/ui";
import { formatBytes, formatDateTime, humanise } from "@/lib/format";
import { useBatch, useBatchProgress, useInvoices } from "@/lib/hooks";

export default function BatchDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const batch = useBatch(id);
  const invoices = useInvoices({ batch_id: id, limit: 200 });
  const progress = useBatchProgress(id, batch.data?.status);

  if (batch.isLoading) {
    return (
      <>
        <SkeletonStats />
        <div className="mt-8">
          <SkeletonTable rows={4} cols={5} />
        </div>
      </>
    );
  }
  if (batch.error) return <ErrorState error={batch.error} />;
  if (!batch.data) return null;

  const data = batch.data;
  const live = progress.progress;

  return (
    <>
      <Link
        href="/batches"
        className="mb-4 inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink"
      >
        <ArrowLeft className="h-3.5 w-3.5" />
        All batches
      </Link>

      <PageHeader
        title={data.source_filename ?? `Batch ${data.id.slice(0, 8)}`}
        description={
          <>
            {humanise(data.extraction_mode)} · uploaded {formatDateTime(data.created_at)}
          </>
        }
        actions={
          <>
            <QueueActivity className="mr-1" />
            {progress.streaming && (
              <Badge tone="info">
                <Radio className="h-3 w-3 animate-pulse" />
                live
              </Badge>
            )}
            <StatusBadge status={live?.status ?? data.status} />
          </>
        }
      />

      <div className="animate-fade-rise mb-8 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Documents" value={data.document_count} />
        <Stat label="Invoices found" value={live?.invoices_total ?? invoices.data?.length ?? "—"} />
        <Stat
          label="Needs review"
          value={live?.invoices_needing_review ?? "—"}
          tone={(live?.invoices_needing_review ?? 0) > 0 ? "warn" : "neutral"}
        />
        <Stat
          label="Pushed"
          value={live?.invoices_pushed ?? "—"}
          tone={(live?.invoices_pushed ?? 0) > 0 ? "ok" : "neutral"}
        />
      </div>

      {progress.timedOut && (
        <div className="mb-6">
          <Notice tone="neutral" title="Live updates stopped">
            <span className="inline-flex items-center gap-1.5">
              <Clock className="h-3.5 w-3.5 shrink-0" />
              This batch has not settled within the stream&rsquo;s hour-long window. Nothing
              has failed — reload to start watching again.
            </span>
          </Notice>
        </div>
      )}

      {progress.error && (
        <div className="mb-6">
          <ErrorState
            error={progress.error}
            hint="Live progress is unavailable, but the page still refreshes on its own."
          />
        </div>
      )}

      {data.rejected_files.length > 0 && (
        <section className="mb-8">
          <SectionTitle>Skipped files</SectionTitle>
          <Card>
            <div className="flex items-center gap-2 text-sm font-medium text-warn">
              <AlertTriangle className="h-4 w-4" />
              {data.rejected_files.length} file
              {data.rejected_files.length === 1 ? "" : "s"} never entered the pipeline
            </div>
            <ul className="mt-3 space-y-2 text-sm">
              {data.rejected_files.map((file, index) => (
                <li key={`${file.filename}:${index}`} className="text-ink-muted">
                  <span className="font-medium break-all text-ink">{file.filename}</span>
                  {file.source_archive && (
                    <span className="text-ink-faint"> (in {file.source_archive})</span>
                  )}
                  <span className="block text-xs">{file.reason}</span>
                </li>
              ))}
            </ul>
          </Card>
        </section>
      )}

      <section className="mb-8">
        <SectionTitle>Documents</SectionTitle>
        {data.documents.length === 0 ? (
          <EmptyState title="No documents in this batch" />
        ) : (
          <Table>
            <thead>
              <tr>
                <Th>File</Th>
                <Th align="right">Pages</Th>
                <Th align="right">Size</Th>
                <Th align="right">Invoices</Th>
                <Th>Status</Th>
              </tr>
            </thead>
            <tbody>
              {data.documents.map((doc) => (
                <tr key={doc.id} className="hover:bg-raised">
                  <Td>
                    <div className="break-all">{doc.filename}</div>
                    {doc.error_message && (
                      <div className="mt-0.5 text-xs text-danger">{doc.error_message}</div>
                    )}
                    {doc.duplicate_of_id && (
                      <div className="mt-0.5 text-xs text-ink-faint">
                        Duplicate of an already-processed document
                      </div>
                    )}
                  </Td>
                  <Td align="right" className="tnum">
                    {doc.page_count ?? "—"}
                  </Td>
                  <Td align="right" className="tnum text-xs text-ink-muted">
                    {formatBytes(doc.byte_size)}
                  </Td>
                  <Td align="right" className="tnum">
                    {doc.invoice_count}
                  </Td>
                  <Td>
                    <StatusBadge status={doc.status} />
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        )}
      </section>

      <section>
        <SectionTitle>Progress by document status</SectionTitle>
        <Card>
          <CountsBar
            counts={live?.counts_by_status ?? data.counts_by_status}
            total={data.document_count}
          />
        </Card>
      </section>

      <section className="mt-8">
        <SectionTitle>Invoices</SectionTitle>
        {invoices.isLoading ? (
          <SkeletonTable rows={3} cols={4} />
        ) : !invoices.data?.length ? (
          <EmptyState title="No invoices extracted yet">
            Invoices appear once segmentation and extraction have run.
          </EmptyState>
        ) : (
          <Table>
            <thead>
              <tr>
                <Th>Invoice</Th>
                <Th>Vendor</Th>
                <Th align="right">Total</Th>
                <Th>Status</Th>
              </tr>
            </thead>
            <tbody>
              {invoices.data.map((invoice) => (
                <tr key={invoice.id} className="hover:bg-raised">
                  <Td>
                    <Link
                      href={`/invoices/${invoice.id}`}
                      className="font-medium text-accent hover:underline"
                    >
                      {invoice.invoice_number ?? "(no number)"}
                    </Link>
                    <div className="text-xs text-ink-faint">
                      pages {invoice.page_start}–{invoice.page_end}
                    </div>
                  </Td>
                  <Td>{invoice.vendor_raw ?? "—"}</Td>
                  <Td align="right" className="tnum">
                    {invoice.total ?? "—"} {invoice.currency ?? ""}
                  </Td>
                  <Td>
                    <StatusBadge status={invoice.status} />
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        )}
      </section>
    </>
  );
}

