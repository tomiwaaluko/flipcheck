export type RunStatus =
  | "DRAFTING"
  | "AWAITING_APPROVAL"
  | "QUEUED_ENGINE"
  | "RUNNING_ENGINE"
  | "COMPLETE"
  | "FAILED"
  | "HALTED_SPEND_CAP";

export type StepType =
  | "INDEX_SENTENCES"
  | "DRAFT_LLM"
  | "CHECK_AST"
  | "REVISION"
  | "APPROVAL_GATE"
  | "GENERATE_BOUNDARIES"
  | "ENGINE_CHUNK"
  | "COMPLETE"
  | "ERROR";

export type StepStatus = "PENDING" | "RUNNING" | "COMPLETE" | "FAILED" | "SKIPPED";

export type SourceOrigin = "LLM_DRAFT" | "HUMAN_REVISION";

export type EngineJobStatus = "QUEUED" | "LEASED" | "COMPLETE" | "FAILED";

export type DataOrigin = "LIVE_ENGINE" | "SEEDED_HISTORICAL_CACHE" | "RECORDED_TRACE";

export type ReviewLabel = "NEEDS_REVIEW" | "KNOWN_HISTORICAL_FIX" | "MATCH";

export type ClauseType =
  | "condition"
  | "exception"
  | "threshold"
  | "calculation"
  | "definition"
  | "exclusion"
  | "cross_reference"
  | "effective_date"
  | "output";

export type OutputVarType = "bool" | "float" | "int" | "enum";

export type Scalar = boolean | number | string | null;

export interface SourceExcerpt {
  citation: string;
  url: string;
  accessed: string;
  text: string;
}

export interface OutputVariableSpec {
  name: string;
  entity: string;
  type: OutputVarType;
  definition: string;
}

export interface InputFieldSpec {
  name: string;
  entity: string;
  type: string;
  unit: string;
  definition: string;
}

export interface ClauseSpec {
  id: string;
  type: ClauseType;
  quote: string;
  fields: string[];
}

export interface OpenQuestion {
  id: string;
  prompt: string;
  default_assumption: string;
  resolved_value: Scalar;
  affected_clause_ids: string[];
}

export interface UnmappedSentence {
  index: number;
  reason: string;
}

export interface CompilationResponse {
  id: string;
  run_id: string;
  revision: number;
  source_origin: SourceOrigin;
  abstain: boolean;
  abstain_reason: string;
  clauses: ClauseSpec[];
  rule: unknown;
  open_questions: OpenQuestion[];
  unmapped_sentences: UnmappedSentence[];
  notes: string;
  checker_valid: boolean;
  checker_warnings: string[];
  created_at: string;
}

export interface RunCreateRequest {
  case_id: string | null;
  rule_text: string;
  sources: SourceExcerpt[];
  output_variable: OutputVariableSpec;
  input_fields: InputFieldSpec[];
  jurisdiction: string;
  period: string;
  use_cached_preset: boolean;
}

export interface RunResponse {
  id: string;
  status: RunStatus;
  case_id: string | null;
  jurisdiction: string;
  period: string;
  active_compilation_id: string | null;
  approved_hash: string | null;
  total_cost_usd: string | number;
  data_origin: DataOrigin;
  preset_disclosure: string | null;
  created_at: string;
  updated_at: string;
}

export interface RunStepEvent {
  step_index: number;
  step_type: StepType;
  status: StepStatus;
  model_id: string | null;
  provider: string | null;
  input_tokens: number;
  output_tokens: number;
  cost_usd: string | number;
  latency_ms: number;
  payload: Record<string, unknown>;
  error_text: string | null;
  created_at: string;
}

export interface PresetResponse {
  case_id: string;
  title: string;
  disclosure: string | null;
  request: RunCreateRequest;
}

export interface EngineVariablesResponse {
  engine_version: string;
  output_variables: OutputVariableSpec[];
  input_fields: InputFieldSpec[];
}

export interface RevisionCreateRequest {
  base_compilation_id: string;
  clauses: ClauseSpec[];
  rule: unknown;
  open_questions: OpenQuestion[];
}

export interface ApprovalPreviewRequest {
  compilation_id: string;
  context_defaults: Record<string, Scalar>;
}

export interface ApprovalTarget {
  schema_version: string;
  compilation_id: string;
  clauses: ClauseSpec[];
  rule: unknown;
  open_questions: OpenQuestion[];
  context_defaults: Record<string, Scalar>;
  output_variable: OutputVariableSpec;
  input_fields: InputFieldSpec[];
  rule_text: string;
  sources: SourceExcerpt[];
  period: string;
  jurisdiction: string;
}

export interface ApprovalPreviewResponse {
  approval_hash: string;
  target: ApprovalTarget;
}

export interface ApprovalRequest {
  compilation_id: string;
  approval_hash: string;
  context_defaults: Record<string, Scalar>;
  reviewer_label?: string;
}

export interface ExecuteRequest {
  approval_hash: string;
  include_seeded_historical: boolean;
}

export interface EngineJobResponse {
  job_id: string;
  status: EngineJobStatus;
  engine_version: string;
  queue_position: number | null;
  attempt: number;
  heartbeat_at: string | null;
  progress_done: number;
  progress_total: number;
  results_count: number;
  error_text: string | null;
}

export interface EngineVersionPairOutput {
  left?: Scalar;
  right?: Scalar;
}

export interface FindingRow {
  id: string;
  pair_id: string;
  changed_field: string;
  left_inputs: Record<string, Scalar>;
  right_inputs: Record<string, Scalar>;
  expected_left: Scalar;
  expected_right: Scalar;
  engine_outputs: Record<string, EngineVersionPairOutput | Scalar>;
  review_label: ReviewLabel;
  data_origin: DataOrigin;
  preset_disclosure: string | null;
  clause_quote: string;
}

export interface ExportBundle {
  run_id: string;
  approval_hash: string;
  target: ApprovalTarget;
  case_id: string | null;
  engine_versions: string[];
  findings: FindingRow[];
  data_origin: DataOrigin;
  preset_disclosure: string | null;
  exported_at: string;
}

export interface HouseholdVersionSummary {
  engine_version: string;
  role: "current" | "saved_older";
  households_compared: number;
  households_differing: number;
}

export interface HouseholdSummaryResponse {
  run_id: string;
  households_tested: number;
  versions: HouseholdVersionSummary[];
}

export interface SuggestedPresetRevision {
  note: string;
  approval_text: string;
  rule: unknown;
}

export interface PresetExtrasResponse {
  case_id: string;
  disclosure: string;
  has_saved_older_results: boolean;
  older_engine_version: string | null;
  suggested_revision: SuggestedPresetRevision | null;
}

export interface UpstreamPackageOffer {
  name: string;
  version: string;
  license: string;
  source_archive_url: string;
}

export interface SourceOfferResponse {
  license: string;
  git_sha: string;
  repo_archive_url: string;
  dockerfile_url: string;
  requirements_lock_url: string;
  acknowledgments_url: string;
  upstream_packages: UpstreamPackageOffer[];
}

export interface ApiErrorBody {
  code: string;
  message: string;
  details: Record<string, unknown>;
}
