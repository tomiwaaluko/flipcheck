import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Flipcheck — test benefit and tax rules transparently",
  description:
    "Flipcheck reads official benefit and tax rule text, traces every number to its source, requires a person to approve the rule, and tests households around each cutoff in PolicyEngine.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body className="min-h-screen flex flex-col bg-slate-50 text-slate-900">
        {children}
      </body>
    </html>
  );
}
