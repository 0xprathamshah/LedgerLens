/**
 * Display formatting.
 *
 * The money rule from `api.ts` holds here too: `formatMoney` takes the backend's
 * decimal **string** and formats it for reading. It never parses to a float for
 * arithmetic — `Intl.NumberFormat` is handed a Number only to place separators,
 * and only after the string has already been validated as the authoritative
 * value. Nothing in the UI adds two amounts together; the backend owns totals.
 */

export function formatMoney(
  value: string | null | undefined,
  currency: string | null | undefined = "USD",
): string {
  if (value === null || value === undefined || value === "") return "—";

  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return value; // show the raw string rather than lie

  try {
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: (currency || "USD").toUpperCase(),
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(parsed);
  } catch {
    // Unknown/absent ISO code — still show the number, plus whatever we were given.
    return `${currency ?? ""} ${parsed.toFixed(2)}`.trim();
  }
}

/**
 * A cost estimate, which is usually a fraction of a cent.
 *
 * `formatMoney` pins two decimals and would render a one-page invoice's $0.0045
 * as **$0.00** — a number that tells the reader nothing and looks like a bug. So
 * small amounts keep enough decimals to stay meaningful, and anything a person
 * would recognise as real money formats normally.
 */
export function formatCostUsd(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return value;
  if (parsed === 0) return "$0.00";

  const decimals = parsed < 0.01 ? 4 : parsed < 1 ? 3 : 2;
  return new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(parsed);
}

/** Elapsed wall-clock, for the live progress modal. `95` -> `1m 35s`. */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m ${total % 60}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/**
 * What a document is actually doing, in words a person can act on.
 *
 * The raw status is a state-machine label (`segmenting`, `gl_coding`); this is
 * the sentence that belongs next to a spinner. Anything unmapped falls back to
 * `humanise` rather than showing nothing.
 */
const DOCUMENT_STEP: Record<string, string> = {
  uploaded: "Waiting for a worker",
  duplicate: "Skipped — already processed",
  parsing: "Reading the PDF",
  parsed: "Read",
  classifying: "Checking it's an invoice",
  segmenting: "Finding invoice boundaries",
  segmented: "Boundaries found",
  extracting: "Extracting fields",
  extracted: "Fields extracted",
  needs_review: "Needs a human",
  completed: "Done",
  failed: "Failed",
};

export function documentStep(status: string | null | undefined): string {
  if (!status) return "—";
  return DOCUMENT_STEP[status] ?? humanise(status);
}

/** Money without a currency symbol, for dense table columns that carry it in the header. */
export function formatAmount(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return value;
  return new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(parsed);
}

/** Quantities keep their trailing precision trimmed — "1" not "1.0000". */
export function formatQuantity(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return value;
  return String(parsed);
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  }).format(date);
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(date);
}

export function formatRelative(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;

  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  const units: [Intl.RelativeTimeFormatUnit, number][] = [
    ["second", 60],
    ["minute", 60],
    ["hour", 24],
    ["day", 7],
    ["week", 4.348],
    ["month", 12],
    ["year", Infinity],
  ];

  let amount = seconds;
  for (const [unit, step] of units) {
    if (Math.abs(amount) < step) {
      return new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(
        Math.round(amount),
        unit,
      );
    }
    amount /= step;
  }
  return formatDate(value);
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "—";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[unit]}`;
}

export function formatPercent(value: number | null | undefined, digits = 0): string {
  if (value === null || value === undefined) return "—";
  return `${(value * 100).toFixed(digits)}%`;
}

/** `vendor_low_confidence` -> `Vendor low confidence`. */
export function humanise(value: string | null | undefined): string {
  if (!value) return "—";
  const spaced = value.replace(/[_-]+/g, " ").trim();
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

/** Longer, reviewer-facing copy for each review reason. */
export const REVIEW_REASON_COPY: Record<string, { label: string; blurb: string }> = {
  vendor_low_confidence: {
    label: "Vendor · low confidence",
    blurb: "The best vendor match scored below the auto-match threshold.",
  },
  vendor_ambiguous: {
    label: "Vendor · ambiguous",
    blurb:
      "Two vendors scored within 0.05 of each other. High confidence in the wrong one of two near-identical names is the real danger, so this always comes to a human.",
  },
  vendor_not_found: {
    label: "Vendor · not found",
    blurb: "No candidate cleared the floor. Vendors are never auto-created.",
  },
  gl_low_confidence: {
    label: "GL code · low confidence",
    blurb: "The proposed account scored below the auto-apply threshold.",
  },
  validation_failed: {
    label: "Validation failed",
    blurb: "A deterministic rule blocked the push. See the rule table below.",
  },
  extraction_failed: {
    label: "Extraction failed",
    blurb: "The model never produced schema-valid output for this invoice.",
  },
  segmentation_uncertain: {
    label: "Segmentation uncertain",
    blurb: "The page ranges splitting this PDF into invoices need confirming.",
  },
  page_too_large: {
    label: "Page too large",
    blurb:
      "A single page exceeds the per-call token budget on its own. It was not truncated — truncation loses line items, and a lost line item is a wrong total.",
  },
  extraction_truncated: {
    label: "Extraction truncated",
    blurb:
      "The model ran out of output tokens before finishing the JSON, even after re-planning with smaller chunks. The incomplete response was rejected rather than accepted.",
  },
  chunk_conflict: {
    label: "Chunk conflict",
    blurb:
      "A later chunk reported a different invoice number or vendor, which means the document was split in the wrong place.",
  },
  qbo_rejected: {
    label: "QuickBooks rejected",
    blurb: "Intuit returned a business validation fault. Its message is shown verbatim.",
  },
  duplicate_invoice: {
    label: "Duplicate invoice",
    blurb:
      "This bill is already in LedgerLens under a different file. The PDF differs byte for byte, so the upload-time hash check could not see it — the vendor and invoice number, read out of the page, could. It was stopped before it could be coded or pushed.",
  },
};

export function reviewReasonCopy(code: string): { label: string; blurb: string } {
  return REVIEW_REASON_COPY[code] ?? { label: humanise(code), blurb: "" };
}
