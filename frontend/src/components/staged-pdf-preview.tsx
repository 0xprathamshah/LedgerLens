"use client";

/**
 * A staged PDF, shown stacked on top of the upload review dialog.
 *
 * Uses the same viewer as the invoice screen, so a file previewed here looks and
 * behaves exactly as it will once it is processed — same toolbar, same zoom, same
 * selectable text. A second, lesser preview would be the kind of drift that makes
 * people distrust the first one.
 *
 * Why the server holds these at all: a file that came out of a zip never existed
 * as a `File` in the browser, so there is nothing local to render. Staging at
 * preflight is what makes every row clickable, not just the ones the user picked
 * directly.
 */

import { useCallback } from "react";

import { PdfDocumentView } from "@/components/pdf/pdf-document-view";
import { Badge, Modal } from "@/components/ui";
import type { PreflightFile } from "@/lib/api";
import { api } from "@/lib/api";
import { formatBytes, formatCostUsd } from "@/lib/format";
import { useToken } from "@/lib/hooks";

export function StagedPdfPreview({
  file,
  onClose,
}: {
  file: PreflightFile | null;
  onClose: () => void;
}) {
  const getToken = useToken();
  const sha256 = file?.sha256 ?? null;

  const load = useCallback(
    async (signal: AbortSignal) => {
      if (!sha256) throw new Error("This file was not staged for preview.");
      return api.stagedPdf(await getToken(), sha256, signal);
    },
    [sha256, getToken],
  );

  if (!file || !sha256) return null;

  return (
    <Modal
      open
      onClose={onClose}
      level={1}
      size="xl"
      title={file.filename}
      description={file.source_archive ? `From ${file.source_archive}` : "Selected file"}
    >
      <div className="mb-3 flex flex-wrap items-center gap-2 text-xs text-ink-muted">
        <Badge tone={file.verdict === "ready" ? "ok" : "warn"}>
          {file.verdict === "ready" ? "Will be processed" : "Will be skipped"}
        </Badge>
        <span>{formatBytes(file.byte_size)}</span>
        {file.page_count != null && (
          <span>
            {file.page_count} page{file.page_count === 1 ? "" : "s"}
          </span>
        )}
        {file.estimated_cost_usd && <span>est. {formatCostUsd(file.estimated_cost_usd)}</span>}
      </div>

      {file.reason && (
        <p className="mb-3 rounded-lg border border-line bg-raised px-3 py-2 text-xs text-ink-muted">
          {file.reason}
        </p>
      )}

      <div className="h-[70vh] min-h-96">
        <PdfDocumentView sourceKey={sha256} load={load} filename={file.filename} />
      </div>
    </Modal>
  );
}
