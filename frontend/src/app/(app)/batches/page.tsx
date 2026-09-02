"use client";

import Link from "next/link";
import { useState } from "react";
import { Upload } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import {
  EmptyState,
  ErrorState,
  LinkButton,
  Select,
  SkeletonTable,
  StatusBadge,
  Table,
  Td,
  Th,
} from "@/components/ui";
import { formatDateTime, humanise } from "@/lib/format";
import { useBatches } from "@/lib/hooks";

const STATUSES = [
  "",
  "pending",
  "processing",
  "completed",
  "completed_with_errors",
  "failed",
];

export default function BatchesPage() {
  const [status, setStatus] = useState("");
  const { data, isLoading, error } = useBatches({ limit: 100, status: status || undefined });

  return (
    <>
      <PageHeader
        title="Batches"
        description="Every upload, and how far through the pipeline its documents are."
        actions={
          <LinkButton href="/upload" variant="primary">
            <Upload className="h-4 w-4" />
            Upload
          </LinkButton>
        }
      />

      <div className="mb-4 flex items-center gap-3">
        <Select
          value={status}
          onChange={(e) => setStatus(e.target.value)}
          className="w-56"
          aria-label="Filter by status"
        >
          {STATUSES.map((value) => (
            <option key={value} value={value}>
              {value ? humanise(value) : "All statuses"}
            </option>
          ))}
        </Select>
      </div>

      {isLoading ? (
        <SkeletonTable rows={5} cols={5} />
      ) : error ? (
        <ErrorState error={error} />
      ) : !data?.length ? (
        <EmptyState title="No batches yet" icon={<Upload className="h-5 w-5" />}>
          Upload a PDF or a zip of PDFs to start the pipeline.
        </EmptyState>
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Batch</Th>
              <Th>Mode</Th>
              <Th align="right">Docs</Th>
              <Th>Progress</Th>
              <Th>Status</Th>
              <Th align="right">Created</Th>
            </tr>
          </thead>
          <tbody>
            {data.map((batch) => (
              <tr key={batch.id} className="hover:bg-raised">
                <Td>
                  <Link
                    href={`/batches/${batch.id}`}
                    className="font-medium text-accent hover:underline"
                  >
                    {batch.source_filename ?? `Batch ${batch.id.slice(0, 8)}`}
                  </Link>
                  {batch.rejected_files.length > 0 && (
                    <div className="mt-0.5 text-xs text-warn">
                      {batch.rejected_files.length} file
                      {batch.rejected_files.length === 1 ? "" : "s"} skipped
                    </div>
                  )}
                </Td>
                <Td className="text-xs text-ink-muted">{humanise(batch.extraction_mode)}</Td>
                <Td align="right" className="tnum">
                  {batch.document_count}
                </Td>
                <Td>
                  <CountsBar counts={batch.counts_by_status} total={batch.document_count} />
                </Td>
                <Td>
                  <StatusBadge status={batch.status} />
                </Td>
                <Td align="right" className="text-xs whitespace-nowrap text-ink-muted">
                  {formatDateTime(batch.created_at)}
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
    </>
  );
}

/** A single-row stacked bar of document statuses — the shape of a batch at a glance. */
export function CountsBar({
  counts,
  total,
}: {
  counts: Record<string, number>;
  total: number;
}) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0);
  if (entries.length === 0 || total === 0) {
    return <span className="text-xs text-ink-faint">—</span>;
  }

  const colour = (status: string) =>
    status === "completed"
      ? "bg-ok"
      : status === "failed"
        ? "bg-danger"
        : status === "needs_review"
          ? "bg-warn"
          : status === "duplicate"
            ? "bg-line-strong"
            : "bg-info";

  return (
    <div className="min-w-[8rem]">
      <div className="flex h-1.5 overflow-hidden rounded-full bg-line">
        {entries.map(([status, count]) => (
          <div
            key={status}
            className={colour(status)}
            style={{ width: `${(count / total) * 100}%` }}
            title={`${count} ${status.replace(/_/g, " ")}`}
          />
        ))}
      </div>
      <div className="mt-1 text-[11px] text-ink-faint">
        {entries.map(([status, count]) => `${count} ${status.replace(/_/g, " ")}`).join(" · ")}
      </div>
    </div>
  );
}
