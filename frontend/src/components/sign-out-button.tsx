"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { LogOut } from "lucide-react";

import { Button } from "@/components/ui";
import { authClient } from "@/lib/auth/client";

export function SignOutButton() {
  const router = useRouter();
  const [pending, setPending] = useState(false);

  async function handleSignOut() {
    setPending(true);
    try {
      await authClient.signOut();
      router.push("/auth/sign-in");
      router.refresh();
    } catch {
      // Only re-enable on failure. On success the redirect is already in
      // flight, and clearing `pending` first gives the user a live "Sign out"
      // button on a page that is being torn down.
      setPending(false);
    }
  }

  return (
    <Button type="button" onClick={handleSignOut} pending={pending} size="sm">
      {!pending && <LogOut className="h-3.5 w-3.5" />}
      {pending ? "Signing out…" : "Sign out"}
    </Button>
  );
}
