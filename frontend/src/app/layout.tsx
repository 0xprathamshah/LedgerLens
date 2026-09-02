import type { Metadata } from "next";
import { Manrope, Plus_Jakarta_Sans } from "next/font/google";

import { QueryProvider } from "@/lib/query-provider";
import "./globals.css";

/**
 * Two families, one job each.
 *
 * Manrope carries headings and numbers; Plus Jakarta Sans carries running text.
 * Both are variable fonts, so the whole weight range costs one file per family
 * rather than one per weight.
 *
 * They are exposed as CSS variables instead of `className` because the type
 * scale is decided in `globals.css` — a heading picks up Manrope by being a
 * heading, not by every component remembering to add a class. `display: "swap"`
 * keeps text visible during load; `next/font` self-hosts the files and reserves
 * the right metrics, so the swap does not shift the layout.
 */
const manrope = Manrope({
  subsets: ["latin"],
  display: "swap",
  variable: "--font-manrope",
});

const jakarta = Plus_Jakarta_Sans({
  subsets: ["latin"],
  display: "swap",
  variable: "--font-jakarta",
});

export const metadata: Metadata = {
  title: "LedgerLens",
  description: "Invoice to QuickBooks Bill automation",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html
      lang="en"
      suppressHydrationWarning
      className={`${manrope.variable} ${jakarta.variable}`}
    >
      {/*
        Colour comes from the tokens in `globals.css`, not palette utilities.
        The `bg-neutral-50 dark:bg-neutral-950` that used to be here declared a
        second source of truth for the app's largest surface and a second dark
        mode to keep in step with the first — the exact drift the token layer
        exists to prevent.
      */}
      <body className="min-h-screen antialiased">
        <QueryProvider>{children}</QueryProvider>
      </body>
    </html>
  );
}
