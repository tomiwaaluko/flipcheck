# Acknowledgments and third-party notices

This file credits the third-party work used by Flipcheck. It is an attribution and compliance aid, not legal advice, and it grants no rights beyond the upstream licences. [`docs/release/NOTICES-MAP.md`](docs/release/NOTICES-MAP.md) lists every shipped component with its licence and where its notice lives.

Dependency metadata was verified 2026-12-23 and 2026-12-24 UTC and rechecked 2026-12-29 UTC, together with the PolicyEngine licence grants and the contents of the browser bundle.

## Licence of the application code

Flipcheck's own application code is licensed under AGPL-3.0-only.

The scope is the original code in `src/`, `contracts/`, `db/`, `scripts/`, `tests/` and `web/`, plus the build files. [`LICENSE`](LICENSE) holds the unedited GNU AGPL version 3 text from <https://www.gnu.org/licenses/agpl-3.0.txt>. That scope does not cover third-party software, quoted government text, or labels taken from PolicyEngine, which keep their own terms as described below.

## Product application dependencies

### PolicyEngine

Flipcheck imports these two packages unmodified. Both are by PolicyEngine and its contributors, and `policyengine-core` is a fork of [OpenFisca-Core](https://github.com/OpenFisca/OpenFisca-Core).

| Package | Use | Upstream grant | Exact source |
| --- | --- | --- | --- |
| `policyengine-us` 2.239.23 | Installed | AGPL version 3 **only** | [`1e6d0101`](https://github.com/PolicyEngine/policyengine-us/tree/1e6d01017b90e17ba9a86b69861af51f861fa079) |
| `policyengine-core` 3.49.42 | Installed | AGPL version 3 **only** | [`4da7e04a`](https://github.com/PolicyEngine/policyengine-core/tree/4da7e04a2e27aaf9dad70c83968c51617dd55b04) |
| `policyengine-us` 2.239.12 | Not installed; produced the seeded historical results | AGPL version 3; "only" or "or later" **not stated** | [`61671ded`](https://github.com/PolicyEngine/policyengine-us/tree/61671dedbb7224cc4e0d4f711a3b0043cd55441b) |

The evidence for each grant is in the notices map, section 1.

Most `input_fields[].definition` strings in `data/presets/R05.json` and `R12.json`, and in the retained test fixtures, are variable labels copied from `policyengine-us`. They remain under its licence.

### Backend Python packages

All 79 distributions locked in `requirements.lock` were verified against exact-version metadata (wheel `METADATA`, re-verified inside the pinned `python:3.12-slim` image where noted, and PyPI release metadata). The complete table is in the [notices map](docs/release/NOTICES-MAP.md), section 2. Summary by license identifier:

| License identifier | Distributions (locked versions in `requirements.lock`) |
| --- | --- |
| **AGPL-3.0-only** (upstream `CITATION.cff`) | `policyengine-us`, `policyengine-core` |
| **LGPL-3.0-only** | `psycopg`, `psycopg-binary` |
| **MPL-2.0** | `certifi` |
| **MPL-2.0 AND MIT** | `tqdm` |
| **Apache-2.0** (incl. metadata label `Apache 2.0` / `Apache Software License`) | `asttokens`, `hf-xet`, `huggingface-hub`, `msgpack`, `requests` (ships NOTICE "Requests Copyright 2019 Kenneth Reitz"), `sortedcontainers`, `tenacity`, `tzdata` |
| **Apache-2.0 OR BSD-2-Clause** | `packaging` |
| **PSF-2.0** | `typing-extensions` |
| **BSD-3-Clause** (incl. `BSD`/`BSD License`/`BSD 3-Clause License` metadata labels verified as BSD-3-Clause text) | `blosc2`, `census` (Sunlight Labs/DataMade), `click`, `fsspec`, `h5py`, `httpcore`, `httpcore2`, `httpx`, `httpx2`, `idna`, `ipython`, `Jinja2`, `jsonpickle`, `MarkupSafe`, `matplotlib-inline`, `networkx`, `pandas`, `prompt_toolkit`, `psutil`, `python-dateutil` 4.0.0, `pyvis`, `starlette`, `tables`, `threadpoolctl`, `traitlets`, `us` (full BSD-3-Clause text embedded in PyPI metadata, copyright Sunlight Labs), `uvicorn` |
| **BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0** | `numpy` |
| **BSD-2-Clause** | `decorator`, `Pygments` |
| **ISC** (incl. `ISC license` / `ISC License (ISCL)` labels) | `pexpect`, `ptyprocess` |
| **MIT** (incl. `MIT License` label) | `annotated-doc`, `annotated-types`, `anyio`, `charset-normalizer`, `et-xmlfile` (also ships `LICENCE.python` for copied CPython code), `executing`, `fastapi`, `filelock`, `h11`, `iniconfig`, `jedi` (bundles typeshed data under Apache-2.0), `jellyfish`, `microdf-python`, `ndindex`, `numexpr`, `openpyxl`, `parso`, `plotly`, `pluggy`, `pure-eval`, `py-cpuinfo`, `pydantic`, `pydantic_core`, `pytest` (test-only transitive pin), `PyYAML`, `spm-calculator`, `stack-data`, `truststore`, `typing-inspection`, `urllib3`, `wcwidth` |

### Native libraries bundled inside Python wheels (binary-verified 2026-12-24)

Distributing the Docker image conveys these compiled artifacts; their licenses and notice obligations travel with them.

- **`psycopg-binary==3.3.10` (LGPL-3.0-only)** bundles in `psycopg_binary.libs/`: **libpq 5.18** (PostgreSQL 18.7 per the upstream build pin; PostgreSQL License), **OpenSSL 3.5.10** (Apache-2.0), **MIT Kerberos** libkrb5/libk5crypto/libgssapi_krb5/krb5support (MIT Kerberos license — BSD-2-Clause-style permission notice plus a U.S. export-control notice that must be preserved), **OpenLDAP** libldap/liblber 2.0.200 (OpenLDAP Public License 2.8), **Cyrus SASL** libsasl2 (BSD-4-Clause-style CMU license with attribution clause), **libcom_err** (MIT-style, e2fsprogs `lib/et`), **libxcrypt** (LGPL-2.1-or-later overall, permissive licenses for some files; manylinux pins 4.5.2), **libkeyutils** (LGPL-2.1-or-later). The wheel's auditwheel SBOM is incomplete and was not relied on. psycopg's upstream build applies a small patch to libpq (gssencmode default); corresponding sources are published upstream.
- **`blosc2==4.18.0` (BSD-3-Clause)** bundles `libblosc2.so` (c-blosc2 v3.10.1, BSD-3-Clause) with compiled-in **LZ4 1.11.1** (BSD-2-Clause), **zstd 1.6.0** (BSD-3-Clause), **zlib-ng 2.3.3** (Zlib), **zfp 1.0.1** (BSD-3-Clause plus an LLNL/U.S. DOE notice), **bitshuffle** and **fastlz** (MIT-style); and **`libtcc.so` — TinyCC 0.9.28rc, LGPL-2.1**. The wheel ships `LICENSE-LIBTCC` with the notice that corresponding minicc source is available at `https://github.com/Blosc/minicc` (minicc is a fork of TinyCC); that source offer must survive any redistribution. miniexpr components: SLEEF (BSL-1.0), tinyexpr (zlib), yyjson (MIT).
- **`h5py==3.16.0` / `tables==3.11.1` (BSD-3-Clause)** bundle **HDF5** (2.0.0 series): BSD-3-Clause-style HDF5 license **plus DOE/LLNL notices that the license requires be retained**, and **libaec/libsz v1.1.4** (BSD-2-Clause-style).
- **`numpy==2.5.5`** bundles **OpenBLAS** (`libscipy_openblas64`): BSD-3-Clause, copyright the OpenBLAS Project. The wheel ships no license text for it; the attribution is carried here — redistribution of the wheel in binary form must reproduce the OpenBLAS copyright notice, which this paragraph supplies for the repository's own disclosure.

### Frontend production dependencies (`web/`)

Direct dependencies (`web/package.json`): `next` (MIT), `react`/`react-dom` (MIT), `lucide-react` (ISC). The full 54-entry production closure of `web/package-lock.json` was verified against installed `package.json` files and npm registry metadata for exact locked versions (2026-12-24); the complete table is in the [notices map](docs/release/NOTICES-MAP.md), section 3. Notable positions:

| Package | Locked version | License | Note |
| --- | --- | --- | --- |
| `next` | 15.5.31 | MIT | see "Next.js bundled components" below |
| `react`, `react-dom` | 19.3.1 | MIT | |
| `lucide-react` | 0.469.0 | ISC | icon set |
| `caniuse-lite` | 1.0.30001835 | **CC-BY-4.0** | attribution: data from caniuse.com, licensed CC-BY-4.0 (full text in package) |
| `@swc/helpers` | 0.5.15 | Apache-2.0 | |
| `tslib` | 2.9.1 | 0BSD | |
| `source-map-js` | 1.3.0 | BSD-3-Clause | |
| `sharp` | 0.35.6 | Apache-2.0 | optional dependency, installed by default on matching platforms; see below |
| `@img/sharp-libvips-*` | 1.3.5 | **LGPL-3.0-or-later** | native image-processing library bundled per-platform |
| `@next/swc-*` | 15.5.31 | MIT | platform binaries (tarballs carry no LICENSE file; metadata MIT) |
| `nanoid`, `styled-jsx`, `client-only`, `scheduler`, `postcss` | locked in `web/package-lock.json` | MIT | |
| `picocolors`, `semver` (nested) | locked | ISC | |
| `detect-libc` | 2.1.2 | Apache-2.0 | |
| `@emnapi/runtime`, `@img/colour` | locked | MIT | |

Development-only tools (`web/package.json` devDependencies, not shipped; versions and licenses from each installed `package.json`): `@testing-library/jest-dom@6.9.1`, `@testing-library/react@16.3.3`, `@types/node@22.20.8`, `@types/react@19.3.4`, `@types/react-dom@19.3.0`, `@vitejs/plugin-react@4.7.0`, `autoprefixer@10.7.1`, `jsdom@25.0.1`, `postcss@8.5.35`, `tailwindcss@3.4.19`, `vitest@2.1.9` (all MIT) and `typescript@5.9.3` (Apache-2.0).

**sharp/libvips deployment fact:** `web/next.config.ts` does not disable image optimization, so on a standard Linux x64 production install `sharp` and the **LGPL-3.0-or-later** `@img/sharp-libvips-linux-x64` binary are present in production. `libvips-cpp.so.8.18.8` statically bundles 29 libraries — including cairo (LGPL-2.1 OR MPL-1.1), glib/pango/fribidi/librsvg/libheif/libexif/proxy-libintl (LGPLv3 positions per the sharp-libvips documentation), aom (BSD-2-Clause plus the AoM Patent License 1.0), and MIT/BSD/zlib-licensed libraries. These duties attach if a build containing the binary is distributed.

### Code sent to browsers

The production build sends code from Next.js, React, path-to-regexp, process, core-js, whatwg-fetch, object-assign, Lucide (including Feather icons), Tailwind CSS and `@swc/helpers` to every visitor. Minification strips most of their notices, so the full texts are in [`third_party/web-bundle/THIRD-PARTY-NOTICES.txt`](third_party/web-bundle/THIRD-PARTY-NOTICES.txt). No font files are sent; the interface uses fonts already on the visitor's device.

### Next.js bundled components (`next@15.5.31`, `dist/compiled/`)

Next.js ships its runtime dependencies as compiled copies in `next/dist/compiled/` (149 directories). Every directory was inventoried and license-verified: 113 carry license evidence inside the bundle itself; the remainder were verified against the exact versions pinned in upstream next `v15.5.31` devDependencies via npm registry metadata. Headline positions:

- **MIT** — the large majority (120 entries), including `webpack`, `terser` is BSD-2-Clause, `@babel/runtime` 7.27.0, `react-refresh` 0.12.0, `react-is` 19.2.0-canary, `image-size` 1.2.1, `querystring-es3` 0.2.1 (MIT per registry), `ua-parser-js` 1.0.35, `zod`, `jsonwebtoken`, and the `babel-packages` bundle compiling 21 `@babel/*` packages pinned upstream (`@babel/core` 7.26.10, `@babel/preset-env` 7.26.9, `@babel/preset-typescript` 7.27.0, …), each verified MIT for the exact version.
- **Apache-2.0** — `@ampproject/toolbox-optimizer`, `@opentelemetry/api`, `amphtml-validator` 1.0.38, `native-url`, `web-vitals(-attribution)`.
- **MPL-2.0** — `@vercel/og` 0.7.2, which embeds `satori` 0.15.2 (MPL-2.0), `@resvg/resvg-wasm` 2.4.0 (MPL-2.0, `resvg.wasm` binary), `yoga-wasm-web` 0.3.3 (MIT, `yoga.wasm` binary), 15 MIT/ISC utility modules, and **Noto Sans Regular 2.007** (`noto-sans-v27-latin-regular.ttf`), copyright Google LLC, licensed under the **SIL Open Font License 1.1**.
- **BSD-3-Clause** — `@hapi/accept` 5.0.2, `source-map`, `source-map08`; **BSD-2-Clause** — `terser`, `dotenv` (embedded in the server runtime); **ISC** — `glob`, `lru-cache`, `semver`, `tar`, `icss-utils` 5.1.0, postcss-modules packages; **CC0-1.0** — `postcss-preset-env` 7.4.3, `string-hash` 1.1.3.

## Container base images

- **API image base:** `python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14` (pinned in `Dockerfile`). Debian bookworm-slim layer; per-package license positions read from the image's own copyright metadata include GPL-2.0/GPL-3.0-family positions for core utilities (glibc, coreutils, apt, bash-family tools), LGPL positions, and many BSD/MIT/public-domain positions; openssl libraries are Apache-2.0 and tzdata is public domain. The `.dockerignore` excludes `docs/`, `experiments/`, `third_party/`, and `web/` from the API image.
- **Local dev/QA database image:** `postgres:17-alpine` (17.12-alpine3.25 verified; **not** bundled in the app image). PostgreSQL itself is under the **PostgreSQL License** (verified at upstream tag `REL_17_12`). The Alpine layer contains GPL-2.0-only components (busybox, apk-tools), GPL-3.0-or-later components (bash, readline, gdbm), musl (MIT), openssl libs (Apache-2.0), ca-certificates-bundle (MPL-2.0 AND MIT), libldap (OLDAP-2.8), libsasl (BSD-3-Clause-Attribution AND BSD-4-Clause), and permissive-licensed support libraries. Running these images is unrestricted; redistributing the images themselves would carry GPL/LGPL license-text and source-offer duties for their components.

## Demo video and thumbnails

The [demo video](https://youtu.be/ro50pgx9C2w) and the project thumbnails were made with the third-party work below. The video and thumbnails are not part of this repository. Sam, the person in the opening, is fictional, and that clip is an AI illustration.

| Used for | Credit | Licence or terms |
| --- | --- | --- |
| Narration voice | [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) by hexgrad, `af_heart` voice, run locally with [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) 0.7.0 | Model: Apache-2.0. kokoro-onnx: MIT |
| Opening four-second illustration of Sam | Gemini Omni Flash 1.1, generated through [Higgsfield](https://higgsfield.ai/); its audio was not used | [Higgsfield usage terms](https://higgsfield.ai/creator-hub/help-center/account/who-owns-my-generations-and-can-i-use-them-commercially) |
| Instrumental music and interface sounds | Generated with OpenAI Sound; no third-party recordings | [OpenAI terms of use](https://openai.com/policies/terms-of-use/) |
| Live rule draft shown in the app | Claude Sonnet 5.6 by Anthropic, called by the hosted app | Anthropic's terms |
| Screen capture of the app, and thumbnail rendering | [Playwright](https://github.com/microsoft/playwright) (`playwright-core` 1.66.1) with Google Chrome | Playwright: Apache-2.0 |
| Animation, captions and video rendering | [Remotion](https://www.remotion.dev/) 4.0.553, with React 19.3.1 | Remotion: [Remotion License](https://github.com/remotion-dev/remotion/blob/main/LICENSE.md). React: MIT |
| Audio mixing and media processing | [FFmpeg](https://ffmpeg.org/) | [GPL build](https://ffmpeg.org/legal.html) |
| Transcribing the narration for checks | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) 1.2.1 with the `base.en` model | MIT |
| Text in the video and thumbnails | [Inter](https://github.com/rsms/inter), copyright 2020 The Inter Project Authors | SIL Open Font License 1.1 |
| Monospaced labels in the video | [IBM Plex Mono](https://github.com/IBM/plex), copyright 2017 IBM Corp. | SIL Open Font License 1.1 |

The PolicyEngine results shown in the video are credited under [PolicyEngine](#policyengine) above.

## Government and public-source material

The presets quote short passages of official text so that a reviewer can check each clause against its source. Quoting them does not place them under this project's licence.

| Where | Source | Terms published by the source |
| --- | --- | --- |
| `data/presets/CA_MEDICAID_1619B.json` | 42 CFR 435.120, [GovInfo](https://www.govinfo.gov/content/pkg/CFR-2025-title42-vol4/xhtml/CFR-2025-title42-vol4-sec435-120.html), 2025-10-01 edition | U.S. government work, no U.S. copyright ([17 U.S.C. §105](https://www.govinfo.gov/about/policies#copyright)) |
| `data/presets/R05.json` | New Jersey [P.L. 1996, c. 60](https://pub.njleg.gov/bills/9697/PL96/60_.PDF#page=4) and [2023 NJ-1040 instructions](https://www.nj.gov/treasury/taxation/pdf/other_forms/tgi-ee/2023/1040i.pdf) | The State's [legal statement](https://www.nj.gov/nj/legal.shtml) allows copying and distribution unless otherwise stated, without a warranty that no other claims exist |
| `data/presets/R12.json` | Mississippi Department of Human Services, [CCPP Policy Manual](https://www.mdhs.ms.gov/wp-content/uploads/2026/01/CCPP-Policy-Manual_Final_1142025.pdf) rule 5.1(2) and [FFY 2027 copayment chart](https://www.mdhs.ms.gov/wp-content/uploads/2026/10/2027-Copayment-Chart.pdf) | No reuse permission found; the agency site says "All Rights Reserved" |

The compiled rules attached to these passages are project work or recorded model output, as each preset's `provenance` states. The presets also refer to PolicyEngine [issue #12528](https://github.com/PolicyEngine/policyengine-us/issues/12528) and pull requests [#10654](https://github.com/PolicyEngine/policyengine-us/pull/10654) and [#11539](https://github.com/PolicyEngine/policyengine-us/pull/11539), which are the work of their authors.

The `policyengine-us` wheel documents its bundled local-sales-tax reference data in `local_sales_tax/SOURCES.md`.

