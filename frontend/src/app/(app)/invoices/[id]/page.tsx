"use client";

import Link from "next/link";
import { use } from "react";
import { ArrowLeft } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import { InvoiceWorkspace } from "@/components/invoice-workspace";
import { ErrorState, Spinner } from "@/components/ui";
import { formatDate } from "@/lib/format";
import { useInvoice } from "@/lib/hooks";

export default function InvoiceDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const { data, isLoading, error } = useInvoice(id);

  if (isLoading) return <Spinner />;
  if (error) return <ErrorState error={error} />;
  if (!data) return null;

  return (
    <>
      <Link
        href="/invoices"
        className="mb-4 inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink"
      >
        <ArrowLeft className="h-3.5 w-3.5" />
        All invoices
      </Link>

      <PageHeader
        title={data.invoice_number ?? "(no invoice number)"}
        description={
          <>
            {data.vendor_raw ?? "Unknown vendor"} · {formatDate(data.invoice_date)} · pages{" "}
            {data.page_start}–{data.page_end}
            {data.extraction_model && (
              <>
                {" "}
                · extracted by <span className="font-mono text-xs">{data.extraction_model}</span>
                {data.chunk_count > 1 && ` in ${data.chunk_count} chunks`}
              </>
            )}
          </>
        }
      />

      <InvoiceWorkspace invoice={data} />
    </>
  );
}
