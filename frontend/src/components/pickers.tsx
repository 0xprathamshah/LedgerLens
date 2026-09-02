"use client";

import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Search, X } from "lucide-react";

import { Badge, Input, Spinner, cn } from "@/components/ui";
import { useAccounts, useVendors } from "@/lib/hooks";
import { useDebounced } from "@/lib/use-debounced";

/**
 * Searchable single-select over the synced QuickBooks masters.
 *
 * Both lists are server-side searched rather than fetched whole and filtered in
 * the browser: a real chart of accounts runs to hundreds of rows and a vendor
 * list to thousands. The vendor search deliberately hits the backend's
 * normalised-name column too, so typing "aws" finds "Amazon Web Services" the
 * same way the matcher does.
 */
function Combobox<T extends { id: string }>({
  value,
  onChange,
  items,
  loading,
  renderItem,
  renderValue,
  placeholder,
  search,
  onSearch,
  emptyLabel,
  allowClear = true,
}: {
  value: string | null;
  onChange: (id: string | null) => void;
  items: T[];
  loading: boolean;
  renderItem: (item: T) => React.ReactNode;
  renderValue: (item: T | undefined) => React.ReactNode;
  placeholder: string;
  search: string;
  onSearch: (value: string) => void;
  emptyLabel: string;
  allowClear?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(event: MouseEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") setOpen(false);
    }
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const selected = items.find((item) => item.id === value);

  return (
    <div ref={root} className="relative">
      <div className="flex items-center gap-1">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          className={cn(
            "flex w-full items-center justify-between gap-2 rounded-lg border border-line bg-surface px-3 py-2 text-left text-sm",
            "transition hover:border-line-strong focus-visible:outline-2 focus-visible:outline-accent",
          )}
        >
          <span className={cn("min-w-0 truncate", !value && "text-ink-faint")}>
            {value ? renderValue(selected) : placeholder}
          </span>
          <ChevronDown className="h-4 w-4 shrink-0 text-ink-faint" />
        </button>
        {allowClear && value && (
          <button
            type="button"
            aria-label="Clear selection"
            onClick={() => onChange(null)}
            className="rounded p-1.5 text-ink-faint transition hover:bg-raised hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>

      {open && (
        <div className="absolute z-20 mt-1 w-full overflow-hidden rounded-lg border border-line bg-surface shadow-lg">
          <div className="relative border-b border-line">
            <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-ink-faint" />
            <Input
              autoFocus
              value={search}
              onChange={(e) => onSearch(e.target.value)}
              placeholder="Search…"
              className="rounded-none border-0 pl-9 focus:outline-none"
            />
          </div>

          <div className="max-h-64 overflow-y-auto">
            {loading ? (
              <div className="px-3">
                <Spinner />
              </div>
            ) : items.length === 0 ? (
              <p className="px-3 py-6 text-center text-sm text-ink-muted">{emptyLabel}</p>
            ) : (
              items.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => {
                    onChange(item.id);
                    setOpen(false);
                  }}
                  className={cn(
                    "flex w-full items-center gap-2 px-3 py-2 text-left text-sm transition hover:bg-raised",
                    item.id === value && "bg-accent-soft",
                  )}
                >
                  <Check
                    className={cn(
                      "h-3.5 w-3.5 shrink-0",
                      item.id === value ? "text-accent" : "invisible",
                    )}
                  />
                  <span className="min-w-0 flex-1">{renderItem(item)}</span>
                </button>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export function VendorPicker({
  value,
  onChange,
}: {
  value: string | null;
  onChange: (id: string | null) => void;
}) {
  const [search, setSearch] = useState("");
  const debounced = useDebounced(search, 250);
  const { data, isLoading } = useVendors({ search: debounced || undefined, limit: 50 });

  // The selected vendor may not be in the current search results — keep it in
  // the list so the control can still render its own value.
  const { data: selectedList } = useVendors({ limit: 200 });
  const items = mergeSelected(data ?? [], selectedList ?? [], value);

  return (
    <Combobox
      value={value}
      onChange={onChange}
      items={items}
      loading={isLoading}
      search={search}
      onSearch={setSearch}
      placeholder="No vendor selected"
      emptyLabel="No vendors match. Vendors are never auto-created — sync QuickBooks first."
      renderValue={(vendor) => vendor?.display_name ?? "Unknown vendor"}
      renderItem={(vendor) => (
        <>
          <span className="block truncate">{vendor.display_name}</span>
          <span className="block truncate text-xs text-ink-faint">
            {vendor.currency ?? ""} · QBO {vendor.qbo_vendor_id}
            {vendor.alias_count > 0 && ` · ${vendor.alias_count} alias`}
          </span>
        </>
      )}
    />
  );
}

export function AccountPicker({
  value,
  onChange,
  compact = false,
}: {
  value: string | null;
  onChange: (id: string | null) => void;
  compact?: boolean;
}) {
  const [search, setSearch] = useState("");
  const debounced = useDebounced(search, 250);
  const { data, isLoading } = useAccounts({ search: debounced || undefined, limit: 100 });
  const { data: full } = useAccounts({ limit: 500 });
  const items = mergeSelected(data ?? [], full ?? [], value);

  return (
    <Combobox
      value={value}
      onChange={onChange}
      items={items}
      loading={isLoading}
      search={search}
      onSearch={setSearch}
      placeholder={compact ? "Unassigned" : "No account selected"}
      emptyLabel="No postable accounts match."
      renderValue={(account) =>
        account ? (
          <>
            {account.acct_num && (
              <span className="tnum mr-1.5 text-ink-faint">{account.acct_num}</span>
            )}
            {account.name}
          </>
        ) : (
          "Unknown account"
        )
      }
      renderItem={(account) => (
        <>
          <span className="block truncate">
            {account.acct_num && (
              <span className="tnum mr-1.5 text-ink-faint">{account.acct_num}</span>
            )}
            {account.name}
          </span>
          {account.account_type && (
            <Badge tone="neutral" className="mt-0.5">
              {account.account_type}
            </Badge>
          )}
        </>
      )}
    />
  );
}

function mergeSelected<T extends { id: string }>(
  primary: T[],
  fallback: T[],
  selectedId: string | null,
): T[] {
  if (!selectedId || primary.some((item) => item.id === selectedId)) return primary;
  const found = fallback.find((item) => item.id === selectedId);
  return found ? [found, ...primary] : primary;
}
