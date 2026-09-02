"use client";

/**
 * The PDF viewer, rendered by us rather than by the browser.
 *
 * It replaced `<iframe src={blobUrl}>`, which worked but was never really ours:
 * Chromium's built-in viewer brings its own toolbar in its own greys with its
 * own type, ignores the theme, cannot be told to open at a page in a way that
 * survives a reload, and looks different in every browser. On a screen whose
 * whole job is comparing a document against the fields extracted from it, a
 * second visual language down the left-hand side is a real cost.
 *
 * So: PDF.js draws each page onto a canvas (`pdf-page.tsx`), and everything
 * around it — toolbar, page chrome, empty and error states — is built from the
 * same primitives and tokens as the rest of the app.
 *
 * What is deliberately kept from the native viewer: **selectable text**. PDF.js
 * lays transparent spans over the canvas, so copying an invoice number still
 * works and so does find-in-page. Losing that would have made this prettier and
 * worse.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  FileWarning,
  Minus,
  Plus,
  RotateCw,
  Scan,
} from "lucide-react";

import { PdfPage } from "@/components/pdf/pdf-page";
import { Button, Spinner, cn } from "@/components/ui";
import {
  MAX_ZOOM,
  MIN_ZOOM,
  PDF_ASSET_OPTIONS,
  loadPdfjs,
  nextZoom,
} from "@/lib/pdfjs";
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "@/lib/pdfjs";

/** Gap between pages, and the padding around them. Matches the app's rhythm. */
const PAGE_GAP = 16;

export type PdfSource = (signal: AbortSignal) => Promise<Blob>;

export function PdfDocumentView({
  load,
  filename,
  initialPage = 1,
  className,
  /** Reset the viewer when the underlying document changes. */
  sourceKey,
}: {
  load: PdfSource;
  filename?: string | null;
  initialPage?: number;
  className?: string;
  sourceKey: string;
}) {
  const [doc, setDoc] = useState<PDFDocumentProxy | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [blob, setBlob] = useState<Blob | null>(null);

  const [page, setPage] = useState(initialPage);
  const [zoom, setZoom] = useState(1);
  const [fitWidth, setFitWidth] = useState(true);
  const [rotation, setRotation] = useState(0);
  // The page's own size at scale 1, rotation 0. Fit-to-width divides the port
  // by whichever edge is currently horizontal, so both are needed.
  const [natural, setNatural] = useState<{ width: number; height: number } | null>(
    null,
  );

  const scrollRef = useRef<HTMLDivElement>(null);
  const [scrollRoot, setScrollRoot] = useState<HTMLElement | null>(null);
  const [portWidth, setPortWidth] = useState(0);

  // ── Load ──
  useEffect(() => {
    const controller = new AbortController();
    // The *loading task* owns teardown in PDF.js 6, not the document proxy —
    // `PDFDocumentProxy` only has `cleanup()`, which frees cached page resources
    // but leaves the worker holding the parsed file.
    let task: PDFDocumentLoadingTask | null = null;

    void (async () => {
      try {
        setError(null);
        setDoc(null);
        setBlob(null);
        setPage(initialPage);
        setNatural(null);

        const [pdfjs, downloaded] = await Promise.all([
          loadPdfjs(),
          load(controller.signal),
        ]);
        if (controller.signal.aborted) return;
        setBlob(downloaded);

        // PDF.js takes ownership of the buffer it is handed and detaches it, so
        // this must be a copy the caller is not also holding.
        const data = new Uint8Array(await downloaded.arrayBuffer());
        if (controller.signal.aborted) return;

        const loading = pdfjs.getDocument({ data, ...PDF_ASSET_OPTIONS });
        task = loading;
        const loaded = await loading.promise;
        if (controller.signal.aborted) return;
        setDoc(loaded);
      } catch (err) {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err : new Error(String(err)));
      }
    })();

    return () => {
      controller.abort();
      // Frees the worker's copy of the document. Without it, opening fifty
      // invoices in a review session leaks fifty parsed PDFs into the worker.
      void task?.destroy();
    };
  }, [sourceKey, load, initialPage]);

  // ── Track the scroll port so fit-to-width has something to fit to ──
  useEffect(() => {
    const node = scrollRef.current;
    setScrollRoot(node);
    if (!node) return;

    const observer = new ResizeObserver(([entry]) => {
      setPortWidth(entry.contentRect.width);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [doc]);

  const rotated = rotation % 180 !== 0;
  const effectiveScale = useMemo(() => {
    if (!fitWidth || !natural || !portWidth) return zoom;
    // Rotating by 90° swaps which edge faces across the port, so fit-to-width
    // has to divide by the height. Measuring only the width would make every
    // rotated landscape page overflow its container.
    const basis = rotated ? natural.height : natural.width;
    const available = portWidth - PAGE_GAP * 2;
    return Math.min(Math.max(available / basis, MIN_ZOOM), MAX_ZOOM);
  }, [fitWidth, natural, portWidth, zoom, rotated]);

  // Measured from page 1 only. A PDF can mix page sizes, but sizing the view to
  // whichever page happened to render last would resize the document under the
  // reader as they scroll.
  const onMeasured = useCallback((size: { width: number; height: number }) => {
    setNatural((current) => current ?? size);
  }, []);

  const goTo = useCallback((target: number) => {
    const root = scrollRef.current;
    const node = root?.querySelector<HTMLElement>(`[data-page="${target}"]`);
    if (!node || !root) return;
    root.scrollTo({ top: node.offsetTop - PAGE_GAP, behavior: "smooth" });
  }, []);

  // Jump to the invoice's own first page once the document is ready. One PDF can
  // hold several invoices, and opening at page 1 for the third of them means the
  // reviewer starts by scrolling to find what they came for.
  useEffect(() => {
    if (!doc || initialPage <= 1) return;
    const timer = window.setTimeout(() => goTo(initialPage), 60);
    return () => window.clearTimeout(timer);
  }, [doc, initialPage, goTo]);

  function changeZoom(direction: 1 | -1) {
    setFitWidth(false);
    setZoom((current) => nextZoom(fitWidth ? effectiveScale : current, direction));
  }

  if (error) {
    return (
      <Shell className={className}>
        <div className="flex h-full min-h-64 flex-col items-center justify-center gap-2 p-6 text-center">
          <FileWarning className="h-6 w-6 text-ink-faint" />
          <p className="text-sm font-medium">Could not load the PDF</p>
          <p className="max-w-sm text-xs text-ink-muted">{error.message}</p>
        </div>
      </Shell>
    );
  }

  return (
    <Shell className={className}>
      <Toolbar
        filename={filename}
        page={page}
        pageCount={doc?.numPages ?? 0}
        scale={effectiveScale}
        fitWidth={fitWidth}
        ready={Boolean(doc)}
        onPrev={() => goTo(Math.max(1, page - 1))}
        onNext={() => goTo(Math.min(doc?.numPages ?? 1, page + 1))}
        onZoomIn={() => changeZoom(1)}
        onZoomOut={() => changeZoom(-1)}
        onFitWidth={() => setFitWidth((v) => !v)}
        onRotate={() => setRotation((r) => (r + 90) % 360)}
        onDownload={
          blob
            ? () => {
                const url = URL.createObjectURL(blob);
                const link = document.createElement("a");
                link.href = url;
                link.download = filename ?? "invoice.pdf";
                link.click();
                // Revoked on the next tick: revoking synchronously can beat the
                // browser to reading the URL and produce an empty download.
                window.setTimeout(() => URL.revokeObjectURL(url), 0);
              }
            : undefined
        }
      />

      <div
        ref={scrollRef}
        className="min-h-0 flex-1 overflow-auto bg-canvas"
        style={{ padding: PAGE_GAP }}
      >
        {!doc ? (
          <div className="flex h-full min-h-64 items-center justify-center">
            <Spinner label="Loading PDF…" />
          </div>
        ) : (
          <div className="flex flex-col items-center" style={{ gap: PAGE_GAP }}>
            {Array.from({ length: doc.numPages }, (_, index) => (
              <PdfPage
                key={index + 1}
                doc={doc}
                pageNumber={index + 1}
                scale={effectiveScale}
                rotation={rotation}
                scrollRoot={scrollRoot}
                onMeasured={index === 0 ? onMeasured : undefined}
                onVisible={setPage}
              />
            ))}
          </div>
        )}
      </div>
    </Shell>
  );
}

function Shell({
  children,
  className,
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex h-full min-h-0 flex-col overflow-hidden rounded-xl border border-line bg-surface",
        className,
      )}
    >
      {children}
    </div>
  );
}

// ══════════════════════════════════════════════════════════════════════════════
// Toolbar
//
// Built from the same tokens as every other control in the app, so it reads as
// part of the page rather than as a browser artefact embedded in it. Grouped
// left-to-right by what the control acts on: the document, then the view.
// ══════════════════════════════════════════════════════════════════════════════
function Toolbar({
  filename,
  page,
  pageCount,
  scale,
  fitWidth,
  ready,
  onPrev,
  onNext,
  onZoomIn,
  onZoomOut,
  onFitWidth,
  onRotate,
  onDownload,
}: {
  filename?: string | null;
  page: number;
  pageCount: number;
  scale: number;
  fitWidth: boolean;
  ready: boolean;
  onPrev: () => void;
  onNext: () => void;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onFitWidth: () => void;
  onRotate: () => void;
  onDownload?: () => void;
}) {
  return (
    <div className="flex shrink-0 flex-wrap items-center gap-x-1 gap-y-2 border-b border-line bg-raised px-2.5 py-2">
      <span
        className="mr-auto min-w-0 max-w-[16rem] truncate pl-1 text-xs text-ink-muted"
        title={filename ?? undefined}
      >
        {filename ?? "Source document"}
      </span>

      <ToolGroup>
        <ToolButton label="Previous page" onClick={onPrev} disabled={!ready || page <= 1}>
          <ChevronLeft className="h-3.5 w-3.5" />
        </ToolButton>
        <span className="tnum select-none px-1 text-xs text-ink-muted" aria-live="polite">
          {ready ? `${page} / ${pageCount}` : "— / —"}
        </span>
        <ToolButton
          label="Next page"
          onClick={onNext}
          disabled={!ready || page >= pageCount}
        >
          <ChevronRight className="h-3.5 w-3.5" />
        </ToolButton>
      </ToolGroup>

      <ToolGroup>
        <ToolButton
          label="Zoom out"
          onClick={onZoomOut}
          disabled={!ready || scale <= MIN_ZOOM}
        >
          <Minus className="h-3.5 w-3.5" />
        </ToolButton>
        <span className="tnum w-11 select-none text-center text-xs text-ink-muted">
          {ready ? `${Math.round(scale * 100)}%` : "—"}
        </span>
        <ToolButton label="Zoom in" onClick={onZoomIn} disabled={!ready || scale >= MAX_ZOOM}>
          <Plus className="h-3.5 w-3.5" />
        </ToolButton>
      </ToolGroup>

      <ToolGroup>
        <ToolButton
          label="Fit to width"
          onClick={onFitWidth}
          disabled={!ready}
          active={fitWidth}
        >
          <Scan className="h-3.5 w-3.5" />
        </ToolButton>
        <ToolButton label="Rotate 90°" onClick={onRotate} disabled={!ready}>
          <RotateCw className="h-3.5 w-3.5" />
        </ToolButton>
      </ToolGroup>

      <Button size="sm" variant="ghost" onClick={onDownload} disabled={!onDownload}>
        <Download className="h-3.5 w-3.5" />
        Download
      </Button>
    </div>
  );
}

function ToolGroup({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-center gap-0.5 rounded-lg border border-line bg-surface p-0.5">
      {children}
    </div>
  );
}

function ToolButton({
  label,
  onClick,
  disabled,
  active,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  active?: boolean;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={label}
      aria-label={label}
      aria-pressed={active}
      className={cn(
        "rounded-md p-1.5 transition",
        active
          ? "bg-accent-soft text-accent"
          : "text-ink-muted hover:bg-raised hover:text-ink",
        disabled && "cursor-not-allowed opacity-40 hover:bg-transparent hover:text-ink-muted",
      )}
    >
      {children}
    </button>
  );
}
