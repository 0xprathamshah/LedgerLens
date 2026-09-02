"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { use, useState } from "react";
import { ArrowLeft, ArrowRight, CheckCircle2, EyeOff, XCircle } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import { InvoiceWorkspace } from "@/components/invoice-workspace";
import {
  Badge,
  Button,
  ErrorState,
  Field,
  Notice,
  Spinner,
  Textarea,
} from "@/components/ui";
import { formatRelative, reviewReasonCopy } from "@/lib/format";
import { useInvoice, useMe, useResolveReview, useReviewTask, useReviewTasks } from "@/lib/hooks";

export default function ReviewTaskPage({ params }: { params: Promise<{ taskId: string }> }) {
  const { taskId } = use(params);
  const router = useRouter();

  const task = useReviewTask(taskId);
  const invoice = useInvoice(task.data?.invoice_id ?? "", { enabled: !!task.data?.invoice_id });
  const queue = useReviewTasks({ status: "open", limit: 200 });
  const { data: me } = useMe();
  const resolve = useResolveReview(taskId);

  const [note, setNote] = useState("");

  if (task.isLoading) return <Spinner />;
  if (task.error) return <ErrorState error={task.error} />;
  if (!task.data) return null;

  const copy = reviewReasonCopy(task.data.reason_code);
  const settled = task.data.status === "resolved" || task.data.status === "dismissed";
  const canAct = (me?.can_approve ?? false) && !settled;

  // "Next in queue" so a reviewer can work straight down the list without going
  // back to it between every invoice.
  const open = queue.data ?? [];
  const index = open.findIndex((t) => t.id === taskId);
  const next = index >= 0 && index + 1 < open.length ? open[index + 1] : undefined;

  function act(action: "approve" | "reject" | "dismiss") {
    resolve.mutate(
      { action, note: note.trim() || undefined },
      { onSuccess: () => router.push(next ? `/review/${next.id}` : "/review") },
    );
  }

  return (
    <>
      <div className="mb-4 flex items-center justify-between gap-4">
        <Link
          href="/review"
          className="inline-flex items-center gap-1.5 text-sm text-ink-muted hover:text-ink"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Review queue
        </Link>
        {index >= 0 && (
          <span className="text-xs text-ink-faint">
            {index + 1} of {open.length} open
            {next && (
              <Link href={`/review/${next.id}`} className="ml-3 text-accent hover:underline">
                Next <ArrowRight className="inline h-3 w-3" />
              </Link>
            )}
          </span>
        )}
      </div>

      <PageHeader
        title={task.data.invoice_number ?? "(no invoice number)"}
        description={
          <>
            {task.data.vendor_raw ?? "Unknown vendor"} · flagged {formatRelative(task.data.created_at)}
          </>
        }
        actions={<Badge tone={settled ? "ok" : "warn"}>{copy.label}</Badge>}
      />

      {invoice.isLoading ? (
        <Spinner />
      ) : invoice.error ? (
        <ErrorState error={invoice.error} />
      ) : invoice.data ? (
        <InvoiceWorkspace
          invoice={invoice.data}
          headerExtra={
            <Notice tone={settled ? "ok" : "warn"} title={copy.label}>
              {copy.blurb}
              {task.data.detail && (
                <p className="mt-2 font-medium">{task.data.detail}</p>
              )}
              {settled && (
                <p className="mt-2 text-xs opacity-80">
                  Already {task.data.status} by {task.data.resolved_by ?? "someone"}{" "}
                  {formatRelative(task.data.resolved_at)}.
                </p>
              )}
            </Notice>
          }
          footerExtra={
            canAct ? (
              <div className="space-y-3">
                <Field label="Note (recorded in the audit trail)">
                  <Textarea
                    rows={2}
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                    placeholder="What did you check, and what did you decide?"
                  />
                </Field>

                {resolve.error && <ErrorState error={resolve.error} />}

                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="primary"
                    pending={resolve.isPending}
                    onClick={() => act("approve")}
                  >
                    <CheckCircle2 className="h-4 w-4" />
                    Resolve &amp; continue
                  </Button>
                  <Button variant="danger" pending={resolve.isPending} onClick={() => act("reject")}>
                    <XCircle className="h-4 w-4" />
                    Reject invoice
                  </Button>
                  <Button variant="ghost" pending={resolve.isPending} onClick={() => act("dismiss")}>
                    <EyeOff className="h-3.5 w-3.5" />
                    Dismiss flag
                  </Button>
                </div>

                <p className="text-xs text-ink-faint">
                  <strong>Resolve</strong> sends the invoice back through the pipeline rather than
                  pushing it directly — you may have fixed the vendor but not the GL code, and the
                  pipeline is the thing that knows which stage still has work. It only moves once{" "}
                  <em>every</em> flag on this invoice is cleared. <strong>Dismiss</strong> says
                  this particular flag was noise and leaves the invoice where it is.
                </p>
              </div>
            ) : settled ? (
              <p className="text-xs text-ink-muted">
                This task is already {task.data.status}. Reopening is not possible; re-run the
                pipeline if the invoice needs another pass.
              </p>
            ) : null
          }
        />
      ) : null}
    </>
  );
}
