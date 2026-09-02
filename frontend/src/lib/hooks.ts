"use client";

/**
 * React Query bindings over `api`.
 *
 * Tokens are fetched per call rather than cached in React state. They live 15
 * minutes, `authClient.token()` reuses the live session cookie and is cheap, and
 * a token held in a `useState` is a token that goes stale exactly when a long
 * review session finally hits Approve.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryOptions,
} from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  api,
  type BatchProgress,
  type ExtractionMode,
  type InvoicePatch,
  type Me,
} from "@/lib/api";
import { streamSse } from "@/lib/sse";
import { authClient } from "@/lib/auth/client";

export type { Me };

/** Returns an async getter for a fresh access token. */
export function useToken() {
  return useCallback(async (): Promise<string> => {
    const { data, error } = await authClient.token();
    if (error || !data?.token) {
      throw new Error("Could not obtain an access token — try signing in again.");
    }
    return data.token;
  }, []);
}

/**
 * A query whose `queryFn` is handed a fresh token.
 *
 * Auth failures are never retried: a 401 or 403 will not become a 200 by trying
 * again, and retrying only delays the message the user needs to see.
 */
export function useApiQuery<T>(
  key: readonly unknown[],
  fn: (token: string) => Promise<T>,
  options?: Omit<UseQueryOptions<T, Error, T, readonly unknown[]>, "queryKey" | "queryFn">,
) {
  const getToken = useToken();
  return useQuery<T, Error, T, readonly unknown[]>({
    queryKey: key,
    queryFn: async () => fn(await getToken()),
    retry: (failureCount, error) => {
      const status = (error as { status?: number }).status;
      if (status === 401 || status === 403 || status === 404) return false;
      return failureCount < 2;
    },
    ...options,
  });
}

export function useApiMutation<TArgs, TResult>(
  fn: (token: string, args: TArgs) => Promise<TResult>,
  options?: {
    invalidate?: readonly (readonly unknown[])[];
    onSuccess?: (result: TResult) => void;
  },
) {
  const getToken = useToken();
  const client = useQueryClient();

  return useMutation<TResult, Error, TArgs>({
    mutationFn: async (args: TArgs) => fn(await getToken(), args),
    onSuccess: (result) => {
      for (const key of options?.invalidate ?? []) {
        void client.invalidateQueries({ queryKey: key });
      }
      options?.onSuccess?.(result);
    },
  });
}

// ══════════════════════════════════════════════════════════════════════════════
// Query keys — one place, so an invalidation cannot quietly miss a cache entry
// ══════════════════════════════════════════════════════════════════════════════
export const keys = {
  me: ["me"] as const,
  readiness: ["readiness"] as const,
  circuits: ["circuits"] as const,
  queueHealth: ["queue-health"] as const,
  batches: (params?: unknown) => ["batches", params ?? null] as const,
  batch: (id: string) => ["batch", id] as const,
  invoices: (params?: unknown) => ["invoices", params ?? null] as const,
  invoice: (id: string) => ["invoice", id] as const,
  invoiceStats: ["invoice-stats"] as const,
  review: (params?: unknown) => ["review", params ?? null] as const,
  reviewSummary: ["review-summary"] as const,
  reviewTask: (id: string) => ["review-task", id] as const,
  vendors: (params?: unknown) => ["vendors", params ?? null] as const,
  accounts: (params?: unknown) => ["accounts", params ?? null] as const,
  mastersStatus: ["masters-status"] as const,
  qboStatus: ["qbo-status"] as const,
  users: ["users"] as const,
  audit: (params?: unknown) => ["audit", params ?? null] as const,
  cost: (days: number) => ["cost", days] as const,
  queueDepth: ["queue-depth"] as const,
};

// ══════════════════════════════════════════════════════════════════════════════
// Reads
// ══════════════════════════════════════════════════════════════════════════════
/**
 * The caller's own profile.
 *
 * A 403 here is a *state* the UI renders, not an error to surface: the token
 * verified fine, but no admin has granted this account an `app_user_profile`
 * row yet. `AppShell` reads `ApiError.status` to tell that apart from a real
 * failure, and `useApiQuery` already declines to retry either.
 */
export function useMe() {
  return useApiQuery<Me>(keys.me, (t) => api.me(t));
}

export const useReadiness = () =>
  useApiQuery(keys.readiness, () => api.readiness(), { refetchInterval: 30_000 });

export const useCircuits = () =>
  useApiQuery(keys.circuits, (t) => api.circuits(t), { refetchInterval: 20_000 });

/**
 * Polled rather than streamed, and polled everywhere.
 *
 * A stalled queue is global state — it is equally true on the dashboard, the
 * batch page and the upload form — so the shell subscribes once and every other
 * caller shares the same cache entry. Ten seconds is well under the time it
 * takes someone to decide a page is broken.
 */
export const useQueueHealth = () =>
  useApiQuery(keys.queueHealth, (t) => api.queueHealth(t), { refetchInterval: 10_000 });

export const useBatches = (params: { limit?: number; status?: string } = {}) =>
  useApiQuery(keys.batches(params), (t) => api.listBatches(t, params));

export const useBatch = (id: string) => useApiQuery(keys.batch(id), (t) => api.getBatch(t, id));

export const useInvoices = (params: Parameters<typeof api.listInvoices>[1] = {}) =>
  useApiQuery(keys.invoices(params), (t) => api.listInvoices(t, params));

export const useInvoice = (id: string, options?: { enabled?: boolean }) =>
  useApiQuery(keys.invoice(id), (t) => api.getInvoice(t, id), { enabled: options?.enabled ?? true });

export const useInvoiceStats = () =>
  useApiQuery(keys.invoiceStats, (t) => api.invoiceStats(t));

export const useReviewTasks = (params: Parameters<typeof api.listReview>[1] = {}) =>
  useApiQuery(keys.review(params), (t) => api.listReview(t, params));

export const useReviewSummary = () =>
  useApiQuery(keys.reviewSummary, (t) => api.reviewSummary(t), { refetchInterval: 30_000 });

export const useReviewTask = (id: string) =>
  useApiQuery(keys.reviewTask(id), (t) => api.getReviewTask(t, id));

export const useVendors = (params: Parameters<typeof api.listVendors>[1] = {}) =>
  useApiQuery(keys.vendors(params), (t) => api.listVendors(t, params));

export const useAccounts = (params: Parameters<typeof api.listAccounts>[1] = {}) =>
  useApiQuery(keys.accounts(params), (t) => api.listAccounts(t, params));

export const useMastersStatus = () =>
  useApiQuery(keys.mastersStatus, (t) => api.mastersStatus(t));

export const useQboStatus = () => useApiQuery(keys.qboStatus, (t) => api.qboStatus(t));

export const useUsers = () => useApiQuery(keys.users, (t) => api.listUsers(t));

export const useAudit = (params: Parameters<typeof api.listAudit>[1] = {}) =>
  useApiQuery(keys.audit(params), (t) => api.listAudit(t, params));

export const useCostSummary = (days = 30) =>
  useApiQuery(keys.cost(days), (t) => api.costSummary(t, days));

export const useQueueDepth = () =>
  useApiQuery(keys.queueDepth, (t) => api.queueDepth(t), { refetchInterval: 15_000 });

// ══════════════════════════════════════════════════════════════════════════════
// Writes
//
// Each lists every cache key its side effects can touch. Approving an invoice,
// for instance, closes review tasks and moves the dashboard counters, so all
// three have to go — a stale review badge after an approval reads as a bug.
// ══════════════════════════════════════════════════════════════════════════════
export const useUpload = () =>
  useApiMutation<FormData, Awaited<ReturnType<typeof api.upload>>>(
    (t, form) => api.upload(t, form),
    { invalidate: [["batches"], keys.invoiceStats] },
  );

/**
 * Analyse an upload without committing it.
 *
 * Invalidates nothing on purpose: a preflight creates no batch, no document and
 * no job, so there is no cache anywhere that it could have made stale.
 */
export const usePreflight = () =>
  useApiMutation<FormData, Awaited<ReturnType<typeof api.preflight>>>((t, form) =>
    api.preflight(t, form),
  );

/** Commit the files a preflight staged and the reviewer kept. */
export const useUploadStaged = () =>
  useApiMutation<
    { files: { sha256: string; filename: string }[]; mode: ExtractionMode },
    Awaited<ReturnType<typeof api.uploadStaged>>
  >((t, { files, mode }) => api.uploadStaged(t, files, mode), {
    invalidate: [["batches"], keys.invoiceStats],
  });

export const usePatchInvoice = (id: string) =>
  useApiMutation<InvoicePatch, unknown>((t, patch) => api.patchInvoice(t, id, patch), {
    invalidate: [keys.invoice(id), ["invoices"], ["review"], keys.reviewSummary],
  });

// Approve, reject and retry can all resolve a review task server-side (approve
// and reject close every open task on the invoice; see `_close_open_reviews`),
// but none of them know the task's id from here — only the invoice's. `["review"]`
// invalidates the review *list*, which is a different cache entry from
// `["review-task", id]` (`keys.reviewTask`), the one `/review/[taskId]` actually
// reads. Without invalidating that prefix too, approving an invoice from its own
// review screen left that screen showing the task as still open — Resolve/Reject/
// Dismiss still rendered even though the server had already closed it.
//
// Same reasoning covers `["batch"]`/`["batches"]`: pushing (or rejecting) the
// last invoice a batch was waiting on flips that batch from
// `completed_with_errors` to `completed` server-side (`finalise_document` ->
// `_refresh_batch_status`), but none of these hooks know which batch the
// invoice's document belongs to — only its own id. `useBatchProgress` will not
// rediscover this on its own either: it only opens the SSE stream while the
// batch's *last-known* status is non-terminal, and `completed_with_errors` is
// already terminal, so a batch page opened after the fact would otherwise show
// a stale status and stale needs-review counts until a hard refresh.
export const useApproveInvoice = (id: string) =>
  useApiMutation<void, unknown>((t) => api.approveInvoice(t, id), {
    invalidate: [
      keys.invoice(id),
      ["invoices"],
      ["review"],
      ["review-task"],
      keys.reviewSummary,
      keys.invoiceStats,
      ["batch"],
      ["batches"],
    ],
  });

export const useRejectInvoice = (id: string) =>
  useApiMutation<string, unknown>((t, reason) => api.rejectInvoice(t, id, reason), {
    invalidate: [
      keys.invoice(id),
      ["invoices"],
      ["review"],
      ["review-task"],
      keys.reviewSummary,
      ["batch"],
      ["batches"],
    ],
  });

export const useRetryInvoice = (id: string) =>
  useApiMutation<void, unknown>((t) => api.retryInvoice(t, id), {
    invalidate: [keys.invoice(id), ["invoices"], ["review"], ["review-task"], keys.reviewSummary],
  });

export const useResolveReview = (taskId: string) =>
  useApiMutation<{ action: "approve" | "reject" | "dismiss"; note?: string }, unknown>(
    (t, { action, note }) => api.resolveReviewTask(t, taskId, action, note),
    {
      invalidate: [
        keys.reviewTask(taskId),
        ["review"],
        keys.reviewSummary,
        ["invoices"],
        ["invoice"],
        keys.invoiceStats,
        ["batch"],
        ["batches"],
      ],
    },
  );

export const useQboSync = () =>
  useApiMutation<boolean, unknown>((t, full) => api.qboSync(t, full), {
    invalidate: [keys.qboStatus, keys.mastersStatus, ["vendors"], ["accounts"]],
  });

export const useQboDisconnect = () =>
  useApiMutation<void, unknown>((t) => api.qboDisconnect(t), {
    invalidate: [keys.qboStatus, keys.mastersStatus],
  });

export const useCreateUser = () =>
  useApiMutation<Parameters<typeof api.createUser>[1], unknown>((t, body) => api.createUser(t, body), {
    invalidate: [keys.users],
  });

export const useUpdateUser = () =>
  useApiMutation<{ id: string; body: Parameters<typeof api.updateUser>[2] }, unknown>(
    (t, { id, body }) => api.updateUser(t, id, body),
    { invalidate: [keys.users] },
  );

export const useRevokeUser = () =>
  useApiMutation<string, unknown>((t, id) => api.revokeUser(t, id), {
    invalidate: [keys.users],
  });

// ══════════════════════════════════════════════════════════════════════════════
// Live batch progress
//
// Lives here rather than beside the batch page because two screens consume it:
// the batch detail route, and the upload dialog that stays open watching the
// batch it just created. Two copies of a stream subscription would drift, and
// the copy that drifts is always the one you are not looking at.
// ══════════════════════════════════════════════════════════════════════════════
export /**
 * Subscribe to the batch's SSE progress stream while it is still moving.
 *
 * Two things worth knowing:
 *
 *  * The stream is read through `fetch`, not `EventSource`, because it needs a
 *    Bearer header — see `lib/sse.ts`.
 *  * On `complete` we invalidate the batch and invoice caches rather than trying
 *    to reconcile the SSE payload into them by hand. The stream carries counts,
 *    not rows, so a refetch is both simpler and the only way to get the final
 *    per-document detail right.
 */
function useBatchProgress(batchId: string, status: string | undefined) {
  const getToken = useToken();
  const client = useQueryClient();
  const [progress, setProgress] = useState<BatchProgress | null>(null);
  const [streaming, setStreaming] = useState(false);
  const [timedOut, setTimedOut] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const settled = useRef(false);

  const isTerminal =
    status === "completed" || status === "completed_with_errors" || status === "failed";

  useEffect(() => {
    if (!status || isTerminal || settled.current) return;

    let stop: (() => void) | undefined;
    let cancelled = false;

    void (async () => {
      try {
        const token = await getToken();
        if (cancelled) return;
        setStreaming(true);

        stop = streamSse(`/api/batches/${batchId}/events`, token, {
          onEvent: (event, data) => {
            if (event === "progress" || event === "complete") {
              try {
                setProgress(JSON.parse(data) as BatchProgress);
              } catch {
                // A malformed frame is not worth tearing the stream down for.
              }
            }
            if (event === "complete") {
              settled.current = true;
              setStreaming(false);
              void client.invalidateQueries({ queryKey: keys.batch(batchId) });
              void client.invalidateQueries({ queryKey: ["invoices"] });
              void client.invalidateQueries({ queryKey: ["review"] });
            }
            if (event === "timeout") {
              // The server gives up after an hour so a stuck batch cannot pin a
              // connection. Ending the stream silently leaves the page looking
              // live when it is not, so say so.
              settled.current = true;
              setTimedOut(true);
              setStreaming(false);
            }
          },
          onError: (err) => {
            setError(err);
            setStreaming(false);
          },
          onClose: () => setStreaming(false),
        });
      } catch (err) {
        setError(err instanceof Error ? err : new Error(String(err)));
      }
    })();

    return () => {
      cancelled = true;
      stop?.();
      setStreaming(false);
    };
  }, [batchId, status, isTerminal, getToken, client]);

  return { progress, streaming, timedOut, error };
}
