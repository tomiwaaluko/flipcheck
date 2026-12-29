# Release notices map

What ships in the public candidate, the licence of each third-party part, and where its notice lives. This is a release checklist, not legal advice. All sources were read on 2026-12-29 UTC unless a row says otherwise.

**The candidate** is `src/`, `contracts/`, `db/`, `data/presets/`, `web/`, `tests/`, the required `scripts/`, the build files, and only the test fixtures that tests load. Other private experiments and unrelated notices are excluded from this public snapshot.

## 1. PolicyEngine licence grants

| Package | "Only" or "or later" | Evidence |
| --- | --- | --- |
| `policyengine-us` 2.239.23 | **Only** (`AGPL-3.0-only`) | [`CITATION.cff`](https://raw.githubusercontent.com/PolicyEngine/policyengine-us/1e6d01017b90e17ba9a86b69861af51f861fa079/CITATION.cff) line 8, `license: AGPL-3.0-only`. The same file is in the PyPI source distribution |
| `policyengine-core` 3.49.42 | **Only** (`AGPL-3.0-only`) | [`CITATION.cff`](https://raw.githubusercontent.com/PolicyEngine/policyengine-core/3.49.42/CITATION.cff) line 8, `license: AGPL-3.0-only`, at tag `3.49.42`. It is in the repository but not in the wheel or source distribution |
| `policyengine-us` 2.239.12 | **Not stated** | Classifier `GNU Affero General Public License v3` in [PyPI metadata](https://pypi.org/pypi/policyengine-us/2.239.12/json) and [`pyproject.toml`](https://raw.githubusercontent.com/PolicyEngine/policyengine-us/61671dedbb7224cc4e0d4f711a3b0043cd55441b/pyproject.toml), plus the AGPL v3 [`LICENSE`](https://raw.githubusercontent.com/PolicyEngine/policyengine-us/61671dedbb7224cc4e0d4f711a3b0043cd55441b/LICENSE). No `CITATION.cff` exists at this commit |

- **Same code as the release.** `policyengine-us` has no Git tag for either version. The PyPI provenance certificate for each release names the commit used above: `1e6d0101…` for 2.239.23, `61671ded…` for 2.239.12 and `4da7e04a…` for core 3.49.42.
- **Nothing contradicts these.** A text scan of each wheel, source distribution and source archive for SPDX tags, "any later version", "or-later" and AGPL wording found no other grant. It skipped binary files and files over 3 MB, and matches in `LICENSE` and changelog files were not reported. The "any later version" wording in `LICENSE` is the FSF's sample notice.
- **Why 2.239.12 differs.** It was uploaded 2026-12-20 12:31 UTC. The [commit that added `CITATION.cff`](https://github.com/PolicyEngine/policyengine-us/commit/c57dae75ed2997249ca2c547d48911dcbfa794c4) is dated 18:02 UTC the same day. Do not apply the later statement to the earlier release.
- **Licence text.** The core `LICENSE` has the same words as the current FSF text. The US `LICENSE` differs only in three `http`/`https` links.

### Correction for `src/flipcheck_api/routes/system.py:23-46`

| Entry | Now | Change to |
| --- | --- | --- |
| US 2.239.23 | `AGPL-3.0-only` | No change |
| US 2.239.12 | `AGPL-3.0-only` | `AGPL-3.0 (this release does not state -only or -or-later)` |
| Core 3.49.42 | `AGPL-3.0 (wheel classifier; SPDX -only/-or-later unverified)` | `AGPL-3.0-only` |

Replace the comment above the core entry, which wrongly says no qualifier exists:

```python
    # Tag 3.49.42 resolves to commit 4da7e04a2e27aaf9dad70c83968c51617dd55b04.
    # CITATION.cff at that tag states "license: AGPL-3.0-only". The wheel and
    # pyproject.toml carry only the unqualified AGPL v3 classifier.
```

The source archive URLs are right and need no change. Earlier pre-release notes repeated the outdated finding.

### Root `LICENSE`

Downloaded with curl from <https://www.gnu.org/licenses/agpl-3.0.txt>. SHA-256 of the committed file: `0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0`. A Windows checkout may convert line endings, so check the Git blob: `git show HEAD:LICENSE | sha256sum`.

Compared word by word with the [SPDX text](https://raw.githubusercontent.com/spdx/license-list-data/main/text/AGPL-3.0-only.txt), the only differences are the same three `http`/`https` links.

## 2. Python packages (`requirements.lock`)

The repository ships only the lock file. The packages themselves are conveyed only if someone distributes a built API image. In that case each notice is inside the installed package's `.dist-info` directory, under the file named here.

Licence labels are copied from PyPI metadata for the exact version, except the PolicyEngine rows, which section 1 settles. "No licence file declared" means the metadata lists none; the wheel may still contain one, so check before distributing an image.

| Package | Version | Licence label | Licence file |
| --- | --- | --- | --- |
| `annotated-doc` | 0.0.7 | MIT | `LICENSE` |
| `annotated-types` | 0.8.0 | MIT | `LICENSE` |
| `anyio` | 4.16.0 | MIT | `LICENSE` |
| `asttokens` | 3.0.2 | Apache 2.0 | `LICENSE` |
| `blosc2` | 4.18.0 | BSD-3-Clause | `LICENSE.txt` |
| `census` | 0.8.27 | BSD | `LICENSE` |
| `certifi` | 2026.11.20 | MPL-2.0 | `LICENSE` |
| `charset-normalizer` | 3.5.3 | MIT | `LICENSE` |
| `click` | 8.5.1 | BSD-3-Clause | `LICENSE.txt` |
| `decorator` | 5.3.2 | BSD-2-Clause | `LICENSE.txt` |
| `et-xmlfile` | 2.0.0 | MIT | no licence file declared in metadata |
| `executing` | 2.3.0 | MIT | `LICENSE.txt` |
| `fastapi` | 0.135.1 | MIT | `LICENSE` |
| `filelock` | 4.7.0 | MIT | `LICENSE` |
| `fsspec` | 2026.9.0 | BSD-3-Clause | `LICENSE` |
| `h11` | 0.16.0 | MIT | `LICENSE.txt` |
| `h5py` | 3.16.0 | BSD-3-Clause | `LICENSE`, `lzf/LICENSE.txt` and 5 more |
| `hf-xet` | 1.8.2 | Apache-2.0 | `LICENSE` |
| `httpcore` | 1.0.9 | BSD-3-Clause | `LICENSE.md` |
| `httpcore2` | 2.18.1 | BSD-3-Clause | `LICENSE.md` |
| `httpx` | 0.29.0 | BSD-3-Clause | `LICENSE.md` |
| `httpx2` | 2.18.1 | BSD-3-Clause | `LICENSE.md` |
| `huggingface-hub` | 2.8.0 | Apache-2.0 | `LICENSE` |
| `idna` | 3.22 | BSD-3-Clause | `LICENSE.md` |
| `iniconfig` | 2.3.1 | MIT | `LICENSE` |
| `ipython` | 8.39.0 | BSD-3-Clause | `LICENSE` |
| `jedi` | 0.20.2 | MIT | `LICENSE.txt`, `AUTHORS.txt` |
| `jellyfish` | 1.3.0 | MIT License | no licence file declared in metadata |
| `jinja2` | 3.1.6 | BSD License | no licence file declared in metadata |
| `jsonpickle` | 4.1.4 | BSD-3-Clause | `LICENSE` |
| `markupsafe` | 3.0.4 | BSD-3-Clause | `LICENSE.txt` |
| `matplotlib-inline` | 0.2.2 | BSD-3-Clause | `LICENSE` |
| `microdf-python` | 1.5.12 | MIT | `LICENSE` |
| `msgpack` | 1.2.4 | Apache-2.0 | `COPYING` |
| `ndindex` | 1.10.1 | MIT | `LICENSE` |
| `networkx` | 3.7 | BSD-3-Clause | `LICENSE.txt` |
| `numexpr` | 2.14.2 | MIT | `LICENSE.txt`, `LICENSES/cpuinfo.txt` |
| `numpy` | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | `LICENSE.txt`, `numpy/_core/include/numpy/libdivide/LICENSE.txt` and 15 more |
| `openpyxl` | 3.1.5 | MIT | no licence file declared in metadata |
| `packaging` | 26.4 | Apache-2.0 OR BSD-2-Clause | `LICENSE`, `LICENSE.APACHE` and 1 more |
| `pandas` | 3.1.2 | BSD-3-Clause | `LICENSE`, `LICENSES/BOTTLENECK_LICENCE` and 17 more |
| `parso` | 0.8.8 | MIT | no licence file declared in metadata |
| `pexpect` | 4.9.0 | ISC license | no licence file declared in metadata |
| `plotly` | 5.24.1 | MIT | no licence file declared in metadata |
| `pluggy` | 1.7.0 | MIT | `LICENSE` |
| `policyengine-core` | 3.49.42 | AGPL-3.0-only (section 1) | `LICENSE` |
| `policyengine-us` | 2.239.23 | AGPL-3.0-only (section 1) | `LICENSE` |
| `prompt-toolkit` | 3.0.53 | BSD License | `LICENSE`, `AUTHORS.rst` |
| `psutil` | 6.1.1 | BSD-3-Clause | no licence file declared in metadata |
| `psycopg` | 3.3.10 | LGPL-3.0-only | `LICENSE.txt` |
| `psycopg-binary` | 3.3.10 | LGPL-3.0-only | `LICENSE.txt` |
| `ptyprocess` | 0.7.0 | ISC License (ISCL) | no licence file declared in metadata |
| `pure-eval` | 0.2.4 | MIT | `LICENSE.txt` |
| `py-cpuinfo` | 9.0.0 | MIT | no licence file declared in metadata |
| `pydantic` | 2.12.5 | MIT | `LICENSE` |
| `pydantic-core` | 2.41.5 | MIT | `LICENSE` |
| `pygments` | 2.21.1 | BSD-2-Clause | `AUTHORS`, `LICENSE` |
| `pytest` | 9.2.0 | MIT | `LICENSE` |
| `python-dateutil` | 4.0.0 | BSD-3-Clause | `AUTHORS.md`, `LICENSE` |
| `pyvis` | 0.3.2 | BSD | no licence file declared in metadata |
| `pyyaml` | 6.0.5 | MIT | `LICENSE` |
| `requests` | 2.34.2 | Apache-2.0 | `LICENSE`, `NOTICE` |
| `sortedcontainers` | 2.4.0 | Apache 2.0 | no licence file declared in metadata |
| `spm-calculator` | 1.1.0 | MIT | `LICENSE` |
| `stack-data` | 0.6.3 | MIT | no licence file declared in metadata |
| `starlette` | 1.11.2 | BSD-3-Clause | `LICENSE.md` |
| `tables` | 3.11.1 | BSD 3-Clause License | `LICENSE.txt` |
| `tenacity` | 9.2.1 | Apache-2.0 | `LICENSE` |
| `threadpoolctl` | 3.8.0 | BSD-3-Clause | `LICENSE` |
| `tqdm` | 4.70.2 | MPL-2.0 AND MIT | `LICENCE` |
| `traitlets` | 5.16.1 | BSD-3-Clause text in the licence field | `LICENSE` |
| `truststore` | 0.10.5 | MIT | `LICENSE` |
| `typing-extensions` | 4.16.0 | PSF-2.0 | `LICENSE` |
| `typing-inspection` | 0.4.5 | MIT | `LICENSE` |
| `tzdata` | 2026.6 | Apache-2.0 | `LICENSE`, `licenses/LICENSE_APACHE` |
| `urllib3` | 2.8.1 | MIT | `LICENSE.txt` |
| `us` | 4.0.0 | BSD-3-Clause text in the licence field | `LICENSE` |
| `uvicorn` | 0.58.0 | BSD-3-Clause | `LICENSE.md` |
| `wcwidth` | 0.9.6 | MIT License | `LICENSE` |

**Bundled native libraries.** The `psycopg-binary`, `blosc2`, `h5py`, `tables` and `numpy` wheels contain compiled libraries, some under the LGPL. `ACKNOWLEDGMENTS.md` lists them from the 2026-12-24 audit; they were not rechecked. The audit found no licence text for OpenBLAS in the `numpy` wheel, so an image would need one added.

## 3. Web packages

### Sent to browsers

This list comes from the source maps of a production build made from the locked dependencies on 2026-12-29, plus Next.js's own source for the polyfills file, which has no source map. The full texts are in [`third_party/web-bundle/THIRD-PARTY-NOTICES.txt`](../../third_party/web-bundle/THIRD-PARTY-NOTICES.txt).

| Component | Version | Licence |
| --- | --- | --- |
| Next.js client runtime | 15.5.31 | MIT |
| React, React DOM, Scheduler, react-server-dom-webpack | React and React DOM 19.3.1, Scheduler 0.28.0, plus the copies inside Next.js | MIT |
| path-to-regexp | 6.3.0 | MIT |
| process | 0.11.10 | MIT |
| core-js | 3.38.1 | MIT |
| whatwg-fetch | 3.0.0 | MIT |
| object-assign | 4.1.1 | MIT |
| lucide-react, with portions from Feather | 0.469.0 | ISC, MIT |
| Tailwind CSS output | 3.4.19 | MIT |
| `@swc/helpers` | 0.5.15 | Apache-2.0 |

The built files keep a notice for Tailwind and a short credit for core-js, but no other licence text was found in them. Recheck this list if `web/package-lock.json` changes.

### Used on the server or during the build

These are the 54 production entries in `web/package-lock.json`, with the licence recorded there. The repository ships the lock file, not the packages. Installed packages generally carry their own notice. The 2026-12-24 audit found none in the `@next/swc-*` packages, and `next` and `styled-jsx` have no `LICENSE` file at their package root.

| Licence | Packages |
| --- | --- |
| 0BSD | `tslib` 2.9.1 |
| Apache-2.0 | `@img/sharp-darwin-arm64` 0.35.6, `@img/sharp-darwin-x64` 0.35.6, `@img/sharp-freebsd-wasm32` 0.35.6, `@img/sharp-linux-arm` 0.35.6, `@img/sharp-linux-arm64` 0.35.6, `@img/sharp-linux-ppc64` 0.35.6, `@img/sharp-linux-riscv64` 0.35.6, `@img/sharp-linux-s390x` 0.35.6, `@img/sharp-linux-x64` 0.35.6, `@img/sharp-linuxmusl-arm64` 0.35.6, `@img/sharp-linuxmusl-x64` 0.35.6, `@img/sharp-webcontainers-wasm32` 0.35.6, `@swc/helpers` 0.5.15, `detect-libc` 2.1.2, `sharp` 0.35.6 |
| Apache-2.0 AND LGPL-3.0-or-later | `@img/sharp-win32-arm64` 0.35.6, `@img/sharp-win32-ia32` 0.35.6, `@img/sharp-win32-x64` 0.35.6 |
| Apache-2.0 AND LGPL-3.0-or-later AND MIT | `@img/sharp-wasm32` 0.35.6 |
| BSD-3-Clause | `source-map-js` 1.3.0 |
| CC-BY-4.0 | `caniuse-lite` 1.0.30001835 |
| ISC | `lucide-react` 0.469.0, `picocolors` 1.1.1, `semver` 7.8.6 |
| LGPL-3.0-or-later | `@img/sharp-libvips-darwin-arm64` 1.3.5, `@img/sharp-libvips-darwin-x64` 1.3.5, `@img/sharp-libvips-linux-arm` 1.3.5, `@img/sharp-libvips-linux-arm64` 1.3.5, `@img/sharp-libvips-linux-ppc64` 1.3.5, `@img/sharp-libvips-linux-riscv64` 1.3.5, `@img/sharp-libvips-linux-s390x` 1.3.5, `@img/sharp-libvips-linux-x64` 1.3.5, `@img/sharp-libvips-linuxmusl-arm64` 1.3.5, `@img/sharp-libvips-linuxmusl-x64` 1.3.5 |
| MIT | `@emnapi/runtime` 1.11.3, `@img/colour` 1.1.0, `@next/env` 15.5.31, `@next/swc-darwin-arm64` 15.5.31, `@next/swc-darwin-x64` 15.5.31, `@next/swc-linux-arm64-gnu` 15.5.31, `@next/swc-linux-arm64-musl` 15.5.31, `@next/swc-linux-x64-gnu` 15.5.31, `@next/swc-linux-x64-musl` 15.5.31, `@next/swc-win32-arm64-msvc` 15.5.31, `@next/swc-win32-x64-msvc` 15.5.31, `client-only` 0.0.1, `nanoid` 3.3.20, `next` 15.5.31, `postcss` 8.4.31, `react` 19.3.1, `react-dom` 19.3.1, `scheduler` 0.28.0, `styled-jsx` 5.1.6 |

- **sharp and libvips.** A standard Linux install includes an LGPL-3.0-or-later libvips binary. Distributing a web image would require its licence texts and a source offer. Deploying from source to a host does not put the binary in this repository.
- **caniuse-lite** data is CC-BY-4.0 and is credited in `ACKNOWLEDGMENTS.md`.
- **Code compiled into Next.js** is summarised in `ACKNOWLEDGMENTS.md`.

## 4. Fonts, icons and images

| Item | Ships? | Licence and notice |
| --- | --- | --- |
| Web fonts | No font files in the repository or in the browser build. CSS names system fonts only | None needed |
| Noto Sans, inside `next` (`@vercel/og`) | Only in an installed `next` package. The app does not import `next/og` | SIL OFL 1.1 per the 2026-12-24 audit; credited in `ACKNOWLEDGMENTS.md` |
| Lucide icons | Yes, in the browser bundle | Section 3 |
| `web/src/app/icon.svg` | Yes | No third-party notice in the file. Treated as project work, which is an assumption |

## 5. Policy excerpts and fixtures

The stored wording was found in every official document on 2026-12-29, ignoring spacing and punctuation. The R12 chart's column headings could not be matched automatically because of the table layout.

| File | Source | Published terms | Redistribution |
| --- | --- | --- | --- |
| `data/presets/CA_MEDICAID_1619B.json` | 42 CFR 435.120, GovInfo | [U.S. government work](https://www.govinfo.gov/about/policies#copyright), 17 U.S.C. §105 | **Clear** in the U.S. |
| `data/presets/R05.json` | New Jersey P.L. 1996, c. 60, and 2023 NJ-1040 instructions | [NJ legal statement](https://www.nj.gov/nj/legal.shtml), section F: anyone may "view, copy or distribute State information found here without obligation to the State", unless stated otherwise. No warranty against other claims. The [Legislature's disclaimer](https://www.njleg.state.nj.us/disclaimer) says the information is free to the public but gives no copying terms | **Permitted** for the instructions. **No express grant** found for the law text |
| `data/presets/R12.json` and fixture `R12.json` | Mississippi CCPP Policy Manual rule 5.1(2), and FFY 2027 copayment chart | No copyright line found in either PDF. The [agency site](https://www.mdhs.ms.gov/) footer says "All Rights Reserved", and no reuse terms were found | **Unclear** |
| Fixture `R16.json` | 2025 NJ-1040 instructions, line 7 | Same NJ legal statement | **Permitted** |
| Fixture `R10.json` | North Carolina Work First State Plan | [NC terms](https://www.nc.gov/disclaimer-terms-use): copying for "non-commercial use", "without alteration", with the source cited | **Conflicts** with commercial use or modification |
| Fixture `R23.json` | Indiana Medicaid Policy Manual 5000 | [IN.gov terms](https://www.in.gov/core/terms_of_use.html): "for your own personal use, and not for republication, distribution" | **Conflicts** with publication |

**R12.** The excerpts are short, factual and from a public agency's rules, which may favour reuse, but no permission was found. They are quoted with credit so a reviewer can check the rule against its source, and are not covered by this project's licence.

**Fixtures.** This release ships only R16 from `experiments/flipcheck-heldout/corpus/public/`. Tests now use synthetic text in place of R10 and R23, and read R12 from `data/presets/`. Before that change, tests used these four files:

| Fixture | Used by |
| --- | --- |
| R10 | `tests/core/test_checker_and_prompts.py` |
| R12 | `tests/core/`, `tests/engine/test_runner.py` |
| R16 | `tests/core/test_boundary_and_scorer.py` |
| R23 | `tests/core/test_boundary_and_scorer.py`, `tests/core/test_checker_and_prompts.py` |

The other 20 should not ship. Their terms were not reviewed.

**PolicyEngine labels.** These field definitions match text in the same variable's source file in `policyengine-us` 2.239.23. Treat them as copied upstream text under its AGPL licence. `ACKNOWLEDGMENTS.md` carries the credit.

| File | Copied definitions |
| --- | --- |
| Preset R05 | 16 of 17 |
| Preset R12, fixtures R10, R12 and R23 | 17 of 17 each |
| Fixture R16 | 16 of 17 |
| Preset CA_MEDICAID_1619B | 0 of 4 |

**Other fixture data.** The seeded results in R05 and R12 are recorded `policyengine-us` 2.239.12 output for synthetic households. Some other tests and `web/` files also quote or cite these rules; the same terms apply to any quoted passage.

