"use client";

import Link from "next/link";
import { useState } from "react";
import { FileText, Search } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import {
  EmptyState,
  ErrorState,
  Input,
  Select,
  SkeletonTable,
  StatusBadge,
  Table,
  Td,
  Th,
} from "@/components/ui";
import { formatDate, formatMoney, humanise } from "@/lib/format";
import { useInvoices } from "@/lib/hooks";
import { useDebounced } from "@/lib/use-debounced";

const STATUSES = [
  "",
  "extracted",
  "vendor_matched",
  "gl_coded",
  "validated",
  "needs_review",
  "approved",
  "pushed",
  "rejected",
  "failed",
];

export default function InvoicesPage() {
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const debounced = useDebounced(search, 300);

  const { data, isLoading, error } = useInvoices({
    search: debounced || undefined,
    status: status || undefined,
    limit: 200,
  });

  return (
    <>
      <PageHeader
        title="Invoices"
        description="Every logical invoice the pipeline has extracted, whatever stage it is at."
      />

      <div className="mb-4 flex flex-wrap items-center gap-3">
        <div className="relative min-w-64 flex-1">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-ink-faint" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search invoice number or vendor…"
            className="pl-9"
          />
        </div>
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
        <SkeletonTable rows={6} cols={5} />
      ) : error ? (
        <ErrorState error={error} />
      ) : !data?.length ? (
        <EmptyState title="No invoices match" icon={<FileText className="h-5 w-5" />}>
          {search || status
            ? "Try a broader search or clear the status filter."
            : "Upload some invoice PDFs to get started."}
        </EmptyState>
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Invoice</Th>
              <Th>Vendor</Th>
              <Th>Date</Th>
              <Th align="right">Total</Th>
              <Th align="right">Lines</Th>
              <Th>Status</Th>
            </tr>
          </thead>
          <tbody>
            {data.map((invoice) => (
              <tr key={invoice.id} className="hover:bg-raised">
                <Td>
                  <Link
                    href={`/invoices/${invoice.id}`}
                    className="font-medium text-accent hover:underline"
                  >
                    {invoice.invoice_number ?? "(no number)"}
                  </Link>
                </Td>
                <Td className="max-w-56 truncate">{invoice.vendor_raw ?? "—"}</Td>
                <Td className="text-xs whitespace-nowrap text-ink-muted">
                  {formatDate(invoice.invoice_date)}
                </Td>
                <Td align="right" className="tnum font-medium">
                  {formatMoney(invoice.total, invoice.currency)}
                </Td>
                <Td align="right" className="tnum text-xs text-ink-muted">
                  {invoice.chunk_count > 1 ? `${invoice.chunk_count} chunks` : "—"}
                </Td>
                <Td>
                  <StatusBadge status={invoice.status} />
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
    </>
  );
}
