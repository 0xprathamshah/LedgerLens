"use client";

/**
 * The source PDF on the invoice review screen.
 *
 * Thin now: everything about rendering lives in `pdf/pdf-document-view.tsx`.
 * What stays here is the one thing specific to this screen — where the bytes
 * come from.
 *
 * They come from an authenticated route on purpose: the storage key is
 * content-addressed and must not become a bearer token for the document. That
 * rules out handing a URL to anything that cannot set a header, which used to
 * mean fetching the blob and giving an `<iframe>` a blob URL. Now the same blob
 * goes to PDF.js instead, and the toolbar around it is ours rather than
 * Chromium's — see §7.11 and §14.
 */

import { useCallback } from "react";

import { PdfDocumentView } from "@/components/pdf/pdf-document-view";
import { api } from "@/lib/api";
import { useToken } from "@/lib/hooks";

export function PdfViewer({
  invoiceId,
  filename,
  pageStart,
}: {
  invoiceId: string;
  filename?: string | null;
  /**
   * One PDF can hold several invoices. This is where *this* invoice starts, so
   * the viewer opens on it rather than on page 1 of the document.
   */
  pageStart?: number;
}) {
  const getToken = useToken();

  const load = useCallback(
    async (signal: AbortSignal) => api.invoicePdf(await getToken(), invoiceId, signal),
    [invoiceId, getToken],
  );

  return (
    <PdfDocumentView
      sourceKey={invoiceId}
      load={load}
      filename={filename}
      initialPage={pageStart ?? 1}
      className="h-full"
    />
  );
}
