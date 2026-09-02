"use client";

/**
 * One rendered page: a canvas, plus an invisible text layer over it.
 *
 * **Rendered only when near the viewport.** A 60-line invoice is two pages, but
 * a batch of scans can be sixty, and rasterising all of them at once locks the
 * tab for seconds and holds tens of megabytes of bitmaps. An IntersectionObserver
 * with a generous root margin renders a page just before it scrolls into view
 * and releases the bitmap once it is well clear.
 *
 * **The canvas is sized twice.** Its backing store is `viewport × devicePixelRatio`
 * so text is sharp on a retina display; its CSS box is the unscaled viewport, so
 * layout still measures in CSS pixels. Skipping the first would render a soft,
 * upscaled page — which on an invoice is the difference between reading a total
 * and guessing at it.
 *
 * **The text layer is why this is not an image.** PDF.js positions transparent
 * spans over the canvas at the same coordinates as the glyphs beneath, so a
 * reviewer can select and copy an invoice number instead of retyping it, and the
 * browser's own find-in-page works. That is the one real thing the native
 * Chromium viewer gave us, and dropping it would have made this a downgrade.
 */

import { useEffect, useRef, useState } from "react";

import { cn } from "@/components/ui";
import { loadPdfjs } from "@/lib/pdfjs";
import type { PDFDocumentProxy } from "@/lib/pdfjs";

/** How far outside the scroll port a page starts rendering, as a multiple of it. */
const RENDER_MARGIN = "150% 0px";

export function PdfPage({
  doc,
  pageNumber,
  scale,
  rotation,
  scrollRoot,
  onMeasured,
  onVisible,
}: {
  doc: PDFDocumentProxy;
  pageNumber: number;
  scale: number;
  rotation: number;
  scrollRoot: HTMLElement | null;
  /** Unrotated, unscaled page size, so the toolbar can compute fit-to-width. */
  onMeasured?: (size: { width: number; height: number }) => void;
  onVisible?: (pageNumber: number) => void;
}) {
  const holder = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const textRef = useRef<HTMLDivElement>(null);
  const [box, setBox] = useState<{ width: number; height: number } | null>(null);
  const [active, setActive] = useState(false);
  const [drawn, setDrawn] = useState(false);

  // ── Visibility ──
  useEffect(() => {
    const node = holder.current;
    if (!node) return;

    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          setActive(entry.isIntersecting);
          // A page counts as "the one you are looking at" only once it covers a
          // real share of the port; otherwise the counter flickers between two
          // pages while a page break crosses the middle of the screen.
          if (entry.isIntersecting && entry.intersectionRatio > 0.5) {
            onVisible?.(pageNumber);
          }
        }
      },
      { root: scrollRoot, rootMargin: RENDER_MARGIN, threshold: [0, 0.5, 1] },
    );

    observer.observe(node);
    return () => observer.disconnect();
  }, [scrollRoot, pageNumber, onVisible]);

  // ── Measure, so the placeholder reserves the right height before it renders ──
  useEffect(() => {
    let cancelled = false;

    void (async () => {
      const page = await doc.getPage(pageNumber);
      if (cancelled) return;
      const viewport = page.getViewport({ scale, rotation });
      setBox({ width: viewport.width, height: viewport.height });

      const natural = page.getViewport({ scale: 1, rotation: 0 });
      onMeasured?.({ width: natural.width, height: natural.height });
    })();

    return () => {
      cancelled = true;
    };
  }, [doc, pageNumber, scale, rotation, onMeasured]);

  // ── Render ──
  useEffect(() => {
    if (!active) return;

    let cancelled = false;
    let task: { cancel: () => void } | null = null;

    void (async () => {
      const pdfjs = await loadPdfjs();
      const page = await doc.getPage(pageNumber);
      if (cancelled) return;

      const canvas = canvasRef.current;
      const context = canvas?.getContext("2d", { alpha: false });
      if (!canvas || !context) return;

      const viewport = page.getViewport({ scale, rotation });
      // Capped: a 4× zoom on a 3× display would allocate a backing store nine
      // times the pixels of the screen for no visible gain.
      const dpr = Math.min(window.devicePixelRatio || 1, 2);

      canvas.width = Math.floor(viewport.width * dpr);
      canvas.height = Math.floor(viewport.height * dpr);
      canvas.style.width = `${Math.floor(viewport.width)}px`;
      canvas.style.height = `${Math.floor(viewport.height)}px`;

      const renderTask = page.render({
        canvas,
        canvasContext: context,
        viewport,
        transform: dpr === 1 ? undefined : [dpr, 0, 0, dpr, 0, 0],
      });
      task = renderTask;

      try {
        await renderTask.promise;
      } catch (error) {
        // A cancellation is this effect's own teardown — a zoom or a rotate
        // supersedes the render in flight — and is not a failure to report.
        if ((error as { name?: string })?.name === "RenderingCancelledException") return;
        throw error;
      }
      if (cancelled) return;
      setDrawn(true);

      // ── Selectable text over the bitmap ──
      const container = textRef.current;
      if (!container) return;
      container.replaceChildren();
      container.style.setProperty("--scale-factor", String(scale));

      const textLayer = new pdfjs.TextLayer({
        textContentSource: page.streamTextContent(),
        container,
        viewport,
      });
      await textLayer.render();
    })();

    return () => {
      cancelled = true;
      task?.cancel();
    };
  }, [doc, pageNumber, scale, rotation, active]);

  // ── Release the bitmap once well out of view ──
  useEffect(() => {
    if (active) return;
    const canvas = canvasRef.current;
    if (!canvas) return;

    // Zero-sizing frees the backing store; the placeholder below keeps the
    // scroll height, so nothing jumps as pages are dropped and re-rendered.
    canvas.width = 0;
    canvas.height = 0;
    textRef.current?.replaceChildren();
    setDrawn(false);
  }, [active]);

  return (
    <div
      ref={holder}
      data-page={pageNumber}
      className="relative mx-auto"
      style={box ? { width: box.width, height: box.height } : undefined}
    >
      <div
        className={cn(
          "absolute inset-0 rounded-sm bg-white shadow-sm ring-1 ring-line",
          // The sheet itself is white in both themes — a PDF is a printed page,
          // and tinting it would misrepresent the document.
          !drawn && "animate-pulse",
        )}
      />
      <canvas
        ref={canvasRef}
        className="relative block rounded-sm"
        aria-label={`Page ${pageNumber}`}
      />
      <div ref={textRef} className="pdf-text-layer" aria-hidden="true" />
    </div>
  );
}
