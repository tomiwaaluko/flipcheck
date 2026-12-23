"use client";

import React from "react";
import { AlertTriangle, ExternalLink } from "lucide-react";
import { getHeldoutBenchmarkUrl } from "@/lib/config";
import { safeHttpsHref } from "@/lib/safety";

export function HonestyBanner() {
  const heldoutHref = safeHttpsHref(getHeldoutBenchmarkUrl());

  return (
    <div
      role="region"
      aria-label="Benchmark and accuracy disclosure"
      className="border-b border-amber-300 bg-amber-50 text-amber-950"
    >
      <div className="mx-auto flex max-w-7xl flex-col gap-1.5 px-4 py-2.5 text-xs sm:flex-row sm:items-center sm:justify-between sm:px-6">
        <div className="flex items-start gap-2 sm:items-center">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700 sm:mt-0" aria-hidden="true" />
          <p className="leading-snug">
            <span className="mr-1.5 inline-block rounded bg-amber-200 px-1.5 py-0.5 font-semibold uppercase tracking-wide text-amber-950">
              No accuracy claim
            </span>
            The frozen pre-registered test ended <strong>INCONCLUSIVE</strong>. A later repaired run (not
            pre-registered, not adjudicated) exposed <strong>1 of 12</strong> defects in each of 3 runs; the gate
            required <strong>8 of 12</strong> in at least 2 runs. Independent engine/scoring replay matched those
            figures. A person must approve every rule clause before testing.
          </p>
        </div>
        {heldoutHref ? (
          <a
            href={heldoutHref}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex shrink-0 items-center gap-1 font-medium text-amber-900 underline decoration-amber-600 underline-offset-2 hover:text-amber-950"
          >
            Read the held-out benchmark report
            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
          </a>
        ) : (
          <span className="shrink-0 font-medium text-amber-900">
            Held-out benchmark report link is not published yet
          </span>
        )}
      </div>
    </div>
  );
}
