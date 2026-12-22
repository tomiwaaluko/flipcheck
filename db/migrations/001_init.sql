-- Flipcheck schema & atomic spend-cap reservation (WP14b frozen contract).
-- Target: PostgreSQL 15+ (Neon Free / local verification container).

CREATE TABLE IF NOT EXISTS runs (
    id UUID PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_hash CHAR(64) NOT NULL,
    case_id TEXT,
    status TEXT NOT NULL CHECK (
        status IN (
            'DRAFTING',
            'AWAITING_APPROVAL',
            'QUEUED_ENGINE',
            'RUNNING_ENGINE',
            'COMPLETE',
            'FAILED',
            'HALTED_SPEND_CAP'
        )
    ),
    rule_text TEXT NOT NULL,
    sources_json JSONB NOT NULL,
    sources_sha256 CHAR(64) NOT NULL,
    output_var_json JSONB NOT NULL,
    input_fields_json JSONB NOT NULL,
    jurisdiction TEXT NOT NULL,
    period TEXT NOT NULL,
    active_compilation_id UUID,
    approved_hash CHAR(64),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    total_cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (total_cost_usd >= 0),
    data_origin TEXT NOT NULL DEFAULT 'LIVE_ENGINE' CHECK (
        data_origin IN ('LIVE_ENGINE', 'SEEDED_HISTORICAL_CACHE', 'RECORDED_TRACE')
    ),
    preset_disclosure TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_runs_draft_lease
    ON runs (lease_expires_at)
    WHERE status = 'DRAFTING';

CREATE TABLE IF NOT EXISTS run_steps (
    id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    step_type TEXT NOT NULL CHECK (
        step_type IN (
            'INDEX_SENTENCES',
            'DRAFT_LLM',
            'CHECK_AST',
            'REVISION',
            'APPROVAL_GATE',
            'GENERATE_BOUNDARIES',
            'ENGINE_CHUNK',
            'COMPLETE',
            'ERROR'
        )
    ),
    status TEXT NOT NULL CHECK (
        status IN ('PENDING', 'RUNNING', 'COMPLETE', 'FAILED', 'SKIPPED')
    ),
    model_id TEXT,
    provider TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    latency_ms INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, step_index)
);

CREATE TABLE IF NOT EXISTS compilations (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    source_origin TEXT NOT NULL CHECK (source_origin IN ('LLM_DRAFT', 'HUMAN_REVISION')),
    clauses_json JSONB NOT NULL,
    rule_ast_json JSONB,
    unmapped_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    open_questions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    checker_valid BOOLEAN NOT NULL,
    checker_warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, revision)
);

CREATE TABLE IF NOT EXISTS approvals (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    compilation_id UUID NOT NULL REFERENCES compilations(id) ON DELETE CASCADE,
    approval_hash CHAR(64) NOT NULL,
    approved_clauses_json JSONB NOT NULL,
    question_answers_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    context_defaults_json JSONB NOT NULL,
    reviewer_label TEXT NOT NULL DEFAULT 'human_reviewer',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        jsonb_typeof(context_defaults_json) = 'object'
        AND context_defaults_json ? 'state_code'
        AND length(trim(context_defaults_json->>'state_code')) >= 2
    )
);

CREATE TABLE IF NOT EXISTS households (
    fingerprint CHAR(64) PRIMARY KEY,
    inputs_json JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS engine_jobs (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    approval_hash CHAR(64) NOT NULL,
    engine_version TEXT NOT NULL CHECK (engine_version IN ('2.239.23', '2.239.12')),
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'LEASED', 'COMPLETE', 'FAILED')),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    progress_done INTEGER NOT NULL DEFAULT 0 CHECK (progress_done >= 0),
    progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
    error_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, approval_hash, engine_version)
);

CREATE INDEX IF NOT EXISTS idx_engine_jobs_lease
    ON engine_jobs (status, lease_expires_at)
    WHERE status IN ('QUEUED', 'LEASED');

CREATE TABLE IF NOT EXISTS engine_results (
    engine_version TEXT NOT NULL CHECK (engine_version IN ('2.239.23', '2.239.12')),
    period TEXT NOT NULL,
    output_var_name TEXT NOT NULL,
    household_fingerprint CHAR(64) NOT NULL REFERENCES households(fingerprint) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN ('ok', 'rejected')),
    output_json JSONB,
    message TEXT NOT NULL DEFAULT '',
    data_origin TEXT NOT NULL CHECK (
        data_origin IN ('LIVE_ENGINE', 'SEEDED_HISTORICAL_CACHE', 'RECORDED_TRACE')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (engine_version, period, output_var_name, household_fingerprint)
);

CREATE TABLE IF NOT EXISTS findings (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    approval_hash CHAR(64) NOT NULL,
    pair_id TEXT NOT NULL,
    left_fingerprint CHAR(64) NOT NULL REFERENCES households(fingerprint) ON DELETE RESTRICT,
    right_fingerprint CHAR(64) NOT NULL REFERENCES households(fingerprint) ON DELETE RESTRICT,
    changed_field TEXT NOT NULL,
    expected_left JSONB,
    expected_right JSONB,
    engine_outputs_json JSONB NOT NULL,
    review_label TEXT NOT NULL CHECK (
        review_label IN ('NEEDS_REVIEW', 'KNOWN_HISTORICAL_FIX', 'MATCH')
    ),
    data_origin TEXT NOT NULL CHECK (
        data_origin IN ('LIVE_ENGINE', 'SEEDED_HISTORICAL_CACHE', 'RECORDED_TRACE')
    ),
    clause_quote TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS spend_ledger (
    id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    estimated_usd NUMERIC(10, 6) NOT NULL CHECK (estimated_usd >= 0),
    actual_usd NUMERIC(10, 6) CHECK (actual_usd IS NULL OR actual_usd >= 0),
    status TEXT NOT NULL CHECK (
        status IN ('RESERVED', 'SETTLED', 'RELEASED', 'UNKNOWN_TIMEOUT')
    ),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_spend_ledger_active_created
    ON spend_ledger (created_at)
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

CREATE INDEX IF NOT EXISTS idx_spend_ledger_active_run
    ON spend_ledger (run_id)
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

-- Atomic spend reservation across concurrent callers.
-- Uses pg_advisory_xact_lock(741901) and excludes RELEASED rows so released
-- reservations never cause a self-DoS, while counting UNKNOWN_TIMEOUT conservatively.
CREATE OR REPLACE FUNCTION reserve_spend(
    p_run_id UUID,
    p_provider TEXT,
    p_model_id TEXT,
    p_estimated_usd NUMERIC(10, 6),
    p_run_cap NUMERIC(10, 6),
    p_daily_cap NUMERIC(10, 6),
    p_global_cap NUMERIC(10, 6),
    p_ttl_seconds INTEGER DEFAULT 120
)
RETURNS TABLE (
    reservation_id BIGINT,
    rejection_reason TEXT,
    run_spent NUMERIC(10, 6),
    daily_spent NUMERIC(10, 6),
    global_spent NUMERIC(10, 6)
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_run_spent NUMERIC(10, 6);
    v_daily_spent NUMERIC(10, 6);
    v_global_spent NUMERIC(10, 6);
    v_id BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(741901);

    SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0)
    INTO v_run_spent
    FROM spend_ledger
    WHERE run_id = p_run_id
      AND status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

    SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0)
    INTO v_daily_spent
    FROM spend_ledger
    WHERE created_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
      AND status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

    SELECT COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0)
    INTO v_global_spent
    FROM spend_ledger
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

    IF v_run_spent + p_estimated_usd > p_run_cap THEN
        RETURN QUERY SELECT NULL::BIGINT, 'RUN_CAP_EXCEEDED', v_run_spent, v_daily_spent, v_global_spent;
        RETURN;
    END IF;

    IF v_daily_spent + p_estimated_usd > p_daily_cap THEN
        RETURN QUERY SELECT NULL::BIGINT, 'DAILY_CAP_EXCEEDED', v_run_spent, v_daily_spent, v_global_spent;
        RETURN;
    END IF;

    IF v_global_spent + p_estimated_usd > p_global_cap THEN
        RETURN QUERY SELECT NULL::BIGINT, 'GLOBAL_CAP_EXCEEDED', v_run_spent, v_daily_spent, v_global_spent;
        RETURN;
    END IF;

    INSERT INTO spend_ledger (
        run_id, provider, model_id, estimated_usd, status, expires_at
    )
    VALUES (
        p_run_id,
        p_provider,
        p_model_id,
        p_estimated_usd,
        'RESERVED',
        NOW() + make_interval(secs => p_ttl_seconds)
    )
    RETURNING id INTO v_id;

    RETURN QUERY SELECT
        v_id,
        NULL::TEXT,
        v_run_spent + p_estimated_usd,
        v_daily_spent + p_estimated_usd,
        v_global_spent + p_estimated_usd;
END;
$$;
