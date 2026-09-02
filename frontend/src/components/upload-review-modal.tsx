"use client";

/**
 * The dialog between choosing files and spending money on them.
 *
 * It has two phases and deliberately does not close between them:
 *
 *  1. **Review** — every file the server found, with a verdict, and what the run
 *     will cost. Nothing has been created yet; closing here costs nothing.
 *  2. **Progress** — the same dialog, now watching the batch it created, so the
 *     user's attention does not have to move to a different page to find out
 *     whether the thing they just approved is working.
 *
 * The rule the whole screen is built around: **only `ready` files are
 * processed.** Duplicates and rejects are listed because a silent skip is what
 * makes people upload the same folder three times, but they are never sent.
 * There is no checkbox to override that — a duplicate the user forces through is
 * a vendor paid twice, and the modal exists to prevent exactly that.
 *
 * Every previewable row opens `StagedPdfPreview` stacked on top. That works for
 * files inside a zip too, which never existed as a `File` in this browser — the
 * preflight staged them server-side precisely so this is possible.
 */

import { useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import {
  AlertTriangle,
  CheckCircle2,
  Copy,
  FileText,
  Info,
  Loader2,
  RotateCw,
} from "lucide-react";

import { StagedPdfPreview } from "@/components/staged-pdf-preview";
import {
  Badge,
  Button,
  ErrorState,
  Modal,
  Notice,
  StatusBadge,
  cn,
} from "@/components/ui";
import type {
  ExtractionMode,
  PreflightFile,
  PreflightResponse,
  UploadResponse,
} from "@/lib/api";
import {
  documentStep,
  formatBytes,
  formatCostUsd,
  formatDuration,
} from "@/lib/format";
import { useBatchProgress, useUploadStaged } from "@/lib/hooks";

type Phase = "review" | "running";

export function UploadReviewModal({
  preflight,
  mode,
  onClose,
}: {
  preflight: PreflightResponse | null;
  mode: ExtractionMode;
  onClose: () => void;
}) {
  const router = useRouter();
  const proceed = useUploadStaged();

  const [phase, setPhase] = useState<Phase>("review");
  const [batch, setBatch] = useState<UploadResponse | null>(null);
  const [previewing, setPreviewing] = useState<PreflightFile | null>(null);

  const groups = useMemo(() => groupFiles(preflight?.files ?? []), [preflight]);

  if (!preflight) return null;
  const totals = preflight.totals;

  function start() {
    const files = groups.ready
      .filter((f) => f.sha256)
      .map((f) => ({ sha256: f.sha256 as string, filename: f.filename }));

    proceed.mutate(
      { files, mode },
      {
        onSuccess: (response) => {
          setBatch(response);
          setPhase("running");
        },
      },
    );
  }

  return (
    <>
      <Modal
        open
        onClose={onClose}
        size="xl"
        // While a proceed request is in flight there is no batch id yet, so
        // closing would orphan work the user could not then find.
        dismissible={!proceed.isPending}
        title={phase === "review" ? "Review this upload" : "Processing"}
        description={
          phase === "review"
            ? "Nothing has been uploaded for processing yet."
            : "Your files are queued. This dialog follows them."
        }
        footer={
          phase === "review" ? (
            <ReviewFooter
              totals={totals}
              pending={proceed.isPending}
              onCancel={onClose}
              onProceed={start}
            />
          ) : (
            <RunningFooter
              batchId={batch?.batch_id}
              onClose={onClose}
              onOpenBatch={() => {
                if (batch) router.push(`/batches/${batch.batch_id}`);
              }}
            />
          )
        }
      >
        {phase === "review" ? (
          <ReviewBody
            preflight={preflight}
            groups={groups}
            error={proceed.error}
            onPreview={setPreviewing}
          />
        ) : (
          <RunningBody batch={batch} />
        )}
      </Modal>

      <StagedPdfPreview file={previewing} onClose={() => setPreviewing(null)} />
    </>
  );
}

// ══════════════════════════════════════════════════════════════════════════════
// Review phase
// ══════════════════════════════════════════════════════════════════════════════
type Groups = {
  ready: PreflightFile[];
  duplicate: PreflightFile[];
  rejected: PreflightFile[];
};

function groupFiles(files: PreflightFile[]): Groups {
  return {
    ready: files.filter((f) => f.verdict === "ready"),
    duplicate: files.filter((f) => f.verdict === "duplicate"),
    rejected: files.filter((f) => f.verdict === "rejected"),
  };
}

function ReviewBody({
  preflight,
  groups,
  error,
  onPreview,
}: {
  preflight: PreflightResponse;
  groups: Groups;
  error: unknown;
  onPreview: (file: PreflightFile) => void;
}) {
  const { totals, cost_basis: basis } = preflight;

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
        <Tile label="Files chosen" value={totals.files} hint={formatBytes(totals.bytes)} />
        <Tile
          label="Will be processed"
          value={totals.ready}
          hint={`${totals.pages} page${totals.pages === 1 ? "" : "s"}`}
          tone={totals.ready > 0 ? "ok" : "neutral"}
        />
        <Tile
          label="Duplicates"
          value={totals.duplicates}
          hint="skipped"
          tone={totals.duplicates > 0 ? "warn" : "neutral"}
        />
        <Tile
          label="Can't process"
          value={totals.rejected}
          hint="skipped"
          tone={totals.rejected > 0 ? "danger" : "neutral"}
        />
        <Tile
          label="Estimated cost"
          value={formatCostUsd(totals.estimated_cost_usd)}
          hint={`${formatCostUsd(basis.usd_per_page)}/page`}
          tone="accent"
        />
      </div>

      {/*
        An estimate that hides where it came from invites more trust than it has
        earned, and this one decides whether somebody spends money.
      */}
      <p className="text-xs text-ink-faint">
        {basis.basis === "measured" ? (
          <>
            Based on your own spend over {basis.sample_documents} document
            {basis.sample_documents === 1 ? "" : "s"} ({basis.sample_pages} pages).
          </>
        ) : (
          <>No processing history yet, so this uses a default rate. It will get more accurate.</>
        )}
        {basis.note && <> {basis.note}</>}
      </p>

      {error != null && <ErrorState error={error} />}

      {totals.ready === 0 && (
        <Notice tone="danger" title="Nothing here can be processed">
          {totals.files === 0
            ? "No files were found in this upload."
            : "Every file was either already processed or is not a PDF. Close this and choose different files."}
        </Notice>
      )}

      <FileGroup
        title="Will be processed"
        tone="ok"
        icon={<CheckCircle2 className="h-4 w-4 text-ok" />}
        files={groups.ready}
        onPreview={onPreview}
      />
      <FileGroup
        title="Already processed — skipped"
        tone="warn"
        icon={<Copy className="h-4 w-4 text-warn" />}
        files={groups.duplicate}
        onPreview={onPreview}
        blurb="These exact PDFs are already in LedgerLens. Processing them again would risk paying the same bill twice."
      />
      <FileGroup
        title="Can't be processed — skipped"
        tone="danger"
        icon={<AlertTriangle className="h-4 w-4 text-danger" />}
        files={groups.rejected}
        onPreview={onPreview}
        blurb="Only PDFs can be processed. Each file below says why it was refused."
      />
    </div>
  );
}

function Tile({
  label,
  value,
  hint,
  tone = "neutral",
}: {
  label: string;
  value: number | string;
  hint?: string;
  tone?: "neutral" | "ok" | "warn" | "danger" | "accent";
}) {
  const accent = {
    neutral: "text-ink",
    ok: "text-ok",
    warn: "text-warn",
    danger: "text-danger",
    accent: "text-accent",
  }[tone];

  return (
    <div className="rounded-xl border border-line bg-raised px-3.5 py-3">
      <div className="text-xs text-ink-muted">{label}</div>
      <div className={cn("tnum mt-1 text-xl font-semibold", accent)}>{value}</div>
      {hint && <div className="mt-0.5 text-xs text-ink-faint">{hint}</div>}
    </div>
  );
}

function FileGroup({
  title,
  tone,
  icon,
  files,
  blurb,
  onPreview,
}: {
  title: string;
  tone: "ok" | "warn" | "danger";
  icon: React.ReactNode;
  files: PreflightFile[];
  blurb?: string;
  onPreview: (file: PreflightFile) => void;
}) {
  if (files.length === 0) return null;

  return (
    <section>
      <div className="mb-1.5 flex items-center gap-2">
        {icon}
        <h3 className="text-sm font-medium">{title}</h3>
        <Badge tone={tone}>{files.length}</Badge>
      </div>
      {blurb && <p className="mb-2 text-xs text-ink-muted">{blurb}</p>}

      <div className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-surface">
        {files.map((file) => (
          <FileRow key={file.id} file={file} onPreview={onPreview} />
        ))}
      </div>
    </section>
  );
}

function FileRow({
  file,
  onPreview,
}: {
  file: PreflightFile;
  onPreview: (file: PreflightFile) => void;
}) {
  const body = (
    <>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <FileText className="h-3.5 w-3.5 shrink-0 text-ink-faint" />
          <span className="truncate text-sm">{file.filename}</span>
          {file.code === "retry" && <Badge tone="info">retry</Badge>}
        </div>
        {file.source_archive && (
          <div className="mt-0.5 pl-5.5 text-xs text-ink-faint">
            in {file.source_archive}
          </div>
        )}
        {file.reason && (
          <div className="mt-0.5 pl-5.5 text-xs text-ink-muted">{file.reason}</div>
        )}
      </div>

      <div className="shrink-0 text-right text-xs text-ink-faint">
        {file.page_count != null && (
          <div className="tnum">
            {file.page_count} page{file.page_count === 1 ? "" : "s"}
          </div>
        )}
        <div className="tnum">{formatBytes(file.byte_size)}</div>
        {file.estimated_cost_usd && (
          <div className="tnum text-accent">{formatCostUsd(file.estimated_cost_usd)}</div>
        )}
      </div>
    </>
  );

  // A rejected file has no stored content, so there is nothing to open. Rendering
  // it as a dead button would be a worse lie than rendering it as text.
  if (!file.previewable) {
    return <div className="flex items-start gap-3 px-4 py-2.5">{body}</div>;
  }

  return (
    <button
      type="button"
      onClick={() => onPreview(file)}
      title={`Preview ${file.filename}`}
      className="flex w-full items-start gap-3 px-4 py-2.5 text-left transition hover:bg-raised"
    >
      {body}
    </button>
  );
}

function ReviewFooter({
  totals,
  pending,
  onCancel,
  onProceed,
}: {
  totals: PreflightResponse["totals"];
  pending: boolean;
  onCancel: () => void;
  onProceed: () => void;
}) {
  const skipped = totals.duplicates + totals.rejected;

  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="text-xs text-ink-muted">
        {totals.ready > 0 ? (
          <>
            <span className="font-medium text-ink">
              {totals.ready} file{totals.ready === 1 ? "" : "s"}
            </span>{" "}
            will be processed for about{" "}
            <span className="font-medium text-ink">
              {formatCostUsd(totals.estimated_cost_usd)}
            </span>
            {skipped > 0 && <> · {skipped} skipped</>}
          </>
        ) : (
          <>Nothing to process.</>
        )}
      </div>
      <div className="flex items-center gap-2">
        <Button variant="ghost" onClick={onCancel} disabled={pending}>
          Cancel
        </Button>
        <Button
          variant="primary"
          onClick={onProceed}
          pending={pending}
          disabled={totals.ready === 0}
        >
          {pending
            ? "Starting…"
            : `Process ${totals.ready} file${totals.ready === 1 ? "" : "s"}`}
        </Button>
      </div>
    </div>
  );
}

// ══════════════════════════════════════════════════════════════════════════════
// Progress phase
// ══════════════════════════════════════════════════════════════════════════════
function RunningBody({ batch }: { batch: UploadResponse | null }) {
  // `undefined` status starts the stream; the hook stops it once the batch
  // reaches a terminal state, so a finished batch does not reconnect for ever.
  const { progress, streaming, timedOut, error } = useBatchProgress(
    batch?.batch_id ?? "",
    batch ? "processing" : undefined,
  );

  if (!batch) return null;

  const documents = progress?.documents ?? [];
  const done = documents.filter((d) =>
    ["completed", "failed", "needs_review", "duplicate"].includes(d.status),
  ).length;
  const percent = documents.length
    ? Math.round((done / documents.length) * 100)
    : 0;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2 text-sm">
          {progress?.is_complete ? (
            <CheckCircle2 className="h-4 w-4 text-ok" />
          ) : (
            <Loader2 className="h-4 w-4 animate-spin text-accent" />
          )}
          <span className="font-medium">
            {progress?.is_complete
              ? "Finished"
              : `${done} of ${documents.length || batch.queued} done`}
          </span>
          {progress && (
            <span className="text-ink-faint">
              · {formatDuration(progress.elapsed_seconds)}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2 text-xs text-ink-muted">
          {progress && (
            <>
              <span>{progress.invoices_total} invoices found</span>
              {progress.invoices_needing_review > 0 && (
                <Badge tone="warn">{progress.invoices_needing_review} need review</Badge>
              )}
              {progress.invoices_pushed > 0 && (
                <Badge tone="ok">{progress.invoices_pushed} pushed</Badge>
              )}
            </>
          )}
        </div>
      </div>

      <div className="h-1.5 overflow-hidden rounded-full bg-raised">
        <div
          className="h-full rounded-full bg-accent transition-[width] duration-500"
          style={{ width: `${Math.max(percent, progress ? 2 : 0)}%` }}
        />
      </div>

      {error != null && <ErrorState error={error} />}

      {timedOut && (
        <Notice tone="warn" title="Stopped following this batch">
          The progress stream timed out. The work itself is unaffected — open the
          batch to see where it got to.
        </Notice>
      )}

      {!streaming && !progress && !error && (
        <Notice tone="info" title="Queued">
          Waiting for a worker to pick these up. If nothing moves, no worker is
          running.
        </Notice>
      )}

      <div className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-surface">
        {documents.map((doc) => (
          <div key={doc.id} className="flex items-center gap-3 px-4 py-2.5">
            <div className="min-w-0 flex-1">
              <div className="truncate text-sm">{doc.filename}</div>
              <div className="text-xs text-ink-muted">
                {documentStep(doc.status)}
                {doc.invoice_count > 0 && (
                  <>
                    {" "}
                    · {doc.invoice_count} invoice{doc.invoice_count === 1 ? "" : "s"}
                  </>
                )}
              </div>
              {doc.error_message && (
                <div className="mt-0.5 text-xs text-danger">{doc.error_message}</div>
              )}
            </div>
            <StatusBadge status={doc.status} />
          </div>
        ))}
        {documents.length === 0 && (
          <div className="px-4 py-6 text-center text-sm text-ink-muted">
            Waiting for the first update…
          </div>
        )}
      </div>

      {progress?.documents_truncated && (
        <p className="text-xs text-ink-faint">
          Showing the first {documents.length} of {progress.document_count} files. The
          counts above cover all of them.
        </p>
      )}

      {batch.rejected > 0 && (
        <p className="flex items-start gap-2 text-xs text-ink-muted">
          <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ink-faint" />
          {batch.rejected} file{batch.rejected === 1 ? " was" : "s were"} skipped at
          ingest and {batch.rejected === 1 ? "is" : "are"} not listed here.
        </p>
      )}
    </div>
  );
}

function RunningFooter({
  batchId,
  onClose,
  onOpenBatch,
}: {
  batchId: string | undefined;
  onClose: () => void;
  onOpenBatch: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <p className="flex items-center gap-1.5 text-xs text-ink-faint">
        <RotateCw className="h-3 w-3" />
        Closing this does not stop anything — the work runs on the server.
      </p>
      <div className="flex items-center gap-2">
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
        <Button variant="primary" onClick={onOpenBatch} disabled={!batchId}>
          Open batch
        </Button>
      </div>
    </div>
  );
}
