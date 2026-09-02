"use client";

import { useCallback, useRef, useState } from "react";
import { FileUp, Info, X } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import { UploadReviewModal } from "@/components/upload-review-modal";
import {
  Badge,
  Button,
  Card,
  ErrorState,
  Notice,
  SectionTitle,
  cn,
} from "@/components/ui";
import {
  EXTRACTION_MODES,
  type ExtractionMode,
  type PreflightResponse,
} from "@/lib/api";
import { formatBytes } from "@/lib/format";
import { useMe, usePreflight } from "@/lib/hooks";

export default function UploadPage() {
  const { data: me } = useMe();
  const preflight = usePreflight();

  const [files, setFiles] = useState<File[]>([]);
  const [mode, setMode] = useState<ExtractionMode>("llm_vision");
  const [dragging, setDragging] = useState(false);
  const [review, setReview] = useState<PreflightResponse | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const addFiles = useCallback((incoming: FileList | File[]) => {
    setFiles((current) => {
      // De-dupe on name+size so dropping the same folder twice does not send
      // everything twice. The backend hashes and dedupes for real; this is just
      // to keep the list honest before it is sent.
      const seen = new Set(current.map((f) => `${f.name}:${f.size}`));
      const added = Array.from(incoming).filter(
        (f) => !seen.has(`${f.name}:${f.size}`),
      );
      return [...current, ...added];
    });
  }, []);

  /**
   * Ask the server what these files are before committing to any of them.
   *
   * This is the *only* path to processing now. It creates nothing — no batch, no
   * documents, no queued work, no LLM call — so the review dialog is free to
   * open and free to cancel. Everything the user sees in it comes from the same
   * intake code the real ingest runs, so it cannot promise a different outcome.
   */
  function analyse() {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    form.append("extraction_mode", mode);

    preflight.mutate(form, { onSuccess: setReview });
  }

  function closeReview() {
    setReview(null);
    setFiles([]);
    if (inputRef.current) inputRef.current.value = "";
  }

  const canUpload = me?.can_approve ?? true;
  const totalBytes = files.reduce((sum, f) => sum + f.size, 0);

  return (
    <>
      <PageHeader
        title="Upload invoices"
        description="A single PDF, several PDFs, or a .zip of PDFs. One bad file never fails the batch."
      />

      {!canUpload && (
        <div className="mb-6">
          <Notice tone="warn" title="Read-only account">
            Uploading requires the <strong>approver</strong> role. Yours is{" "}
            <strong>{me?.role}</strong> — an administrator can change it.
          </Notice>
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-[1.5fr_1fr]">
        <div className="min-w-0 space-y-6">
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              if (e.dataTransfer.files?.length) addFiles(e.dataTransfer.files);
            }}
            className={cn(
              "rounded-xl border-2 border-dashed px-6 py-12 text-center transition",
              dragging
                ? "border-accent bg-accent-soft"
                : "border-line-strong bg-raised hover:border-accent-line",
            )}
          >
            <FileUp
              className={cn(
                "mx-auto h-8 w-8",
                dragging ? "text-accent" : "text-ink-faint",
              )}
            />
            <p className="mt-3 text-sm font-medium">Drop PDFs or a .zip here</p>
            <p className="mt-1 text-sm text-ink-muted">or</p>
            <div className="mt-3">
              <Button
                variant="secondary"
                onClick={() => inputRef.current?.click()}
              >
                Choose files
              </Button>
            </div>
            <input
              ref={inputRef}
              type="file"
              multiple
              accept="application/pdf,.pdf,application/zip,.zip"
              className="hidden"
              onChange={(e) => e.target.files && addFiles(e.target.files)}
            />
            <p className="mt-4 text-xs text-ink-faint">
              PDFs are magic-byte sniffed, not trusted by extension. Encrypted
              PDFs, zip bombs and zip-slip paths are rejected with a reason.
            </p>
          </div>

          {files.length > 0 && (
            <section>
              <SectionTitle
                action={
                  <button
                    onClick={() => setFiles([])}
                    className="text-xs text-ink-muted hover:text-ink"
                  >
                    Clear all
                  </button>
                }
              >
                {files.length} file{files.length === 1 ? "" : "s"} ·{" "}
                {formatBytes(totalBytes)}
              </SectionTitle>

              <div className="divide-y divide-line overflow-hidden rounded-xl border border-line bg-surface">
                {files.map((file, index) => (
                  <div
                    key={`${file.name}:${file.size}`}
                    className="flex items-center justify-between gap-3 px-4 py-2.5"
                  >
                    <div className="min-w-0">
                      <div className="truncate text-sm">{file.name}</div>
                      <div className="text-xs text-ink-faint">
                        {formatBytes(file.size)}
                      </div>
                    </div>
                    <button
                      aria-label={`Remove ${file.name}`}
                      onClick={() =>
                        setFiles((f) => f.filter((_, i) => i !== index))
                      }
                      className="shrink-0 rounded p-1 text-ink-faint transition hover:bg-raised hover:text-ink"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  </div>
                ))}
              </div>

              <div className="mt-4 flex items-center gap-3">
                <Button
                  variant="primary"
                  pending={preflight.isPending}
                  disabled={!canUpload}
                  onClick={analyse}
                >
                  {preflight.isPending
                    ? "Checking…"
                    : `Review ${files.length} file${files.length === 1 ? "" : "s"}`}
                </Button>
                <span className="text-xs text-ink-faint">
                  Mode: {EXTRACTION_MODES.find((m) => m.value === mode)?.label}
                </span>
              </div>
              <p className="mt-2 text-xs text-ink-faint">
                You will see what each file is, and what it will cost, before
                anything is processed.
              </p>
            </section>
          )}

          {preflight.error && <ErrorState error={preflight.error} />}
        </div>

        <div className="min-w-0">
          <SectionTitle>Extraction mode</SectionTitle>
          <div className="space-y-3">
            {EXTRACTION_MODES.map((option) => (
              <label
                key={option.value}
                className={cn(
                  "block cursor-pointer rounded-xl border p-4 transition",
                  mode === option.value
                    ? "border-accent bg-accent-soft"
                    : "border-line bg-surface hover:border-line-strong",
                )}
              >
                <div className="flex items-center gap-2.5">
                  <input
                    type="radio"
                    name="extraction_mode"
                    value={option.value}
                    checked={mode === option.value}
                    onChange={() => setMode(option.value)}
                    className="accent-accent"
                  />
                  <span className="text-sm font-medium">{option.label}</span>
                  {option.value === "llm_vision" && (
                    <Badge tone="neutral">default</Badge>
                  )}
                </div>
                <p className="mt-1.5 pl-6 text-xs text-ink-muted">
                  {option.blurb}
                </p>
              </label>
            ))}
          </div>

          <div className="mt-4">
            <Card>
              <div className="flex gap-2.5 text-xs text-ink-muted">
                <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ink-faint" />
                <p>
                  Both modes produce the identical JSON schema, so everything
                  downstream is mode-agnostic. Parse results are cached forever
                  by file hash — re-uploading the same PDF never re-parses and
                  never re-bills.
                </p>
              </div>
            </Card>
          </div>
        </div>
      </div>

      <UploadReviewModal
        preflight={review}
        mode={mode}
        onClose={closeReview}
      />
    </>
  );
}
