import { AppShell } from "@/components/app-shell";
import { auth } from "@/lib/auth/server";

// Server components that read the session must render dynamically.
export const dynamic = "force-dynamic";

/**
 * Layout for every signed-in page.
 *
 * `proxy.ts` already redirects an unauthenticated visitor to the sign-in page,
 * so by the time this renders there is a session. What there may *not* be is a
 * LedgerLens profile — `AppShell` handles that case, because it is the API's
 * answer, not the identity provider's.
 */
export default async function AppLayout({ children }: { children: React.ReactNode }) {
  const { data: session } = await auth.getSession();
  const label = session?.user?.name ?? session?.user?.email ?? null;

  return <AppShell userLabel={label}>{children}</AppShell>;
}
