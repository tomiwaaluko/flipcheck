import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Flipcheck — Human-Approved Regulatory Rule Verification",
  description:
    "Compile official policy text into source-quoted clauses, approve every threshold and ambiguity, and verify against PolicyEngine.",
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
