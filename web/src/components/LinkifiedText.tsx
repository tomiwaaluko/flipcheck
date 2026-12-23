import React from "react";
import { splitHttpsLinks } from "@/lib/safety";

/**
 * Renders untrusted text with its https:// URLs as real links. Text is always
 * emitted as React text nodes, so markup inside it is shown, never executed.
 */
export function LinkifiedText({ text, linkClassName }: { text: string; linkClassName?: string }) {
  return (
    <>
      {splitHttpsLinks(text).map((segment, idx) =>
        segment.href ? (
          <a
            key={idx}
            href={segment.href}
            target="_blank"
            rel="noopener noreferrer"
            className={linkClassName ?? "font-medium text-blue-800 underline underline-offset-2 [overflow-wrap:anywhere]"}
          >
            {segment.text}
          </a>
        ) : (
          <React.Fragment key={idx}>{segment.text}</React.Fragment>
        )
      )}
    </>
  );
}
