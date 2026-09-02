"use client";

/**
 * Tells the user when the pipeline has stopped moving, and why.
 *
 * The failure this exists for: upload succeeds, jobs are enqueued, and nothing
 * ever runs them because no worker process is up. Every screen reports this
 * honestly and unhelpfully — the batch says `processing`, the progress stream
 * reports no change, the document sits at `uploaded`. Nothing is broken, so
 * nothing raises an error, and the only signal the user gets is a page that
 * never changes. Ten minutes of that is indistinguishable from a hung app.
 *
 * So the queue gets to speak for itself. `stalled` means work is waiting and
 * nothing has claimed it, which is the one condition a progress bar cannot
 * express.
 */

import { AlertTriangle, Loader2, Terminal } from "lucide-react";

import { cn } from "@/components/ui";
import { useQueueHealth } from "@/lib/hooks";

function plural(n: number, one: string, many = `${one}s`) {
  return `${n} ${n === 1 ? one : many}`;
}

/** "4 minutes" / "40 seconds" — coarse on purpose; this is a duration, not a clock. */
function approxDuration(seconds: number): string {
  if (seconds < 90) return plural(Math.round(seconds), "second");
  const minutes = Math.round(seconds / 60);
  if (minutes < 90) return plural(minutes, "minute");
  return plural(Math.round(minutes / 60), "hour");
}

/**
 * App-wide banner. Rendered once by the shell, so a stalled queue is visible
 * from whichever page the user happens to be on — including the dashboard,
 * where they are most likely to be waiting.
 */
export function QueueStalledBanner() {
  const { data } = useQueueHealth();

  if (!data?.stalled) return null;

  const waited = data.oldest_wait_seconds;

  return (
    <div
      role="status"
      className="animate-fade-rise mb-6 rounded-xl border border-warn-line bg-warn-soft p-4"
    >
      <div className="flex items-start gap-2.5">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warn" />
        <div className="min-w-0 text-sm">
          <div className="font-medium text-warn">Nothing is processing the queue</div>
          <p className="mt-1 text-ink-muted">
            {plural(data.waiting, "job")} waiting
            {waited != null && <> — the oldest for {approxDuration(waited)}</>}, and no worker
            has claimed any of it. Uploads will sit at <em>processing</em> until a worker is
            running.
          </p>
          <div className="mt-2.5 flex items-center gap-2 text-xs text-ink-muted">
            <Terminal className="h-3.5 w-3.5 shrink-0" />
            <code className="rounded bg-surface px-1.5 py-0.5 font-mono text-ink">
              {data.hint ?? "python tools/run_worker.py"}
            </code>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * Inline counterpart for a page that is watching one specific batch.
 *
 * Shows the healthy case too — "2 running, 3 waiting" is the answer to "is this
 * moving?", and a user who can see the queue draining does not need to guess.
 */
export function QueueActivity({ className }: { className?: string }) {
  const { data } = useQueueHealth();

  if (!data) return null;
  if (data.running === 0 && data.waiting === 0 && data.scheduled === 0) return null;

  const parts: string[] = [];
  if (data.running > 0) parts.push(`${plural(data.running, "job")} running`);
  if (data.waiting > 0) parts.push(`${data.waiting} waiting`);
  if (data.scheduled > 0) parts.push(`${data.scheduled} retrying later`);

  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 text-xs whitespace-nowrap text-ink-muted",
        className,
      )}
    >
      {data.running > 0 && <Loader2 className="h-3 w-3 animate-spin text-info" />}
      {parts.join(" · ")}
    </span>
  );
}
