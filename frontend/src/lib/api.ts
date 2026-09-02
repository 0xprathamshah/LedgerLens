/**
 * Typed client for the LedgerLens FastAPI backend.
 *
 * Every request carries the Neon Auth access token as a Bearer header. The backend
 * verifies it against the Neon Auth JWKS on its own — the browser is never trusted
 * to assert who it is.
 *
 * **Money is a string everywhere in these types, and that is deliberate.** JSON
 * numbers are IEEE doubles in every browser, so `1035.05` would arrive as a float
 * and any arithmetic done on it inherits exactly the representation error the
 * backend spends so much effort avoiding (`NUMERIC(18,4)`, `Decimal`, never a
 * float). The UI formats these strings for display; it never sums them. When a
 * total is needed, the backend is the one that computes it.
 */

const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string = "unknown",
    readonly details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
  }
}

type RequestOptions = {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  accessToken?: string | null;
  signal?: AbortSignal;
};

export function apiUrl(path: string): string {
  return `${API_BASE}${path}`;
}

/** Build a query string, dropping undefined/null/empty values. */
export function qs(params: Record<string, string | number | boolean | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    search.set(key, String(value));
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export async function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, accessToken, signal } = options;

  const headers: Record<string, string> = { Accept: "application/json" };
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;

  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body; // let the browser set the multipart boundary
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }

  const response = await fetch(apiUrl(path), {
    method,
    headers,
    body: payload,
    signal,
    credentials: "omit",
  });

  if (!response.ok) {
    let code = "unknown";
    let message = `Request failed with ${response.status}`;
    let details: Record<string, unknown> = {};
    try {
      const parsed = await response.json();
      if (parsed?.error) {
        code = parsed.error.code ?? code;
        message = parsed.error.message ?? message;
        details = parsed.error.details ?? {};
      } else if (parsed?.detail) {
        message = typeof parsed.detail === "string" ? parsed.detail : message;
      }
    } catch {
      // Non-JSON error body — keep the generic message.
    }
    throw new ApiError(message, response.status, code, details);
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** Fetch a binary body (the source PDF) as an object URL the browser can render. */
export async function apiFetchBlob(
  path: string,
  options: { accessToken?: string | null; signal?: AbortSignal } = {},
): Promise<Blob> {
  const headers: Record<string, string> = {};
  if (options.accessToken) headers.Authorization = `Bearer ${options.accessToken}`;

  const response = await fetch(apiUrl(path), {
    headers,
    signal: options.signal,
    credentials: "omit",
  });
  if (!response.ok) {
    throw new ApiError(`Could not load the file (${response.status})`, response.status);
  }
  return response.blob();
}

// ══════════════════════════════════════════════════════════════════════════════
// Enums, mirrored from backend/app/db/enums.py
// ══════════════════════════════════════════════════════════════════════════════
export type ExtractionMode = "llm_vision" | "agentic_ocr";

export const EXTRACTION_MODES: { value: ExtractionMode; label: string; blurb: string }[] = [
  {
    value: "llm_vision",
    label: "LLM Vision",
    blurb: "Renders pages to images. Cheaper and fast — right for clean, digital PDFs.",
  },
  {
    value: "agentic_ocr",
    label: "Agentic OCR",
    blurb: "LlamaParse agentic tier. Costlier, but handles scans, small type and dense tables.",
  },
];

export type InvoiceStatus =
  | "extracted"
  | "vendor_matching"
  | "vendor_matched"
  | "gl_coding"
  | "gl_coded"
  | "validating"
  | "validated"
  | "needs_review"
  | "approved"
  | "pushing"
  | "pushed"
  | "rejected"
  | "failed";

export type DocumentStatus =
  | "uploaded"
  | "duplicate"
  | "parsing"
  | "parsed"
  | "classifying"
  | "segmenting"
  | "segmented"
  | "extracting"
  | "extracted"
  | "needs_review"
  | "completed"
  | "failed";

export type BatchStatus =
  | "pending"
  | "processing"
  | "completed"
  | "completed_with_errors"
  | "failed";

export type UserRole = "admin" | "approver" | "viewer";

export type ReviewReason =
  | "vendor_low_confidence"
  | "vendor_ambiguous"
  | "vendor_not_found"
  | "gl_low_confidence"
  | "validation_failed"
  | "extraction_failed"
  | "segmentation_uncertain"
  | "page_too_large"
  | "extraction_truncated"
  | "chunk_conflict"
  | "qbo_rejected"
  | "duplicate_invoice";

// ══════════════════════════════════════════════════════════════════════════════
// Response shapes
// ══════════════════════════════════════════════════════════════════════════════
export type HealthResponse = { status: string; env: string };

export type ReadinessResponse = {
  status: "ok" | "degraded";
  checks: {
    database: string;
    storage_backend: string;
    configured: Record<string, boolean>;
  };
};

export type CircuitsResponse = {
  primary: string;
  fallback: string;
  models: {
    model: string;
    state: "closed" | "open" | "half_open";
    consecutive_failures: number;
    cooldown_until: string | null;
    last_error: string | null;
  }[];
};

/**
 * Whether anything is working the job queue.
 *
 * `stalled` is the field that matters: work is waiting and nothing has claimed
 * it. That is the difference between "this is slow" and "no worker is running",
 * which are indistinguishable from a progress bar alone.
 */
export type QueueHealth = {
  waiting: number;
  scheduled: number;
  running: number;
  dead_lettered: number;
  oldest_wait_seconds: number | null;
  last_activity_seconds: number | null;
  stalled: boolean;
  hint: string | null;
};

export type RejectedFile = {
  filename: string;
  code: string;
  reason: string;
  source_archive: string | null;
};

export type IngestedDocument = {
  document_id: string;
  filename: string;
  page_count: number;
  is_duplicate: boolean;
  duplicate_of_id: string | null;
  message: string;
};

/**
 * One row in the upload review modal.
 *
 * `verdict` is the whole contract: `ready` files are processed, `duplicate` and
 * `rejected` files are shown and skipped. `sha256` is present only for files the
 * server staged — it is both the preview handle and what Proceed sends back.
 */
export type PreflightVerdict = "ready" | "duplicate" | "rejected";

export type PreflightFile = {
  id: string;
  filename: string;
  verdict: PreflightVerdict;
  byte_size: number;
  source_archive: string | null;
  sha256: string | null;
  page_count: number | null;
  /** Money as a string, like everywhere else in this client. */
  estimated_cost_usd: string | null;
  code: string | null;
  reason: string | null;
  duplicate_of_document_id: string | null;
  duplicate_of_filename: string | null;
  duplicate_processed_at: string | null;
  previewable: boolean;
};

export type PreflightTotals = {
  files: number;
  ready: number;
  duplicates: number;
  rejected: number;
  pages: number;
  bytes: number;
  estimated_cost_usd: string;
};

/**
 * Where the estimate came from. `measured` is this account's own spend per page;
 * `default` is a configured fallback on an install with no history yet. The UI
 * says which, because an estimate that hides its own basis invites more trust
 * than it has earned.
 */
export type CostBasis = {
  basis: "measured" | "default";
  usd_per_page: string;
  sample_documents: number;
  sample_pages: number;
  note: string | null;
};

export type PreflightResponse = {
  extraction_mode: ExtractionMode;
  files: PreflightFile[];
  totals: PreflightTotals;
  cost_basis: CostBasis;
  can_proceed: boolean;
  staged_sha256: string[];
};

export type UploadResponse = {
  batch_id: string;
  queued: number;
  duplicates: number;
  rejected: number;
  documents: IngestedDocument[];
  rejected_files: RejectedFile[];
};

export type DocumentOut = {
  id: string;
  batch_id: string;
  filename: string;
  page_count: number | null;
  byte_size: number;
  status: DocumentStatus;
  extraction_mode: ExtractionMode;
  error_code: string | null;
  error_message: string | null;
  duplicate_of_id: string | null;
  invoice_count: number;
  created_at: string;
};

export type BatchOut = {
  id: string;
  source_filename: string | null;
  status: BatchStatus;
  extraction_mode: ExtractionMode;
  document_count: number;
  created_at: string;
  completed_at: string | null;
  rejected_files: RejectedFile[];
  counts_by_status: Record<string, number>;
};

export type BatchDetail = BatchOut & { documents: DocumentOut[] };

export type DocumentProgress = {
  id: string;
  filename: string;
  status: DocumentStatus;
  page_count: number | null;
  invoice_count: number;
  error_message: string | null;
};

export type BatchProgress = {
  batch_id: string;
  status: BatchStatus;
  document_count: number;
  counts_by_status: Record<string, number>;
  invoices_total: number;
  invoices_pushed: number;
  invoices_needing_review: number;
  is_complete: boolean;
  /** Capped server-side; `documents_truncated` says whether rows were dropped. */
  documents: DocumentProgress[];
  documents_truncated: boolean;
  elapsed_seconds: number;
};

export type LineItem = {
  id: string;
  line_no: number;
  page_no: number | null;
  description: string | null;
  quantity: string | null;
  unit_price: string | null;
  amount: string | null;
  gl_account_id: string | null;
  gl_confidence: number | null;
  gl_reason: string | null;
};

export type ValidationResult = {
  rule_code: string;
  severity: "error" | "warn" | "info";
  passed: boolean;
  message: string;
  details: Record<string, unknown>;
};

export type VendorRef = {
  id: string;
  display_name: string;
  qbo_vendor_id: string;
  currency: string | null;
};

export type AccountRef = {
  id: string;
  name: string;
  qbo_account_id: string;
  acct_num: string | null;
  account_type: string | null;
};

export type InvoiceOut = {
  id: string;
  document_id: string;
  page_start: number;
  page_end: number;
  status: InvoiceStatus;
  vendor_raw: string | null;
  invoice_number: string | null;
  invoice_date: string | null;
  due_date: string | null;
  currency: string | null;
  subtotal: string | null;
  tax: string | null;
  shipping: string | null;
  discount: string | null;
  total: string | null;
  po_number: string | null;
  memo: string | null;
  vendor_id: string | null;
  vendor_match_score: number | null;
  gl_account_id: string | null;
  gl_confidence: number | null;
  gl_reason: string | null;
  extraction_model: string | null;
  chunk_count: number;
  created_at: string;
};

export type VendorCandidate = {
  vendor_id?: string;
  display_name?: string;
  score?: number;
  [key: string]: unknown;
};

export type InvoiceDetail = InvoiceOut & {
  filename: string | null;
  line_items: LineItem[];
  validation_results: ValidationResult[];
  vendor: VendorRef | null;
  gl_account: AccountRef | null;
  vendor_candidates: VendorCandidate[];
  qbo_bill_id: string | null;
  open_review_reasons: ReviewReason[];
  /** Set when the pipeline stopped this invoice as a content duplicate (V007). */
  duplicate_of_invoice_id: string | null;
};

export type LineItemPatch = {
  id?: string | null;
  line_no: number;
  page_no?: number | null;
  description?: string | null;
  quantity?: string | null;
  unit_price?: string | null;
  amount?: string | null;
  gl_account_id?: string | null;
};

export type InvoicePatch = {
  invoice_number?: string | null;
  invoice_date?: string | null;
  due_date?: string | null;
  currency?: string | null;
  subtotal?: string | null;
  tax?: string | null;
  shipping?: string | null;
  discount?: string | null;
  total?: string | null;
  memo?: string | null;
  vendor_id?: string | null;
  gl_account_id?: string | null;
  line_items?: LineItemPatch[];
  learn_vendor_alias?: boolean;
};

export type ReviewTask = {
  id: string;
  invoice_id: string;
  reason_code: ReviewReason;
  detail: string | null;
  status: "open" | "in_progress" | "resolved" | "dismissed";
  context: Record<string, unknown>;
  assigned_to: string | null;
  resolved_by: string | null;
  resolved_at: string | null;
  created_at: string;
  vendor_raw: string | null;
  invoice_number: string | null;
  invoice_total: string | null;
  invoice_currency: string | null;
  filename: string | null;
};

export type ReviewSummary = { open_total: number; by_reason: Record<string, number> };

export type Vendor = {
  id: string;
  qbo_vendor_id: string;
  display_name: string;
  normalized_name: string;
  currency: string | null;
  active: boolean;
  default_gl_account_id: string | null;
  alias_count: number;
};

export type GLAccount = {
  id: string;
  qbo_account_id: string;
  acct_num: string | null;
  name: string;
  fully_qualified_name: string | null;
  account_type: string | null;
  classification: string | null;
  active: boolean;
  is_postable: boolean;
};

export type MastersStatus = {
  realm_id: string | null;
  vendor_count: number;
  account_count: number;
  ready: boolean;
  message?: string;
  last_sync_at?: string | null;
};

export type QBOStatus = {
  connected: boolean;
  realm_id: string | null;
  company_name: string | null;
  environment: string | null;
  home_currency: string | null;
  multicurrency_enabled: boolean;
  last_masters_sync_at: string | null;
  access_expires_at: string | null;
  vendor_count: number;
  account_count: number;
};

export type QBOConnect = { authorize_url: string; state: string };

/** The caller's own profile and effective permissions (`GET /api/me`). */
export type Me = {
  auth_user_id: string;
  email: string | null;
  display_name: string | null;
  role: UserRole;
  can_approve: boolean;
  is_admin: boolean;
};

export type UserProfile = {
  id: string;
  auth_user_id: string;
  email: string | null;
  display_name: string | null;
  role: UserRole;
  is_active: boolean;
  last_seen_at: string | null;
  created_at: string;
};

export type CostSummary = {
  window_days: number;
  invoices_processed: number;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_cost_usd: string;
  cost_per_invoice_usd: string;
  by_model: { model: string; calls: number; cost_usd: string; [k: string]: unknown }[];
  by_purpose: { purpose: string; calls: number; cost_usd: string; [k: string]: unknown }[];
};

export type QueueDepth = {
  by_status: Record<string, number>;
  by_type: Record<string, number>;
  oldest_queued_seconds: number | null;
};

export type InvoiceStats = {
  by_status: Record<string, number>;
  total_invoices: number;
  pushed_value: string;
};

export type AuditEntry = {
  id: string;
  /** Timestamp field is `at`, not `created_at` — see routes/admin.py:228. */
  at: string;
  actor: string | null;
  action: string;
  entity_type: string | null;
  entity_id: string | null;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
};

// ══════════════════════════════════════════════════════════════════════════════
// Endpoints
//
// Each takes the access token explicitly so these stay plain functions, usable
// from a server component or a react-query `queryFn` without a hook in between.
// ══════════════════════════════════════════════════════════════════════════════
type Tok = string | null | undefined;

export const api = {
  // ── Identity ──
  me: (t: Tok) => apiFetch<Me>("/api/me", { accessToken: t }),

  // ── Health (public) ──
  health: () => apiFetch<HealthResponse>("/api/health"),
  readiness: () => apiFetch<ReadinessResponse>("/api/health/ready"),
  circuits: (t: Tok) => apiFetch<CircuitsResponse>("/api/health/circuits", { accessToken: t }),
  queueHealth: (t: Tok) => apiFetch<QueueHealth>("/api/health/queue", { accessToken: t }),

  // ── Batches ──
  listBatches: (t: Tok, p: { limit?: number; offset?: number; status?: string } = {}) =>
    apiFetch<BatchOut[]>(`/api/batches${qs(p)}`, { accessToken: t }),
  getBatch: (t: Tok, id: string) =>
    apiFetch<BatchDetail>(`/api/batches/${id}`, { accessToken: t }),
  upload: (t: Tok, form: FormData) =>
    apiFetch<UploadResponse>("/api/batches", { method: "POST", body: form, accessToken: t }),
  /** Analyse an upload without committing it. Stages the bytes server-side. */
  preflight: (t: Tok, form: FormData) =>
    apiFetch<PreflightResponse>("/api/batches/preflight", {
      method: "POST",
      body: form,
      accessToken: t,
    }),
  /**
   * Commit a reviewed upload. Sends only the hashes of the files to keep — the
   * bytes are already staged, so a 50 MB zip is not sent twice.
   */
  uploadStaged: (
    t: Tok,
    files: { sha256: string; filename: string }[],
    mode: ExtractionMode,
  ) => {
    const form = new FormData();
    form.append("staged", JSON.stringify(files));
    form.append("extraction_mode", mode);
    return apiFetch<UploadResponse>("/api/batches", {
      method: "POST",
      body: form,
      accessToken: t,
    });
  },
  /** One staged PDF, for the preview modal stacked over the review modal. */
  stagedPdf: (t: Tok, sha256: string, signal?: AbortSignal) =>
    apiFetchBlob(`/api/batches/preflight/${sha256}/file`, { accessToken: t, signal }),

  // ── Invoices ──
  listInvoices: (
    t: Tok,
    p: {
      status?: string;
      vendor_id?: string;
      batch_id?: string;
      search?: string;
      limit?: number;
      offset?: number;
    } = {},
  ) => apiFetch<InvoiceOut[]>(`/api/invoices${qs(p)}`, { accessToken: t }),
  getInvoice: (t: Tok, id: string) =>
    apiFetch<InvoiceDetail>(`/api/invoices/${id}`, { accessToken: t }),
  patchInvoice: (t: Tok, id: string, patch: InvoicePatch) =>
    apiFetch<InvoiceDetail>(`/api/invoices/${id}`, {
      method: "PATCH",
      body: patch,
      accessToken: t,
    }),
  approveInvoice: (t: Tok, id: string) =>
    apiFetch<InvoiceDetail>(`/api/invoices/${id}/approve`, { method: "POST", accessToken: t }),
  rejectInvoice: (t: Tok, id: string, reason: string) =>
    apiFetch<InvoiceDetail>(`/api/invoices/${id}/reject`, {
      method: "POST",
      body: { reason },
      accessToken: t,
    }),
  retryInvoice: (t: Tok, id: string) =>
    apiFetch<InvoiceDetail>(`/api/invoices/${id}/retry`, { method: "POST", accessToken: t }),
  invoicePdf: (t: Tok, id: string, signal?: AbortSignal) =>
    apiFetchBlob(`/api/invoices/${id}/file`, { accessToken: t, signal }),
  invoiceStats: (t: Tok) => apiFetch<InvoiceStats>("/api/invoices/stats/summary", { accessToken: t }),

  // ── Review ──
  listReview: (
    t: Tok,
    p: { status?: string; reason_code?: string; limit?: number; offset?: number } = {},
  ) => apiFetch<ReviewTask[]>(`/api/review${qs(p)}`, { accessToken: t }),
  reviewSummary: (t: Tok) => apiFetch<ReviewSummary>("/api/review/summary", { accessToken: t }),
  getReviewTask: (t: Tok, id: string) =>
    apiFetch<ReviewTask>(`/api/review/${id}`, { accessToken: t }),
  claimReviewTask: (t: Tok, id: string) =>
    apiFetch<ReviewTask>(`/api/review/${id}/claim`, { method: "POST", accessToken: t }),
  resolveReviewTask: (t: Tok, id: string, action: "approve" | "reject" | "dismiss", note?: string) =>
    apiFetch<ReviewTask>(`/api/review/${id}/resolve`, {
      method: "POST",
      body: { action, note: note ?? null },
      accessToken: t,
    }),

  // ── Masters ──
  listVendors: (
    t: Tok,
    p: { search?: string; active_only?: boolean; limit?: number; offset?: number } = {},
  ) => apiFetch<Vendor[]>(`/api/vendors${qs(p)}`, { accessToken: t }),
  listAccounts: (t: Tok, p: { search?: string; postable_only?: boolean; limit?: number } = {}) =>
    apiFetch<GLAccount[]>(`/api/accounts${qs(p)}`, { accessToken: t }),
  mastersStatus: (t: Tok) => apiFetch<MastersStatus>("/api/masters/status", { accessToken: t }),

  // ── QuickBooks ──
  qboStatus: (t: Tok) => apiFetch<QBOStatus>("/api/qbo/status", { accessToken: t }),
  qboEnvironment: (t: Tok) =>
    apiFetch<{ environment: string; [k: string]: unknown }>("/api/qbo/environment", {
      accessToken: t,
    }),
  qboConnect: (t: Tok) => apiFetch<QBOConnect>("/api/qbo/connect", { accessToken: t }),
  qboReconnect: (t: Tok) =>
    apiFetch<QBOConnect>("/api/qbo/reconnect", { method: "POST", accessToken: t }),
  qboSync: (t: Tok, full = false) =>
    apiFetch<{ queued: boolean; realm_id: string; mode: string }>(`/api/qbo/sync${qs({ full })}`, {
      method: "POST",
      accessToken: t,
    }),
  qboDisconnect: (t: Tok) =>
    apiFetch<{ disconnected: boolean }>("/api/qbo/connection", {
      method: "DELETE",
      accessToken: t,
    }),

  // ── Admin ──
  listUsers: (t: Tok) => apiFetch<UserProfile[]>("/api/admin/users", { accessToken: t }),
  createUser: (
    t: Tok,
    body: { auth_user_id: string; email?: string; display_name?: string; role: UserRole },
  ) => apiFetch<UserProfile>("/api/admin/users", { method: "POST", body, accessToken: t }),
  updateUser: (
    t: Tok,
    id: string,
    body: { role?: UserRole; is_active?: boolean; display_name?: string },
  ) => apiFetch<UserProfile>(`/api/admin/users/${id}`, { method: "PATCH", body, accessToken: t }),
  revokeUser: (t: Tok, id: string) =>
    apiFetch<void>(`/api/admin/users/${id}`, { method: "DELETE", accessToken: t }),
  listAudit: (t: Tok, p: { limit?: number; entity_type?: string; action?: string } = {}) =>
    apiFetch<AuditEntry[]>(`/api/admin/audit${qs(p)}`, { accessToken: t }),

  // ── Metrics ──
  costSummary: (t: Tok, days = 30) =>
    apiFetch<CostSummary>(`/api/metrics/cost${qs({ days })}`, { accessToken: t }),
  queueDepth: (t: Tok) => apiFetch<QueueDepth>("/api/metrics/queue", { accessToken: t }),
  deadLetter: (t: Tok, limit = 50) =>
    apiFetch<Record<string, unknown>[]>(`/api/metrics/dead-letter${qs({ limit })}`, {
      accessToken: t,
    }),
};
