"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { AlertTriangle, ExternalLink, Link2, RefreshCw, Unlink } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import {
  Badge,
  Button,
  Card,
  ErrorState,
  Notice,
  SectionTitle,
  Spinner,
  Stat,
  StatusBadge,
} from "@/components/ui";
import { api } from "@/lib/api";
import { formatDateTime, formatRelative } from "@/lib/format";
import {
  useCircuits,
  useMastersStatus,
  useMe,
  useQboDisconnect,
  useQboStatus,
  useQboSync,
  useToken,
} from "@/lib/hooks";

export default function SettingsPage() {
  return (
    <Suspense fallback={<Spinner />}>
      <Settings />
    </Suspense>
  );
}

function Settings() {
  const searchParams = useSearchParams();
  const justConnected = searchParams.get("qbo_connected") === "1";
  const connectError = searchParams.get("error");

  const { data: me } = useMe();
  const qbo = useQboStatus();
  const masters = useMastersStatus();
  const circuits = useCircuits();
  const sync = useQboSync();
  const disconnect = useQboDisconnect();
  const getToken = useToken();

  const [connecting, setConnecting] = useState(false);
  const [connectFailure, setConnectFailure] = useState<Error | null>(null);
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);

  /**
   * Start the Intuit consent flow.
   *
   * The authorize URL has to be fetched with the access token (only an admin may
   * ask for one), then the browser is sent to Intuit. Intuit redirects back to
   * the *backend's* callback, which exchanges the code and bounces here with
   * `?qbo_connected=1` — so this function deliberately does not try to handle a
   * return value.
   */
  async function startConnect(reconnect = false) {
    setConnecting(true);
    setConnectFailure(null);
    try {
      const token = await getToken();
      const { authorize_url } = reconnect
        ? await api.qboReconnect(token)
        : await api.qboConnect(token);
      window.location.href = authorize_url;
    } catch (error) {
      setConnectFailure(error instanceof Error ? error : new Error(String(error)));
      setConnecting(false);
    }
  }

  const status = qbo.data;
  const isProduction = status?.environment === "production";

  return (
    <>
      <PageHeader
        title="Settings"
        description="The QuickBooks connection, master data, and LLM provider health."
      />

      {justConnected && (
        <div className="mb-6">
          <Notice tone="ok" title="QuickBooks connected">
            Run a full sync below to pull in vendors and the chart of accounts. Vendor matching
            and GL coding cannot run until those exist.
          </Notice>
        </div>
      )}

      {connectError && (
        <div className="mb-6">
          <Notice tone="danger" title="QuickBooks connection failed">
            {connectError}
          </Notice>
        </div>
      )}

      <section className="mb-8">
        <SectionTitle>QuickBooks</SectionTitle>

        {qbo.isLoading ? (
          <Spinner />
        ) : qbo.error ? (
          <ErrorState error={qbo.error} />
        ) : !status?.connected ? (
          <Card>
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div>
                <p className="font-medium">No company connected</p>
                <p className="mt-1 text-sm text-ink-muted">
                  Nothing downstream of extraction can run without one: vendors are matched
                  against the synced list and never auto-created.
                </p>
              </div>
              <Button
                variant="primary"
                pending={connecting}
                disabled={!me?.is_admin}
                onClick={() => startConnect(false)}
                title={me?.is_admin ? undefined : "Connecting requires the admin role"}
              >
                <Link2 className="h-4 w-4" />
                Connect QuickBooks
              </Button>
            </div>
            {!me?.is_admin && (
              <p className="mt-3 text-xs text-ink-faint">
                Connecting requires the <strong>admin</strong> role; yours is{" "}
                <strong>{me?.role}</strong>.
              </p>
            )}
            {connectFailure && (
              <div className="mt-4">
                <ErrorState
                  error={connectFailure}
                  hint="Check that QBO_CLIENT_ID, QBO_CLIENT_SECRET and QBO_REDIRECT_URI are set in .env."
                />
              </div>
            )}
          </Card>
        ) : (
          <div className="space-y-4">
            {isProduction && (
              <Notice tone="danger" title="Production company">
                Bills pushed from here land in a real QuickBooks company.
              </Notice>
            )}

            <Card>
              <div className="flex flex-wrap items-start justify-between gap-4">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">
                      {status.company_name ?? `Realm ${status.realm_id}`}
                    </span>
                    <Badge tone={isProduction ? "danger" : "neutral"}>{status.environment}</Badge>
                    {status.multicurrency_enabled && <Badge tone="info">multi-currency</Badge>}
                  </div>
                  <dl className="mt-3 grid gap-x-6 gap-y-1.5 text-sm sm:grid-cols-2">
                    <Row label="Realm ID" value={status.realm_id} mono />
                    <Row label="Home currency" value={status.home_currency ?? "—"} />
                    <Row
                      label="Last master sync"
                      value={
                        status.last_masters_sync_at
                          ? formatRelative(status.last_masters_sync_at)
                          : "never"
                      }
                    />
                    <Row
                      label="Token expires"
                      value={
                        status.access_expires_at
                          ? formatDateTime(status.access_expires_at)
                          : "—"
                      }
                    />
                  </dl>
                </div>

                {me?.is_admin && (
                  <div className="flex shrink-0 flex-wrap gap-2">
                    <Button
                      pending={sync.isPending}
                      onClick={() => sync.mutate(false)}
                      title="Pull only what changed since the last sync"
                    >
                      <RefreshCw className="h-3.5 w-3.5" />
                      Sync
                    </Button>
                    <Button
                      variant="secondary"
                      pending={sync.isPending}
                      onClick={() => sync.mutate(true)}
                      title="Full reconcile — catches drift the incremental feed missed"
                    >
                      Full sync
                    </Button>
                    <Button variant="ghost" onClick={() => startConnect(true)}>
                      <ExternalLink className="h-3.5 w-3.5" />
                      Re-authorise
                    </Button>
                    <Button variant="danger" onClick={() => setConfirmDisconnect(true)}>
                      <Unlink className="h-3.5 w-3.5" />
                      Disconnect
                    </Button>
                  </div>
                )}
              </div>

              {sync.isSuccess && (
                <p className="mt-3 text-xs text-ok">Sync queued. Master data updates shortly.</p>
              )}
              {sync.error && (
                <div className="mt-3">
                  <ErrorState error={sync.error} />
                </div>
              )}

              {confirmDisconnect && (
                <div className="mt-4 rounded-lg border border-danger-line bg-danger-soft p-3">
                  <div className="flex items-center gap-2 text-sm font-medium text-danger">
                    <AlertTriangle className="h-4 w-4" />
                    Revoke the tokens at Intuit?
                  </div>
                  <p className="mt-1 text-xs text-danger/85">
                    Synced vendors and accounts stay, but nothing can be pushed until a company is
                    reconnected.
                  </p>
                  <div className="mt-3 flex gap-2">
                    <Button
                      variant="danger"
                      size="sm"
                      pending={disconnect.isPending}
                      onClick={() =>
                        disconnect.mutate(undefined, {
                          onSuccess: () => setConfirmDisconnect(false),
                        })
                      }
                    >
                      Disconnect
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => setConfirmDisconnect(false)}>
                      Cancel
                    </Button>
                  </div>
                </div>
              )}
            </Card>

            <div className="grid gap-4 sm:grid-cols-3">
              <Stat label="Vendors synced" value={status.vendor_count} />
              <Stat label="Postable accounts" value={status.account_count} />
              <Stat
                label="Matching ready"
                value={masters.data?.ready ? "Yes" : "No"}
                tone={masters.data?.ready ? "ok" : "warn"}
                hint={masters.data?.message}
              />
            </div>
          </div>
        )}
      </section>

      <section>
        <SectionTitle>LLM provider health</SectionTitle>
        {circuits.isLoading ? (
          <Spinner />
        ) : circuits.error ? (
          <ErrorState error={circuits.error} />
        ) : (
          <Card>
            <p className="mb-3 text-sm text-ink-muted">
              Circuit state is stored in Postgres and shared across every worker, so it survives a
              restart. When both models are open, jobs are re-queued with backoff rather than
              failed — a provider outage must not dead-letter a batch of invoices.
            </p>
            <div className="space-y-2.5">
              {circuits.data?.models.map((model) => (
                <div
                  key={model.model}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line px-3 py-2.5"
                >
                  <div className="min-w-0">
                    <span className="font-mono text-xs">{model.model}</span>
                    {model.model === circuits.data?.primary && (
                      <Badge tone="neutral" className="ml-2">
                        primary
                      </Badge>
                    )}
                    {model.last_error && (
                      <p className="mt-0.5 truncate text-xs text-ink-faint" title={model.last_error}>
                        {model.last_error}
                      </p>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {model.consecutive_failures > 0 && (
                      <span className="tnum text-xs text-ink-muted">
                        {model.consecutive_failures} consecutive failures
                      </span>
                    )}
                    <StatusBadge status={model.state} />
                  </div>
                </div>
              ))}
            </div>
          </Card>
        )}
      </section>
    </>
  );
}

function Row({ label, value, mono }: { label: string; value: React.ReactNode; mono?: boolean }) {
  return (
    <div className="flex justify-between gap-3 sm:block">
      <dt className="text-xs text-ink-faint">{label}</dt>
      <dd className={mono ? "font-mono text-xs" : "text-sm"}>{value}</dd>
    </div>
  );
}
