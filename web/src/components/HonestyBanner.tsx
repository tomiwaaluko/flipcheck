"use client";

import React from "react";
import { Info, ExternalLink } from "lucide-react";
import { getHeldoutBenchmarkUrl } from "@/lib/config";
import { safeHttpsHref } from "@/lib/safety";

export function HonestyBanner() {
  const heldoutHref = safeHttpsHref(getHeldoutBenchmarkUrl());

  return (
    <div
      role="region"
      aria-label="Benchmark and accuracy disclosure"
      className="benchmark"
    >
      <div className="benchmark-line">
        <Info size={16} aria-hidden="true" />
        <span className="font-semibold">NO ACCURACY CLAIM</span>
        <span>Benchmark <strong>INCONCLUSIVE</strong></span>
        {heldoutHref ? (
          <a href={heldoutHref} target="_blank" rel="noopener noreferrer"
            aria-label="Read the held-out benchmark report">
            Report <ExternalLink size={14} aria-hidden="true" />
          </a>
        ) : (
          <span>Held-out benchmark report link is not published yet</span>
        )}
      </div>
      <details>
        <summary>Details</summary>
        <p>
            The frozen pre-registered test ended <strong>INCONCLUSIVE</strong>. A later repaired run (not
            pre-registered, not adjudicated) exposed <strong>1 of 12</strong> defects in each of 3 runs; the gate
            required <strong>8 of 12</strong> in at least 2 runs. Independent engine/scoring replay matched those
            figures. A person must approve every rule clause before testing.
        </p>
      </details>
    </div>
  );
}
