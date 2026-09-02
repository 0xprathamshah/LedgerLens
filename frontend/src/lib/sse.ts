/**
 * Server-Sent Events over `fetch`, because the batch progress stream needs a
 * Bearer token.
 *
 * The native `EventSource` cannot set request headers — it only ever sends
 * cookies, and our session cookie belongs to the Next.js origin, not to the
 * FastAPI one. The usual workaround is to put the token in the query string,
 * which writes a credential into server logs and browser history; not worth it
 * for a progress bar. So we read the stream by hand instead: `fetch` carries the
 * Authorization header, and this parses the handful of SSE framing rules we
 * actually use (`event:`, `data:`, blank line terminates).
 *
 * What this deliberately does not reimplement: `EventSource`'s automatic
 * reconnect. The caller owns the retry policy, because a batch that has already
 * settled should stop rather than reconnect forever.
 */

import { apiUrl } from "@/lib/api";

export type SseHandlers = {
  onEvent: (event: string, data: string) => void;
  onError?: (error: Error) => void;
  onClose?: () => void;
};

export function streamSse(
  path: string,
  accessToken: string | null | undefined,
  handlers: SseHandlers,
): () => void {
  const controller = new AbortController();

  void (async () => {
    try {
      const response = await fetch(apiUrl(path), {
        headers: {
          Accept: "text/event-stream",
          ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
        },
        signal: controller.signal,
        credentials: "omit",
      });

      if (!response.ok || !response.body) {
        throw new Error(`Progress stream failed with ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });

        // Frames are separated by a blank line. Keep the trailing partial frame
        // in the buffer — a chunk boundary lands mid-frame often enough that
        // parsing greedily here would silently drop progress updates.
        let split = buffer.indexOf("\n\n");
        while (split !== -1) {
          const frame = buffer.slice(0, split);
          buffer = buffer.slice(split + 2);
          emit(frame, handlers.onEvent);
          split = buffer.indexOf("\n\n");
        }
      }
      handlers.onClose?.();
    } catch (error) {
      // An abort is this function's own teardown, not a failure to report.
      if (controller.signal.aborted) return;
      handlers.onError?.(error instanceof Error ? error : new Error(String(error)));
    }
  })();

  return () => controller.abort();
}

function emit(frame: string, onEvent: SseHandlers["onEvent"]): void {
  let event = "message";
  const data: string[] = [];

  for (const rawLine of frame.split("\n")) {
    const line = rawLine.replace(/\r$/, "");
    if (!line || line.startsWith(":")) continue; // blank or comment/keep-alive

    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    // One optional leading space after the colon is part of the framing, per spec.
    const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");

    if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }

  if (data.length > 0) onEvent(event, data.join("\n"));
}
