import type {
  CompilationResponse,
  EngineJobResponse,
  FindingRow,
  InputFieldSpec,
  OutputVariableSpec,
  RunCreateRequest,
  RunResponse,
  RunStepEvent,
  SourceExcerpt,
} from "@/lib/types";

/** Synthetic test data. None of these values are real results. */

export const RUN_ID = "11111111-1111-4111-8111-111111111111";
export const COMPILATION_ID = "22222222-2222-4222-8222-222222222222";

export const SOURCES: SourceExcerpt[] = [
  {
    citation: "Example policy manual, rule 1",
    url: "https://example.com/manual",
    accessed: "2026-12-22",
    text: "Income limit for size 2 is $52,034.45.",
  },
];

export const INPUT_FIELDS: InputFieldSpec[] = [
  { name: "ms_ccpp_countable_income", entity: "spm_unit", type: "float", unit: "USD/month", definition: "Income" },
  { name: "spm_unit_size", entity: "spm_unit", type: "int", unit: "count", definition: "Size" },
];

export const OUTPUT_VARIABLE: OutputVariableSpec = {
  name: "ms_ccpp_income_eligible",
  entity: "spm_unit",
  type: "bool",
  definition: "Eligible",
};

export const REQUEST: RunCreateRequest = {
  case_id: "R12",
  rule_text: "Income limit for size 2 is $52,034.45.",
  sources: SOURCES,
  output_variable: OUTPUT_VARIABLE,
  input_fields: INPUT_FIELDS,
  jurisdiction: "MS",
  period: "2026-10",
  use_cached_preset: true,
};

export function makeRun(overrides: Partial<RunResponse> = {}): RunResponse {
  return {
    id: RUN_ID,
    status: "AWAITING_APPROVAL",
    case_id: "R12",
    jurisdiction: "MS",
    period: "2026-10",
    active_compilation_id: COMPILATION_ID,
    approved_hash: null,
    total_cost_usd: "0",
    data_origin: "RECORDED_TRACE",
    preset_disclosure: null,
    created_at: "2026-12-22T20:00:00Z",
    updated_at: "2026-12-22T20:00:00Z",
    ...overrides,
  };
}

/** Rule with one undecided outcome branch (the final null) and a lookup that uses null as "no entry". */
export const RULE_WITH_UNDECIDED_BRANCH = [
  "if",
  [
    "le",
    ["var", "ms_ccpp_countable_income"],
    ["div", ["coalesce", ["if", ["eq", ["var", "spm_unit_size"], 2], 52034.45, null]], 12],
  ],
  true,
  null,
];

export function makeCompilation(overrides: Partial<CompilationResponse> = {}): CompilationResponse {
  return {
    id: COMPILATION_ID,
    run_id: RUN_ID,
    revision: 1,
    source_origin: "LLM_DRAFT",
    abstain: false,
    abstain_reason: "",
    clauses: [
      { id: "C3", type: "threshold", quote: "$52,034.45", fields: ["ms_ccpp_countable_income", "spm_unit_size"] },
    ],
    rule: RULE_WITH_UNDECIDED_BRANCH,
    open_questions: [
      {
        id: "Q_AUTO_1",
        prompt: "Rule leaves outcome undecided (when condition does not hold). What should it return?",
        default_assumption: "",
        resolved_value: null,
        affected_clause_ids: ["C3"],
      },
    ],
    unmapped_sentences: [],
    notes: "",
    checker_valid: true,
    checker_warnings: [
      "1 undecided null branch(es) remain in the compiled rule",
      "1 open question(s) await human resolution",
    ],
    created_at: "2026-12-22T20:00:00Z",
    ...overrides,
  };
}

export function makeStep(overrides: Partial<RunStepEvent> & Pick<RunStepEvent, "step_type">): RunStepEvent {
  return {
    step_index: 1,
    status: "COMPLETE",
    model_id: null,
    provider: null,
    input_tokens: 0,
    output_tokens: 0,
    cost_usd: "0",
    latency_ms: 0,
    payload: {},
    error_text: null,
    created_at: "2026-12-22T20:00:00Z",
    ...overrides,
  };
}

export function makeJob(overrides: Partial<EngineJobResponse> = {}): EngineJobResponse {
  return {
    job_id: "33333333-3333-4333-8333-333333333333",
    status: "COMPLETE",
    engine_version: "2.239.23",
    queue_position: null,
    attempt: 1,
    heartbeat_at: "2026-12-22T20:01:00Z",
    progress_done: 12,
    progress_total: 12,
    results_count: 12,
    error_text: null,
    ...overrides,
  };
}

export const FINDINGS: FindingRow[] = [
  {
    id: "f1",
    pair_id: "pair-0000",
    changed_field: "ms_ccpp_countable_income",
    left_inputs: { ms_ccpp_countable_income: 4336.2, spm_unit_size: 2, state_code: "MS" },
    right_inputs: { ms_ccpp_countable_income: 4337.2, spm_unit_size: 2, state_code: "MS" },
    expected_left: true,
    expected_right: false,
    engine_outputs: {
      "2.239.23": { left: true, right: false },
      "2.239.12": { left: false, right: false },
    },
    review_label: "KNOWN_HISTORICAL_FIX",
    data_origin: "LIVE_ENGINE",
    preset_disclosure: null,
    clause_quote: "$52,034.45",
  },
];
