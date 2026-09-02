"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import {
  ClipboardCheck,
  FileText,
  LayoutDashboard,
  Layers,
  PanelLeft,
  Settings,
  ShieldAlert,
  Upload,
  Users,
  X,
} from "lucide-react";
import type { ReactNode } from "react";

import { QueueStalledBanner } from "@/components/queue-status";
import { SignOutButton } from "@/components/sign-out-button";
import { Badge, cn } from "@/components/ui";
import type { Me, QBOStatus, ReviewSummary } from "@/lib/api";
import { useMe, useQboStatus, useReviewSummary } from "@/lib/hooks";

const NAV = [
  { href: "/", label: "Dashboard", icon: LayoutDashboard, exact: true },
  { href: "/upload", label: "Upload", icon: Upload },
  { href: "/batches", label: "Batches", icon: Layers },
  { href: "/invoices", label: "Invoices", icon: FileText },
  { href: "/review", label: "Review", icon: ClipboardCheck, badge: "review" as const },
  { href: "/settings", label: "Settings", icon: Settings },
  { href: "/admin", label: "Admin", icon: Users, adminOnly: true },
];

export function AppShell({
  children,
  userLabel,
}: {
  children: ReactNode;
  userLabel?: string | null;
}) {
  const pathname = usePathname();
  const { data: me, error: meError } = useMe();
  const { data: review } = useReviewSummary();
  const { data: qbo } = useQboStatus();

  const [navOpen, setNavOpen] = useState(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  /*
   * Close the drawer when the route changes, derived during render rather than
   * in an effect — the same pattern `invoice-workspace.tsx` uses to re-seed its
   * draft. An effect here would be a `setState` in an effect, which this repo's
   * lint config rejects, and it would render the new page once with the drawer
   * still sitting over it.
   */
  const [seenPath, setSeenPath] = useState(pathname);
  if (seenPath !== pathname) {
    setSeenPath(pathname);
    if (navOpen) setNavOpen(false);
  }

  useEffect(() => {
    if (!navOpen) return;

    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") setNavOpen(false);
    }

    // A drawer that lets the page scroll behind it feels broken on a phone,
    // where the scrim covers the viewport and there is nothing else to touch.
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    document.addEventListener("keydown", onKeyDown);
    closeRef.current?.focus();

    // Captured now rather than read in the cleanup: the toggle is rendered
    // unconditionally (hidden on desktop by CSS, not unmounted), so this is the
    // same node either way — and reading a ref during cleanup is the pattern
    // that bites when the node *has* been swapped.
    const toggle = toggleRef.current;

    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener("keydown", onKeyDown);
      // Send focus back where it came from, so keyboard and screen-reader users
      // are not dropped at the top of the document after closing.
      toggle?.focus();
    };
  }, [navOpen]);

  const openReviews = review?.open_total ?? 0;

  // A verified token is not access. The account also needs an `app_user_profile`
  // row, which only an admin can create — so a signed-in user with no profile is
  // a normal state to render, not an error to bury in a toast.
  const status = (meError as (Error & { status?: number }) | null)?.status;
  if (meError && (status === 403 || status === 401)) {
    return <NotProvisioned message={meError.message} userLabel={userLabel} />;
  }

  const sidebar = (
    <SidebarContent
      me={me}
      qbo={qbo}
      review={review}
      userLabel={userLabel}
      pathname={pathname}
      onNavigate={() => setNavOpen(false)}
    />
  );

  return (
    <div className="min-h-screen lg:grid lg:grid-cols-[15rem_1fr]">
      {/*
        Mobile top bar. The nav used to live here as a horizontally scrolling
        strip, which hid most of the destinations behind a scrollbar nobody
        looks for — on a narrow phone two of seven links were visible.
      */}
      <header className="sticky top-0 z-30 flex items-center gap-3 border-b border-line bg-surface px-4 py-3 lg:hidden">
        <button
          ref={toggleRef}
          type="button"
          onClick={() => setNavOpen(true)}
          aria-label="Open navigation"
          aria-expanded={navOpen}
          aria-controls="app-nav"
          className="-ml-1 rounded-lg p-2 text-ink-muted transition hover:bg-raised hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
          <PanelLeft className="h-5 w-5" />
        </button>

        <Link href="/" className="min-w-0">
          <span className="block truncate text-sm font-semibold tracking-tight">
            LedgerLens
          </span>
        </Link>

        {openReviews > 0 && (
          <Link href="/review" className="ml-auto shrink-0">
            <Badge tone="warn">
              <ClipboardCheck className="h-3 w-3" />
              {openReviews}
            </Badge>
          </Link>
        )}
      </header>

      {/* Scrim. Fading rather than unmounting keeps the close animation visible. */}
      <div
        aria-hidden
        onClick={() => setNavOpen(false)}
        className={cn(
          "fixed inset-0 z-40 bg-black/50 transition-opacity duration-200 lg:hidden",
          navOpen ? "opacity-100" : "pointer-events-none opacity-0",
        )}
      />

      {/*
        The drawer stays mounted and slides, so it animates in both directions.
        `inert` is what keeps that honest: while closed it is still in the DOM
        and would otherwise stay tabbable and readable by a screen reader from
        off-screen.
      */}
      <div
        id="app-nav"
        role="dialog"
        aria-modal="true"
        aria-label="Navigation"
        inert={!navOpen}
        className={cn(
          "fixed inset-y-0 left-0 z-50 flex w-[17rem] flex-col border-r border-line bg-surface transition-transform duration-200 ease-out lg:hidden",
          navOpen ? "translate-x-0" : "-translate-x-full",
        )}
      >
        <div className="flex justify-end px-3 pt-3">
          <button
            ref={closeRef}
            type="button"
            onClick={() => setNavOpen(false)}
            aria-label="Close navigation"
            className="rounded-lg p-2 text-ink-muted transition hover:bg-raised hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
          >
            <X className="h-5 w-5" />
          </button>
        </div>
        {sidebar}
      </div>

      {/* Desktop sidebar — always present, never a drawer. */}
      <aside className="hidden bg-surface lg:sticky lg:top-0 lg:block lg:h-screen lg:border-r lg:border-line">
        {sidebar}
      </aside>

      <main className="min-w-0 px-5 py-6 sm:px-8 sm:py-8">
        {/*
          Above the page content, not inside it: a stalled queue is the reason
          whatever the user is looking at is not moving, so it has to be the
          first thing they read.
        */}
        <QueueStalledBanner />
        {children}
      </main>
    </div>
  );
}

/**
 * The nav itself, rendered twice — once in the mobile drawer, once in the
 * desktop sidebar. Sharing it is what stops the two drifting, which is how a
 * link ends up reachable on a laptop and missing on a phone.
 */
function SidebarContent({
  me,
  qbo,
  review,
  userLabel,
  pathname,
  onNavigate,
}: {
  me: Me | undefined;
  qbo: QBOStatus | undefined;
  review: ReviewSummary | undefined;
  userLabel?: string | null;
  pathname: string;
  onNavigate: () => void;
}) {
  const openReviews = review?.open_total ?? 0;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="px-5 py-5">
        <Link href="/" onClick={onNavigate} className="block">
          <div className="text-base font-semibold tracking-tight">LedgerLens</div>
          <div className="mt-0.5 text-xs text-ink-faint">Invoices → QuickBooks Bills</div>
        </Link>
      </div>

      <nav className="flex flex-col gap-1 overflow-y-auto px-3 pb-3">
        {NAV.filter((item) => !item.adminOnly || me?.is_admin).map((item) => {
          const active = item.exact ? pathname === item.href : pathname.startsWith(item.href);
          const Icon = item.icon;
          return (
            <Link
              key={item.href}
              href={item.href}
              // Also closes when the tapped link *is* the current page, which
              // the route-change check in `AppShell` cannot see.
              onClick={onNavigate}
              aria-current={active ? "page" : undefined}
              className={cn(
                "flex shrink-0 items-center gap-2.5 rounded-lg px-3 py-2 text-sm transition",
                active
                  ? "bg-accent-soft font-medium text-accent"
                  : "text-ink-muted hover:bg-raised hover:text-ink",
              )}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span>{item.label}</span>
              {item.badge === "review" && openReviews > 0 && (
                <span className="tnum ml-auto rounded-full bg-warn-soft px-1.5 py-0.5 text-[10px] font-semibold text-warn">
                  {openReviews}
                </span>
              )}
            </Link>
          );
        })}
      </nav>

      <div className="mt-auto border-t border-line px-5 py-4">
        {/*
          Which QuickBooks company this installation points at, always visible.
          Pushing a real bill into a sandbox — or a test bill into production —
          is an expensive thing to discover after the fact.
        */}
        {qbo?.connected && (
          <div className="mb-3 text-xs">
            <div className="text-ink-faint">QuickBooks</div>
            <div className="mt-0.5 flex items-center gap-1.5">
              <span className="truncate text-ink">{qbo.company_name ?? qbo.realm_id}</span>
              {qbo.environment && (
                <Badge tone={qbo.environment === "production" ? "danger" : "neutral"}>
                  {qbo.environment}
                </Badge>
              )}
            </div>
          </div>
        )}
        <div className="truncate text-xs text-ink-muted" title={userLabel ?? undefined}>
          {me?.display_name ?? me?.email ?? userLabel ?? "Signed in"}
        </div>
        {me?.role && (
          <div className="mt-0.5 text-[11px] text-ink-faint capitalize">{me.role}</div>
        )}
        <div className="mt-3">
          <SignOutButton />
        </div>
      </div>
    </div>
  );
}

function NotProvisioned({
  message,
  userLabel,
}: {
  message: string;
  userLabel?: string | null;
}) {
  return (
    <div className="flex min-h-screen items-center justify-center px-6">
      <div className="w-full max-w-md rounded-xl border border-line bg-surface p-6 text-center">
        <ShieldAlert className="mx-auto h-8 w-8 text-warn" />
        <h1 className="mt-3 text-lg font-semibold">Access not granted yet</h1>
        <p className="mt-2 text-sm text-ink-muted">{message}</p>
        {userLabel && (
          <p className="mt-3 text-xs text-ink-faint">
            Signed in as <span className="font-mono">{userLabel}</span>. Give an administrator
            this address so they can grant access.
          </p>
        )}
        <div className="mt-5 flex justify-center">
          <SignOutButton />
        </div>
      </div>
    </div>
  );
}

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <header className="mb-6 flex flex-wrap items-start justify-between gap-4">
      <div className="min-w-0">
        <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
        {description && <p className="mt-1 text-sm text-ink-muted">{description}</p>}
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </header>
  );
}
