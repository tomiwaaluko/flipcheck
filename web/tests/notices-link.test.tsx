import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AgplFooter } from "@/components/AgplSourceBar";
import type { SourceOfferResponse } from "@/lib/types";

describe("AgplSourceBar third-party browser notices link", () => {
  it("links to the locally served third-party-notices.txt file", () => {
    const offer: SourceOfferResponse = {
      license: "AGPL-3.0-only",
      git_sha: "abc1234",
      repo_archive_url: "",
      dockerfile_url: "",
      requirements_lock_url: "",
      acknowledgments_url: "",
      upstream_packages: [
        {
          name: "policyengine-us",
          version: "2.239.23",
          license: "AGPL-3.0-only",
          source_archive_url: "https://github.com/PolicyEngine/policyengine-us/archive/test.tar.gz",
        },
      ],
    };

    render(<AgplFooter sourceOffer={offer} sourceError={null} onRetry={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: /License & source code/i }));
    const noticesLink = screen.getByRole("link", { name: /Third-party browser notices/i });
    expect(noticesLink).toHaveAttribute("href", "/third-party-notices.txt");
    expect(noticesLink).toHaveAttribute("rel", "noopener noreferrer");
  });
});
