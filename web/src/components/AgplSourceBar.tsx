"use client";

import React, { useEffect, useRef, useState } from "react";
import { Code2, ExternalLink, X } from "lucide-react";
import { getApiBaseUrl } from "@/lib/config";
import { safeHttpsHref } from "@/lib/safety";
import type { SourceOfferResponse } from "@/lib/types";

interface AgplSourceModalProps {
  sourceOffer: SourceOfferResponse | null;
  sourceError: string | null;
  onRetry: () => void;
}

function SafeLinkOrText({ url, label }: { url: string; label: string }) {
  const href = safeHttpsHref(url);
  if (!url.trim()) {
    return <span className="text-sm text-slate-700">{label}: source link is not published yet</span>;
  }
  if (!href) {
    return (
      <span className="font-mono text-sm text-slate-700 break-all">
        {label}: {url} (non-HTTPS URL not linked)
      </span>
    );
  }
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap font-medium text-teal-700 underline underline-offset-2 hover:text-teal-900"
    >
      {label}
      <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
    </a>
  );
}

export function AgplSourceControls({ sourceOffer, sourceError, onRetry }: AgplSourceModalProps) {
  const [open, setOpen] = useState(false);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const titleId = React.useId();
  const apiSourceHttps = safeHttpsHref(`${getApiBaseUrl()}/api/source`);

  useEffect(() => {
    if (!open) return;
    const trigger = triggerRef.current;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeButtonRef.current?.focus();
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Tab") {
        const controls = dialogRef.current?.querySelectorAll<HTMLElement>("button:enabled, a[href]");
        if (!controls?.length) return;
        const first = controls[0];
        const last = controls[controls.length - 1];
        if (document.activeElement === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }
      if (event.key === "Escape") {
        setOpen(false);
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.body.style.overflow = previousOverflow;
      trigger?.focus();
    };
  }, [open]);

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          ref={triggerRef}
          aria-haspopup="dialog"
          onClick={() => setOpen(true)}
          className="source-trigger"
        >
          <Code2 className="h-3.5 w-3.5 text-slate-600" aria-hidden="true" />
          License & source code (AGPL-3.0)
        </button>
        {apiSourceHttps ? (
          <a
            href={apiSourceHttps}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 text-sm font-medium text-teal-700 underline underline-offset-2 hover:text-teal-900"
          >
            JSON
            <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </a>
        ) : null}
      </div>

      {open ? (
        <div
          ref={dialogRef}
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
        >
          <div className="max-h-[85vh] w-full max-w-2xl overflow-y-auto rounded-xl bg-white p-4 sm:p-6 shadow-xl">
            <div className="flex items-start justify-between gap-4 border-b border-slate-200 pb-3">
              <div>
                <h2 id={titleId} className="text-base font-semibold text-slate-900">
                  AGPL-3.0 Corresponding Source Offer
                </h2>
                <p className="mt-0.5 text-sm text-slate-600">
                  This app is open source. Because it builds on the AGPL-licensed PolicyEngine packages, the license
                  requires offering the exact source code running here — this page is that offer. Technical detail:
                  every API response carries{" "}
                  <code className="rounded bg-slate-100 px-1 py-0.5 font-mono">X-AGPL-Source: /api/source</code>.
                </p>
              </div>
              <button
                ref={closeButtonRef}
                type="button"
                aria-label="Close source offer dialog"
                onClick={() => setOpen(false)}
                className="shrink-0 rounded p-2 text-slate-600 hover:bg-slate-100 hover:text-slate-800"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            {sourceError ? (
              <div className="mt-4 rounded border border-red-200 bg-red-50 p-3 text-sm text-red-900">
                <p>The source offer details could not be loaded. {sourceError}</p>
                <button
                  type="button"
                  onClick={onRetry}
                  className="mt-2 rounded border border-red-300 bg-white px-2.5 py-1 font-medium text-red-800 hover:bg-red-100"
                >
                  Try again
                </button>
              </div>
            ) : sourceOffer ? (
              <div className="mt-4 space-y-4 text-sm text-slate-800">
                <dl className="grid grid-cols-1 gap-2 rounded-md border border-slate-200 bg-slate-50 p-3 sm:grid-cols-2">
                  <div>
                    <dt className="font-medium text-slate-600">License</dt>
                    <dd className="font-mono font-semibold text-slate-900">{sourceOffer.license}</dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-600">Exact build running (git SHA)</dt>
                    <dd className="font-mono text-slate-900">{sourceOffer.git_sha}</dd>
                  </div>
                </dl>

                <div className="space-y-1.5">
                  <h3 className="font-semibold text-slate-900">Download the source of this exact deployment</h3>
                  <ul className="space-y-1 pl-1">
                    <li>
                      <SafeLinkOrText url={sourceOffer.repo_archive_url} label="Repository Source Archive" />
                    </li>
                    <li>
                      <SafeLinkOrText url={sourceOffer.dockerfile_url} label="Dockerfile" />
                    </li>
                    <li>
                      <SafeLinkOrText url={sourceOffer.requirements_lock_url} label="Hashed requirements.lock" />
                    </li>
                    <li>
                      <SafeLinkOrText url={sourceOffer.acknowledgments_url} label="ACKNOWLEDGMENTS.md" />
                    </li>
                    <li>
                      <a
                        href="/third-party-notices.txt"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap font-medium text-teal-700 underline underline-offset-2 hover:text-teal-900"
                      >
                        Third-party browser notices
                        <ExternalLink className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      </a>
                    </li>
                  </ul>
                </div>

                <div className="space-y-2">
                  <h3 className="font-semibold text-slate-900">Open-source packages this app builds on (pinned versions)</h3>
                  <div className="divide-y divide-slate-200 rounded-md border border-slate-200">
                    {sourceOffer.upstream_packages.map((pkg) => (
                      <div
                        key={`${pkg.name}-${pkg.version}`}
                        className="flex flex-col justify-between gap-1 p-2.5 sm:flex-row sm:items-center"
                      >
                        <div className="min-w-0">
                          <span className="font-mono font-semibold text-slate-900">
                            {pkg.name}=={pkg.version}
                          </span>
                          <span className="ml-2 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-sm text-slate-700">
                            {pkg.license}
                          </span>
                        </div>
                        <SafeLinkOrText url={pkg.source_archive_url} label="Source Archive" />
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            ) : (
              <p className="mt-4 text-sm text-slate-600">Loading source offer details…</p>
            )}
          </div>
        </div>
      ) : null}
    </>
  );
}

export function AgplFooter({ sourceOffer, sourceError, onRetry }: AgplSourceModalProps) {
  return (
    <footer className="mt-auto border-t border-slate-200 bg-white">
      <div className="page-width flex flex-col gap-3 py-5 text-sm text-slate-600 md:flex-row md:items-center md:justify-between">
        <div className="space-y-0.5">
          <p className="font-medium text-slate-800">
            Flipcheck — open source under the AGPL-3.0 license; the exact source of this deployment is offered here
          </p>
          <p>
            {sourceOffer
              ? `License: ${sourceOffer.license} · Build SHA: ${sourceOffer.git_sha} · Upstream: ${sourceOffer.upstream_packages.map((p) => `${p.name} ${p.version}`).join(", ")}`
              : "Source offer details are served by the API (GET /api/source)."}
          </p>
        </div>
        <AgplSourceControls sourceOffer={sourceOffer} sourceError={sourceError} onRetry={onRetry} />
      </div>
    </footer>
  );
}
