"use client";

/**
 * The side-by-side review surface: source PDF on the left, everything the
 * pipeline concluded on the right, editable.
 *
 * Shared by `/invoices/[id]` and `/review/[taskId]` because they are the same
 * screen with a different frame around it — the review route just adds the task's
 * reason and its resolve buttons. Duplicating it would guarantee the two drift.
 *
 * **Money edits stay strings the whole way through.** The inputs are `type=text`
 * with a numeric `inputMode`, not `type=number`: a number input hands back a
 * JavaScript float, which is precisely the representation the backend uses
 * `NUMERIC(18,4)` to avoid. The string the reviewer typed is what gets PATCHed.
 * The UI never re-derives a total from the lines either — validation rule V001
 * on the backend is the thing that decides whether they agree.
 */

import Link from "next/link";
import { useMemo, useState } from "react";
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Plus,
  RotateCw,
  Trash2,
  TriangleAlert,
  X,
} from "lucide-react";

import { PdfViewer } from "@/components/pdf-viewer";
import { AccountPicker, VendorPicker } from "@/components/pickers";
import {
  Badge,
  Button,
  Card,
  ErrorState,
  Field,
  Input,
  Notice,
  SectionTitle,
  StatusBadge,
  Table,
  Td,
  Textarea,
  Th,
  cn,
} from "@/components/ui";
import type { InvoiceDetail, InvoicePatch, LineItemPatch } from "@/lib/api";
import { formatMoney, formatPercent, reviewReasonCopy } from "@/lib/format";
import {
  useApproveInvoice,
  useMe,
  usePatchInvoice,
  useRejectInvoice,
  useRetryInvoice,
} from "@/lib/hooks";

type Draft = {
  invoice_number: string;
  invoice_date: string;
  due_date: string;
  currency: string;
  subtotal: string;
  tax: string;
  shipping: string;
  discount: string;
  total: string;
  memo: string;
  vendor_id: string | null;
  gl_account_id: string | null;
  line_items: (LineItemPatch & { _key: string })[];
};

function toDraft(invoice: InvoiceDetail): Draft {
  return {
    invoice_number: invoice.invoice_number ?? "",
    invoice_date: invoice.invoice_date ?? "",
    due_date: invoice.due_date ?? "",
    currency: invoice.currency ?? "",
    subtotal: invoice.subtotal ?? "",
    tax: invoice.tax ?? "",
    shipping: invoice.shipping ?? "",
    discount: invoice.discount ?? "",
    total: invoice.total ?? "",
    memo: invoice.memo ?? "",
    vendor_id: invoice.vendor_id,
    gl_account_id: invoice.gl_account_id,
    line_items: invoice.line_items.map((item) => ({
      _key: item.id,
      id: item.id,
      line_no: item.line_no,
      page_no: item.page_no,
      description: item.description,
      quantity: item.quantity,
      unit_price: item.unit_price,
      amount: item.amount,
      gl_account_id: item.gl_account_id,
    })),
  };
}

export function InvoiceWorkspace({
  invoice,
  headerExtra,
  footerExtra,
}: {
  invoice: InvoiceDetail;
  headerExtra?: React.ReactNode;
  footerExtra?: React.ReactNode;
}) {
  const { data: me } = useMe();
  const canEdit = me?.can_approve ?? false;

  const [draft, setDraft] = useState<Draft>(() => toDraft(invoice));
  const [seed, setSeed] = useState(invoice);
  const [learnAlias, setLearnAlias] = useState(true);
  const [rejecting, setRejecting] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [saved, setSaved] = useState(false);

  // Re-seed the draft when the server's version of this invoice changes (a save,
  // an approve, a pipeline retry, or navigating to the next task in the review
  // queue — which must never show the previous invoice's edits).
  //
  // Adjusted during render rather than in an effect: React re-runs this
  // component immediately, before committing anything to the DOM, so there is no
  // flash of stale values and no cascading render. Doing it in a `useEffect`
  // would paint the old draft first and is what the react-hooks lint rule warns
  // about.
  if (seed !== invoice) {
    setSeed(invoice);
    setDraft(toDraft(invoice));
    setSaved(false);
  }

  const patch = usePatchInvoice(invoice.id);
  const approve = useApproveInvoice(invoice.id);
  const reject = useRejectInvoice(invoice.id);
  const retry = useRetryInvoice(invoice.id);

  const dirty = useMemo(() => !sameDraft(draft, toDraft(invoice)), [draft, invoice]);

  const blocking = invoice.validation_results.filter((r) => !r.passed && r.severity === "error");
  const warnings = invoice.validation_results.filter((r) => !r.passed && r.severity === "warn");
  const busy = patch.isPending || approve.isPending || reject.isPending || retry.isPending;

  function set<K extends keyof Draft>(key: K, value: Draft[K]) {
    setSaved(false);
    setDraft((current) => ({ ...current, [key]: value }));
  }

  function setLine(index: number, changes: Partial<LineItemPatch>) {
    setSaved(false);
    setDraft((current) => ({
      ...current,
      line_items: current.line_items.map((line, i) =>
        i === index ? { ...line, ...changes } : line,
      ),
    }));
  }

  function save() {
    const body: InvoicePatch = {
      invoice_number: emptyToNull(draft.invoice_number),
      invoice_date: emptyToNull(draft.invoice_date),
      due_date: emptyToNull(draft.due_date),
      currency: emptyToNull(draft.currency),
      subtotal: emptyToNull(draft.subtotal),
      tax: emptyToNull(draft.tax),
      shipping: emptyToNull(draft.shipping),
      discount: emptyToNull(draft.discount),
      total: emptyToNull(draft.total),
      memo: emptyToNull(draft.memo),
      vendor_id: draft.vendor_id,
      gl_account_id: draft.gl_account_id,
      learn_vendor_alias: learnAlias,
      // `_key` is client-only bookkeeping and never sent. Line numbers are
      // reassigned from the on-screen order, which is the order the reviewer
      // actually approved.
      line_items: draft.line_items.map((line, index) => ({
        id: line.id,
        line_no: index + 1,
        page_no: line.page_no,
        description: line.description,
        quantity: line.quantity,
        unit_price: line.unit_price,
        amount: line.amount,
        gl_account_id: line.gl_account_id,
      })),
    };
    patch.mutate(body, { onSuccess: () => setSaved(true) });
  }

  return (
    <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.05fr)]">
      {/* ── Source document ── */}
      <div className="xl:sticky xl:top-6 xl:h-[calc(100vh-3rem)]">
        <PdfViewer
          invoiceId={invoice.id}
          filename={invoice.filename}
          pageStart={invoice.page_start}
        />
      </div>

      {/* ── What the pipeline concluded ── */}
      <div className="min-w-0 space-y-6">
        {headerExtra}

        {invoice.duplicate_of_invoice_id && (
          <Notice tone="danger" title="Already in LedgerLens">
            The same invoice number from the same vendor is already recorded.
            Approving this copy would pay the vendor twice.{" "}
            <Link
              href={`/invoices/${invoice.duplicate_of_invoice_id}`}
              className="font-medium underline underline-offset-2"
            >
              Open the original
            </Link>{" "}
            to compare, then reject whichever copy is the duplicate.
          </Notice>
        )}

        {invoice.open_review_reasons.length > 0 && (
          <div className="space-y-2">
            {invoice.open_review_reasons.map((reason) => {
              const copy = reviewReasonCopy(reason);
              return (
                <Notice key={reason} tone="warn" title={copy.label}>
                  {copy.blurb}
                </Notice>
              );
            })}
          </div>
        )}

        {(blocking.length > 0 || warnings.length > 0) && (
          <section>
            <SectionTitle>Validation</SectionTitle>
            <div className="space-y-2">
              {blocking.map((result) => (
                <RuleRow key={result.rule_code} result={result} tone="danger" />
              ))}
              {warnings.map((result) => (
                <RuleRow key={result.rule_code} result={result} tone="warn" />
              ))}
            </div>
            {blocking.length > 0 && (
              <p className="mt-2 text-xs text-ink-muted">
                Approval is blocked while an ERROR rule fails. Fix the data — approving around a
                failed arithmetic check is the hole this system exists to close.
              </p>
            )}
          </section>
        )}

        {/* ── Vendor ── */}
        <section>
          <SectionTitle
            action={
              invoice.vendor_match_score != null && (
                <Badge tone={invoice.vendor_match_score >= 0.92 ? "ok" : "warn"}>
                  match {formatPercent(invoice.vendor_match_score, 1)}
                </Badge>
              )
            }
          >
            Vendor
          </SectionTitle>
          <Card>
            <div className="mb-3 text-sm">
              <span className="text-ink-faint">Extracted as</span>{" "}
              <span className="font-medium">{invoice.vendor_raw ?? "—"}</span>
            </div>

            <Field label="QuickBooks vendor">
              <VendorPicker
                value={draft.vendor_id}
                onChange={(id) => canEdit && set("vendor_id", id)}
              />
            </Field>

            {invoice.vendor_candidates.length > 0 && (
              <div className="mt-3">
                <div className="mb-1.5 text-xs font-medium text-ink-muted">
                  Ranked candidates
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {invoice.vendor_candidates.slice(0, 5).map((candidate, index) => (
                    <button
                      key={`${candidate.vendor_id ?? index}`}
                      type="button"
                      disabled={!canEdit || !candidate.vendor_id}
                      onClick={() => set("vendor_id", String(candidate.vendor_id))}
                      className={cn(
                        "rounded-lg border px-2.5 py-1.5 text-left text-xs transition",
                        draft.vendor_id === candidate.vendor_id
                          ? "border-accent bg-accent-soft text-accent"
                          : "border-line bg-surface hover:border-line-strong",
                        !canEdit && "cursor-not-allowed opacity-60",
                      )}
                    >
                      <span className="block font-medium">
                        {String(candidate.display_name ?? "unknown")}
                      </span>
                      {typeof candidate.score === "number" && (
                        <span className="tnum block text-ink-faint">
                          {formatPercent(candidate.score, 1)}
                        </span>
                      )}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {canEdit && (
              <label className="mt-3 flex items-start gap-2 text-xs text-ink-muted">
                <input
                  type="checkbox"
                  checked={learnAlias}
                  onChange={(e) => setLearnAlias(e.target.checked)}
                  className="mt-0.5 accent-accent"
                />
                <span>
                  Remember this. Writes a vendor alias so{" "}
                  <span className="font-mono">{invoice.vendor_raw ?? "this descriptor"}</span> is
                  an exact hit next time and never gets fuzzy-matched again.
                </span>
              </label>
            )}
          </Card>
        </section>

        {/* ── Header fields ── */}
        <section>
          <SectionTitle>Invoice</SectionTitle>
          <Card>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Invoice number">
                <Input
                  value={draft.invoice_number}
                  disabled={!canEdit}
                  onChange={(e) => set("invoice_number", e.target.value)}
                />
              </Field>
              <Field label="Currency">
                <Input
                  value={draft.currency}
                  disabled={!canEdit}
                  maxLength={3}
                  onChange={(e) => set("currency", e.target.value.toUpperCase())}
                />
              </Field>
              <Field label="Invoice date">
                <Input
                  type="date"
                  value={draft.invoice_date}
                  disabled={!canEdit}
                  onChange={(e) => set("invoice_date", e.target.value)}
                />
              </Field>
              <Field label="Due date">
                <Input
                  type="date"
                  value={draft.due_date}
                  disabled={!canEdit}
                  onChange={(e) => set("due_date", e.target.value)}
                />
              </Field>
            </div>

            <div className="mt-3 grid gap-3 sm:grid-cols-5">
              <MoneyField label="Subtotal" value={draft.subtotal} disabled={!canEdit} onChange={(v) => set("subtotal", v)} />
              <MoneyField label="Tax" value={draft.tax} disabled={!canEdit} onChange={(v) => set("tax", v)} />
              <MoneyField label="Shipping" value={draft.shipping} disabled={!canEdit} onChange={(v) => set("shipping", v)} />
              <MoneyField label="Discount" value={draft.discount} disabled={!canEdit} onChange={(v) => set("discount", v)} />
              <MoneyField label="Total" value={draft.total} disabled={!canEdit} onChange={(v) => set("total", v)} strong />
            </div>

            <Field label="Memo" className="mt-3">
              <Textarea
                rows={2}
                value={draft.memo}
                disabled={!canEdit}
                onChange={(e) => set("memo", e.target.value)}
              />
            </Field>
          </Card>
        </section>

        {/* ── GL coding ── */}
        <section>
          <SectionTitle
            action={
              invoice.gl_confidence != null && (
                <Badge tone={invoice.gl_confidence >= 0.85 ? "ok" : "warn"}>
                  confidence {formatPercent(invoice.gl_confidence, 0)}
                </Badge>
              )
            }
          >
            GL account
          </SectionTitle>
          <Card>
            <Field label="Account for this invoice">
              <AccountPicker
                value={draft.gl_account_id}
                onChange={(id) => canEdit && set("gl_account_id", id)}
              />
            </Field>
            {invoice.gl_reason && (
              <p className="mt-2 text-xs text-ink-muted">
                <span className="text-ink-faint">Model&rsquo;s reason:</span> {invoice.gl_reason}
              </p>
            )}
          </Card>
        </section>

        {/* ── Line items ── */}
        <section>
          <SectionTitle
            action={
              canEdit && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    setDraft((current) => ({
                      ...current,
                      line_items: [
                        ...current.line_items,
                        {
                          _key: `new-${Date.now()}`,
                          line_no: current.line_items.length + 1,
                          page_no: invoice.page_start,
                          description: "",
                          quantity: null,
                          unit_price: null,
                          amount: null,
                          gl_account_id: null,
                        },
                      ],
                    }))
                  }
                >
                  <Plus className="h-3.5 w-3.5" />
                  Add line
                </Button>
              )
            }
          >
            Line items · {draft.line_items.length}
          </SectionTitle>

          <Table>
            <thead>
              <tr>
                <Th className="w-10">#</Th>
                <Th>Description</Th>
                <Th align="right" className="w-20">Qty</Th>
                <Th align="right" className="w-24">Unit</Th>
                <Th align="right" className="w-28">Amount</Th>
                {canEdit && <Th className="w-10" />}
              </tr>
            </thead>
            <tbody>
              {draft.line_items.length === 0 && (
                <tr>
                  <Td className="text-ink-muted" align="center">
                    No line items were extracted.
                  </Td>
                  <Td />
                  <Td />
                  <Td />
                  <Td />
                  {canEdit && <Td />}
                </tr>
              )}
              {draft.line_items.map((line, index) => (
                <tr key={line._key} className="align-top">
                  <Td className="tnum text-xs text-ink-faint">{index + 1}</Td>
                  <Td>
                    <Input
                      value={line.description ?? ""}
                      disabled={!canEdit}
                      onChange={(e) => setLine(index, { description: e.target.value })}
                      className="border-transparent bg-transparent px-1.5 py-1"
                    />
                    {line.page_no != null && (
                      <span className="mt-0.5 block pl-1.5 text-[11px] text-ink-faint">
                        page {line.page_no}
                      </span>
                    )}
                  </Td>
                  <Td align="right">
                    <CellInput
                      value={line.quantity ?? ""}
                      disabled={!canEdit}
                      onChange={(v) => setLine(index, { quantity: v || null })}
                    />
                  </Td>
                  <Td align="right">
                    <CellInput
                      value={line.unit_price ?? ""}
                      disabled={!canEdit}
                      onChange={(v) => setLine(index, { unit_price: v || null })}
                    />
                  </Td>
                  <Td align="right">
                    <CellInput
                      value={line.amount ?? ""}
                      disabled={!canEdit}
                      onChange={(v) => setLine(index, { amount: v || null })}
                      strong
                    />
                  </Td>
                  {canEdit && (
                    <Td>
                      <button
                        type="button"
                        aria-label={`Remove line ${index + 1}`}
                        onClick={() =>
                          setDraft((current) => ({
                            ...current,
                            line_items: current.line_items.filter((_, i) => i !== index),
                          }))
                        }
                        className="rounded p-1 text-ink-faint transition hover:bg-danger-soft hover:text-danger"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </Td>
                  )}
                </tr>
              ))}
            </tbody>
          </Table>
          <p className="mt-2 text-xs text-ink-faint">
            Totals are not recomputed here. Whether the lines sum to the subtotal is decided by
            validation rule V001 on the backend, in Decimal arithmetic.
          </p>
        </section>

        {/* ── Actions ── */}
        {(patch.error || approve.error || reject.error || retry.error) && (
          <ErrorState error={patch.error ?? approve.error ?? reject.error ?? retry.error} />
        )}

        <Card className="sticky bottom-4 z-10 shadow-lg">
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge status={invoice.status} />
            {invoice.qbo_bill_id && (
              <Badge tone="ok">QBO Bill {invoice.qbo_bill_id}</Badge>
            )}
            <span className="tnum ml-auto text-sm font-semibold">
              {formatMoney(draft.total || invoice.total, draft.currency || invoice.currency)}
            </span>
          </div>

          {canEdit ? (
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <Button variant="secondary" onClick={save} pending={patch.isPending} disabled={!dirty}>
                {saved && !dirty ? (
                  <>
                    <Check className="h-3.5 w-3.5" /> Saved
                  </>
                ) : (
                  "Save changes"
                )}
              </Button>
              <Button
                variant="primary"
                onClick={() => approve.mutate()}
                pending={approve.isPending}
                disabled={busy || blocking.length > 0 || dirty}
                title={
                  blocking.length > 0
                    ? "A blocking validation rule is still failing"
                    : dirty
                      ? "Save your changes first"
                      : undefined
                }
              >
                <CheckCircle2 className="h-4 w-4" />
                Approve &amp; push
              </Button>
              <Button variant="danger" onClick={() => setRejecting((v) => !v)} disabled={busy}>
                <X className="h-4 w-4" />
                Reject
              </Button>
              <Button variant="ghost" onClick={() => retry.mutate()} pending={retry.isPending}>
                <RotateCw className="h-3.5 w-3.5" />
                Re-run pipeline
              </Button>
            </div>
          ) : (
            <p className="mt-3 text-xs text-ink-muted">
              Read-only. Editing and approving require the <strong>approver</strong> role.
            </p>
          )}

          {rejecting && canEdit && (
            <div className="mt-3 border-t border-line pt-3">
              <Field label="Why is this invoice being rejected?">
                <Textarea
                  rows={2}
                  autoFocus
                  value={rejectReason}
                  onChange={(e) => setRejectReason(e.target.value)}
                  placeholder="Recorded in the audit trail."
                />
              </Field>
              <div className="mt-2 flex gap-2">
                <Button
                  variant="danger"
                  size="sm"
                  disabled={!rejectReason.trim()}
                  pending={reject.isPending}
                  onClick={() =>
                    reject.mutate(rejectReason.trim(), {
                      onSuccess: () => {
                        setRejecting(false);
                        setRejectReason("");
                      },
                    })
                  }
                >
                  Confirm rejection
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setRejecting(false)}>
                  Cancel
                </Button>
              </div>
            </div>
          )}

          {footerExtra && <div className="mt-3 border-t border-line pt-3">{footerExtra}</div>}
        </Card>
      </div>
    </div>
  );
}

function RuleRow({
  result,
  tone,
}: {
  result: InvoiceDetail["validation_results"][number];
  tone: "danger" | "warn";
}) {
  const Icon = tone === "danger" ? AlertCircle : TriangleAlert;
  return (
    <div
      className={cn(
        "flex items-start gap-2.5 rounded-lg border p-3 text-sm",
        tone === "danger"
          ? "border-danger-line bg-danger-soft text-danger"
          : "border-warn-line bg-warn-soft text-warn",
      )}
    >
      <Icon className="mt-0.5 h-4 w-4 shrink-0" />
      <div className="min-w-0">
        <span className="font-mono text-xs font-semibold">{result.rule_code}</span>
        <p className="mt-0.5 opacity-95">{result.message}</p>
      </div>
    </div>
  );
}

function MoneyField({
  label,
  value,
  onChange,
  disabled,
  strong,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  strong?: boolean;
}) {
  return (
    <Field label={label}>
      <Input
        // Not type="number": that hands back a float and loses the exact decimal
        // string the backend stores.
        type="text"
        inputMode="decimal"
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        className={cn("tnum text-right", strong && "font-semibold")}
      />
    </Field>
  );
}

function CellInput({
  value,
  onChange,
  disabled,
  strong,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  strong?: boolean;
}) {
  return (
    <Input
      type="text"
      inputMode="decimal"
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      className={cn(
        "tnum border-transparent bg-transparent px-1.5 py-1 text-right",
        strong && "font-medium",
      )}
    />
  );
}

function emptyToNull(value: string): string | null {
  const trimmed = value.trim();
  return trimmed === "" ? null : trimmed;
}

function sameDraft(a: Draft, b: Draft): boolean {
  // Cheap structural compare. `_key` is client-only bookkeeping and is excluded
  // deliberately — a re-seeded draft assigns fresh keys to added lines, so
  // including it would make every draft look permanently dirty.
  const strip = (draft: Draft) =>
    JSON.stringify({
      ...draft,
      line_items: draft.line_items.map((line) => [
        line.id,
        line.line_no,
        line.page_no,
        line.description,
        line.quantity,
        line.unit_price,
        line.amount,
        line.gl_account_id,
      ]),
    });
  return strip(a) === strip(b);
}
