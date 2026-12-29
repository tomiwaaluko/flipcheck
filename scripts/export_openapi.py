"""Write contracts/openapi.json from contracts/api.py. Run from anywhere."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from contracts.api import render_openapi  # noqa: E402

(ROOT / "contracts" / "openapi.json").write_text(render_openapi(), encoding="utf-8", newline="\n")
