"use client";

/**
 * The one place PDF.js is configured, and the one place it is imported.
 *
 * The import is **dynamic and deferred** for two reasons. It is a large library
 * that only two screens need, so it has no business in the initial bundle; and
 * it touches `DOMMatrix`, `Path2D` and `document` at module scope, none of which
 * exist while Next prerenders on the server. Importing it at the top of a
 * component would break the build even though the component is marked
 * `"use client"` — client components are still prerendered.
 *
 * `loadPdfjs()` memoises the import promise rather than the module, so twenty
 * concurrent callers during one render share a single network fetch and a single
 * initialisation.
 *
 * Every asset URL points at `/pdfjs/`, which `scripts/copy-pdfjs-assets.mjs`
 * fills from `node_modules` before dev and build. Self-hosted deliberately: an
 * invoice tool should not call out to a CDN to draw a document, and a firewalled
 * deploy must still render.
 */

import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "pdfjs-dist";

type Pdfjs = typeof import("pdfjs-dist");

const ASSET_ROOT = "/pdfjs";

let pending: Promise<Pdfjs> | null = null;

export function loadPdfjs(): Promise<Pdfjs> {
  pending ??= import("pdfjs-dist").then((pdfjs) => {
    // Parsing and rasterising happen off the main thread. Without a worker,
    // PDF.js falls back to doing all of it inline and the whole UI — including
    // the dialog's own close button — freezes for the length of every render.
    pdfjs.GlobalWorkerOptions.workerSrc = `${ASSET_ROOT}/pdf.worker.min.mjs`;
    return pdfjs;
  });
  return pending;
}

/**
 * Options every `getDocument` call shares.
 *
 * `standardFontDataUrl` is the one that bites: invoices routinely reference
 * Helvetica or Times without embedding them, and with no metrics to fall back on
 * PDF.js renders those runs as nothing at all — a blank page rather than an
 * error, which is the worst way for this to fail.
 */
export const PDF_ASSET_OPTIONS = {
  standardFontDataUrl: `${ASSET_ROOT}/standard_fonts/`,
  cMapUrl: `${ASSET_ROOT}/cmaps/`,
  cMapPacked: true,
  wasmUrl: `${ASSET_ROOT}/wasm/`,
  iccUrl: `${ASSET_ROOT}/iccs/`,
} as const;

export type { PDFDocumentLoadingTask, PDFDocumentProxy };

/** Zoom stops for the toolbar. Fit-to-width is separate and not on this ladder. */
export const ZOOM_STOPS = [0.5, 0.67, 0.8, 1, 1.25, 1.5, 2, 3, 4] as const;

export const MIN_ZOOM = ZOOM_STOPS[0];
export const MAX_ZOOM = ZOOM_STOPS[ZOOM_STOPS.length - 1];

export function nextZoom(current: number, direction: 1 | -1): number {
  if (direction === 1) {
    return ZOOM_STOPS.find((stop) => stop > current + 0.001) ?? MAX_ZOOM;
  }
  return [...ZOOM_STOPS].reverse().find((stop) => stop < current - 0.001) ?? MIN_ZOOM;
}
