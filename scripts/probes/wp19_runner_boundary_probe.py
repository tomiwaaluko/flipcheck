import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO_ROOT / "src"), str(REPO_ROOT)]

from contracts.schemas import ApprovalTarget, EngineJobRequest, LIVE_ENGINE_VERSION
from flipcheck_core.boundary import generate_households
from flipcheck_engine.runner import evaluate_chunk


d = json.loads((REPO_ROOT / "data" / "presets" / "CA_MEDICAID_1619B.json").read_text())
target = ApprovalTarget(
    compilation_id="00000000-0000-0000-0000-000000000000",
    clauses=d["recorded_compilation"]["clauses"],
    rule=d["recorded_compilation"]["rule"],
    open_questions=[],
    context_defaults={"state_code": "CA"},
    output_variable=d["request"]["output_variable"],
    input_fields=d["request"]["input_fields"],
    rule_text=d["request"]["rule_text"],
    sources=d["request"]["sources"],
    period=d["request"]["period"],
    jurisdiction=d["request"]["jurisdiction"],
)
households = generate_households(target, is_preset=True)
req = EngineJobRequest(
    run_id="00000000-0000-0000-0000-000000000000",
    approval_hash="0" * 64,
    engine_version=LIVE_ENGINE_VERSION,
    period=target.period,
    output_variable=target.output_variable,
    input_fields=target.input_fields,
    is_preset=True,
    households=tuple(households),
)
results = evaluate_chunk(req, households, exit_on_timeout=False, exit_on_rss_exceeded=False)
print(
    json.dumps(
        {
            "engine_version": LIVE_ENGINE_VERSION,
            "rows": [
                {"id": h.id, "inputs": h.inputs, "value": r.value, "error": r.error}
                for h, r in zip(households, results)
            ],
        },
        sort_keys=True,
        allow_nan=False,
    )
)
