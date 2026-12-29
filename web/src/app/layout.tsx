import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Flipcheck — test benefit and tax rules transparently",
  description:
    "Flipcheck drafts a rule from official benefit and tax text with quotes, requires a person to approve it, and tests households around the cutoffs in PolicyEngine.",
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
