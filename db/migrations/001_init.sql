-- Flipcheck schema & atomic spend-cap reservation (WP14b frozen contract).
-- Target: PostgreSQL 15+ (Neon Free / local verification container).

CREATE TABLE IF NOT EXISTS runs (
    id UUID PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_hash CHAR(64) NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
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
    output_var_json JSONB NOT NULL,
    input_fields_json JSONB NOT NULL,
    jurisdiction TEXT NOT NULL CHECK (jurisdiction ~ '^[A-Z]{2}$'),
    period TEXT NOT NULL CHECK (period ~ '^(19|20)[0-9]{2}(-(0[1-9]|1[0-2]))?$'),
    active_compilation_id UUID,
    approved_hash CHAR(64) CHECK (approved_hash IS NULL OR approved_hash ~ '^[0-9a-f]{64}$'),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 3),
    total_cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (total_cost_usd >= 0 AND total_cost_usd < 'NaN'),
    data_origin TEXT NOT NULL DEFAULT 'LIVE_ENGINE' CHECK (
        data_origin IN ('LIVE_ENGINE', 'SEEDED_HISTORICAL_CACHE', 'RECORDED_TRACE')
    ),
    preset_disclosure TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (status <> 'DRAFTING' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)),
    CHECK (
        status NOT IN ('QUEUED_ENGINE', 'RUNNING_ENGINE', 'COMPLETE')
        OR (approved_hash IS NOT NULL AND active_compilation_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_runs_draft_lease
    ON runs (lease_expires_at)
    WHERE status = 'DRAFTING';

-- Append-only: a status change is a new row with the next step_index, so an event
-- stream resumed from Last-Event-ID never skips one.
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
    cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0 AND cost_usd < 'NaN'),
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
    abstain BOOLEAN NOT NULL DEFAULT FALSE,
    abstain_reason TEXT NOT NULL DEFAULT '',
    clauses_json JSONB NOT NULL,
    rule_ast_json JSONB,
    unmapped_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    open_questions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes TEXT NOT NULL DEFAULT '',
    checker_valid BOOLEAN NOT NULL,
    checker_warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, revision),
    UNIQUE (run_id, id)
);

ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_active_compilation_fk;
ALTER TABLE runs ADD CONSTRAINT runs_active_compilation_fk
    FOREIGN KEY (id, active_compilation_id) REFERENCES compilations (run_id, id);

CREATE TABLE IF NOT EXISTS approvals (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    compilation_id UUID NOT NULL,
    approval_hash CHAR(64) NOT NULL CHECK (approval_hash ~ '^[0-9a-f]{64}$'),
    context_defaults_json JSONB NOT NULL,
    reviewer_label TEXT NOT NULL DEFAULT 'human_reviewer',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, approval_hash),
    FOREIGN KEY (run_id, compilation_id) REFERENCES compilations (run_id, id) ON DELETE CASCADE,
    CHECK (COALESCE(
        jsonb_typeof(context_defaults_json->'state_code') = 'string'
        AND context_defaults_json->>'state_code' ~ '^[A-Z]{2}$',
        FALSE
    ))
);

ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_approved_fk;
ALTER TABLE runs ADD CONSTRAINT runs_approved_fk
    FOREIGN KEY (id, approved_hash) REFERENCES approvals (run_id, approval_hash);

-- What a person approves never changes in place: an edit is a new compilation,
-- and switching to it must clear the approval. Direct deletes on compilations,
-- approvals, or run_steps are refused; deleting an unspent run still cascades.
CREATE OR REPLACE FUNCTION reject_update() RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is immutable', TG_ARGV[0];
END;
$$;

CREATE OR REPLACE FUNCTION reject_child_delete() RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM runs WHERE id = OLD.run_id) THEN
        RAISE EXCEPTION '% cannot be deleted', TG_ARGV[0];
    END IF;
    RETURN OLD;
END;
$$;

CREATE OR REPLACE TRIGGER run_steps_append_only_update
    BEFORE UPDATE ON run_steps
    FOR EACH ROW EXECUTE FUNCTION reject_update('run_steps');

CREATE OR REPLACE TRIGGER run_steps_append_only_delete
    BEFORE DELETE ON run_steps
    FOR EACH ROW EXECUTE FUNCTION reject_child_delete('run_steps');

CREATE OR REPLACE TRIGGER compilations_immutable
    BEFORE UPDATE ON compilations
    FOR EACH ROW EXECUTE FUNCTION reject_update('a compilation');

CREATE OR REPLACE TRIGGER compilations_no_delete
    BEFORE DELETE ON compilations
    FOR EACH ROW EXECUTE FUNCTION reject_child_delete('a compilation');

CREATE OR REPLACE TRIGGER approvals_immutable
    BEFORE UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION reject_update('an approval');

CREATE OR REPLACE TRIGGER approvals_no_delete
    BEFORE DELETE ON approvals
    FOR EACH ROW EXECUTE FUNCTION reject_child_delete('an approval');

CREATE OR REPLACE TRIGGER runs_target_immutable
    BEFORE UPDATE ON runs
    FOR EACH ROW
    WHEN (
        (
            NEW.idempotency_key,
            NEW.request_hash,
            NEW.case_id,
            NEW.data_origin,
            NEW.preset_disclosure,
            NEW.rule_text,
            NEW.sources_json,
            NEW.output_var_json,
            NEW.input_fields_json,
            NEW.jurisdiction,
            NEW.period
        )
        IS DISTINCT FROM
        (
            OLD.idempotency_key,
            OLD.request_hash,
            OLD.case_id,
            OLD.data_origin,
            OLD.preset_disclosure,
            OLD.rule_text,
            OLD.sources_json,
            OLD.output_var_json,
            OLD.input_fields_json,
            OLD.jurisdiction,
            OLD.period
        )
    )
    EXECUTE FUNCTION reject_update('the evaluation target of a run');

CREATE OR REPLACE TRIGGER runs_approved_compilation_immutable
    BEFORE UPDATE ON runs
    FOR EACH ROW
    WHEN (
        (
            OLD.approved_hash IS NOT NULL
            AND NEW.approved_hash IS NOT NULL
            AND NEW.active_compilation_id IS DISTINCT FROM OLD.active_compilation_id
        )
        OR (
            OLD.status IN ('QUEUED_ENGINE', 'RUNNING_ENGINE', 'COMPLETE')
            AND (
                NEW.approved_hash IS DISTINCT FROM OLD.approved_hash
                OR NEW.active_compilation_id IS DISTINCT FROM OLD.active_compilation_id
                OR (OLD.status = 'COMPLETE' AND NEW.status IS DISTINCT FROM OLD.status)
            )
        )
    )
    EXECUTE FUNCTION reject_update('the active compilation of an approved, executing, or completed run');

-- fingerprint is contracts.schemas.compute_household_fingerprint, which covers the
-- declared entity of each input as well as its value.
CREATE TABLE IF NOT EXISTS households (
    fingerprint CHAR(64) PRIMARY KEY,
    inputs_json JSONB NOT NULL
);

-- Claiming a job adds 1 to attempt and sets the lease. The limit is MAX_ATTEMPTS, so
-- a job that keeps killing its worker cannot be claimed forever. A worker writes only
-- WHERE lease_owner and attempt still match its claim. Retrying after FAILED updates
-- the same row to QUEUED with attempt = 0.
CREATE TABLE IF NOT EXISTS engine_jobs (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    approval_hash CHAR(64) NOT NULL CHECK (approval_hash ~ '^[0-9a-f]{64}$'),
    engine_version TEXT NOT NULL CHECK (engine_version IN ('2.239.23')),
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'LEASED', 'COMPLETE', 'FAILED')),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 3),
    progress_done INTEGER NOT NULL DEFAULT 0 CHECK (progress_done >= 0),
    progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
    error_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, approval_hash, engine_version),
    FOREIGN KEY (run_id, approval_hash) REFERENCES approvals (run_id, approval_hash) ON DELETE CASCADE,
    CHECK (progress_done <= progress_total),
    CHECK (status <> 'LEASED' OR (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_engine_jobs_lease
    ON engine_jobs (status, lease_expires_at)
    WHERE status IN ('QUEUED', 'LEASED');

-- Shared across runs, so it holds only successful results. A rejected household is
-- recorded in the ENGINE_CHUNK step of its own run and evaluated again next time.
CREATE TABLE IF NOT EXISTS engine_results (
    engine_version TEXT NOT NULL CHECK (engine_version IN ('2.239.23', '2.239.12')),
    period TEXT NOT NULL,
    output_var_name TEXT NOT NULL,
    household_fingerprint CHAR(64) NOT NULL REFERENCES households(fingerprint) ON DELETE RESTRICT,
    output_json JSONB NOT NULL CHECK (output_json <> 'null'::jsonb),
    data_origin TEXT NOT NULL CHECK (
        data_origin IN ('LIVE_ENGINE', 'SEEDED_HISTORICAL_CACHE', 'RECORDED_TRACE')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (engine_version, period, output_var_name, household_fingerprint),
    CHECK (engine_version = '2.239.23' OR data_origin <> 'LIVE_ENGINE')
);

CREATE TABLE IF NOT EXISTS findings (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    approval_hash CHAR(64) NOT NULL CHECK (approval_hash ~ '^[0-9a-f]{64}$'),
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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, approval_hash, pair_id),
    FOREIGN KEY (run_id, approval_hash) REFERENCES approvals (run_id, approval_hash) ON DELETE CASCADE
);

CREATE OR REPLACE FUNCTION guard_complete_run_child_write() RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    child_run_id UUID;
    run_status TEXT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        child_run_id := NEW.run_id;
    ELSE
        child_run_id := OLD.run_id;
    END IF;

    SELECT status INTO run_status FROM runs WHERE id = child_run_id;
    IF run_status = 'COMPLETE' THEN
        RAISE EXCEPTION '% of a COMPLETE run is immutable', TG_ARGV[0];
    END IF;

    IF TG_OP = 'UPDATE' AND NEW.run_id IS DISTINCT FROM OLD.run_id THEN
        SELECT status INTO run_status FROM runs WHERE id = NEW.run_id;
        IF run_status = 'COMPLETE' THEN
            RAISE EXCEPTION '% of a COMPLETE run is immutable', TG_ARGV[0];
        END IF;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER findings_complete_run_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON findings
    FOR EACH ROW EXECUTE FUNCTION guard_complete_run_child_write('findings');

CREATE OR REPLACE TRIGGER engine_jobs_complete_run_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON engine_jobs
    FOR EACH ROW EXECUTE FUNCTION guard_complete_run_child_write('engine_jobs');

CREATE TABLE IF NOT EXISTS spend_ledger (
    id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES runs(id) ON DELETE RESTRICT,
    provider TEXT NOT NULL CHECK (regexp_replace(provider, '^\s+|\s+$', '', 'g') <> ''),
    model_id TEXT NOT NULL CHECK (regexp_replace(model_id, '^\s+|\s+$', '', 'g') <> ''),
    estimated_usd NUMERIC(10, 6) NOT NULL CHECK (estimated_usd >= 0 AND estimated_usd < 'NaN'),
    actual_usd NUMERIC(10, 6) CHECK (actual_usd >= 0 AND actual_usd < 'NaN'),
    status TEXT NOT NULL CHECK (
        status IN ('RESERVED', 'SETTLED', 'RELEASED', 'UNKNOWN_TIMEOUT')
    ),
    expires_at TIMESTAMPTZ NOT NULL,
    settled_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (status = 'SETTLED' AND actual_usd IS NOT NULL AND settled_at IS NOT NULL)
        OR (status <> 'SETTLED' AND actual_usd IS NULL AND settled_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_spend_ledger_active_created
    ON spend_ledger (created_at)
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

CREATE INDEX IF NOT EXISTS idx_spend_ledger_active_run
    ON spend_ledger (run_id)
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

-- Recorded spend cannot be erased. The only changes allowed are
--   RESERVED -> SETTLED | RELEASED | UNKNOWN_TIMEOUT
--   UNKNOWN_TIMEOUT -> SETTLED (an operator enters the amount the provider billed)
CREATE OR REPLACE FUNCTION guard_spend_ledger() RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'spend_ledger rows cannot be deleted';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status = 'SETTLED' THEN
            NEW.settled_at := COALESCE(NEW.settled_at, NOW());
        END IF;
        RETURN NEW;
    END IF;
    IF (NEW.id, NEW.run_id, NEW.provider, NEW.model_id, NEW.estimated_usd, NEW.expires_at, NEW.created_at)
        IS DISTINCT FROM
        (OLD.id, OLD.run_id, OLD.provider, OLD.model_id, OLD.estimated_usd, OLD.expires_at, OLD.created_at)
        OR NOT (
            (OLD.status = 'RESERVED' AND NEW.status IN ('SETTLED', 'RELEASED', 'UNKNOWN_TIMEOUT'))
            OR (OLD.status = 'UNKNOWN_TIMEOUT' AND NEW.status = 'SETTLED')
        )
    THEN
        RAISE EXCEPTION 'spend_ledger change % -> % is not allowed', OLD.status, NEW.status;
    END IF;
    IF NEW.status = 'SETTLED' THEN
        NEW.settled_at := NOW();
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER spend_ledger_insert_defaults
    BEFORE INSERT ON spend_ledger
    FOR EACH ROW EXECUTE FUNCTION guard_spend_ledger();

CREATE OR REPLACE TRIGGER spend_ledger_guard
    BEFORE UPDATE OR DELETE ON spend_ledger
    FOR EACH ROW EXECUTE FUNCTION guard_spend_ledger();

-- Atomic spend reservation across concurrent callers.
-- Uses pg_advisory_xact_lock(741901) and excludes RELEASED rows so released
-- reservations never cause a self-DoS, while counting UNKNOWN_TIMEOUT conservatively.
--
-- Caller rules:
--   * Use READ COMMITTED. A stricter level reads a snapshot taken before the lock
--     wait and would miss other callers' reservations, so it is refused.
--   * Commit before calling the provider. A rollback loses the reservation, and an
--     open transaction blocks every other caller.
--
-- A caller may lower the caps but never raise them above the policy values.
-- ESTIMATE_OVERRUN means this model was billed above its estimate today, so its price
-- table is wrong. It is refused until the next UTC day; other models still work.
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
    v_overrun BOOLEAN;
    v_today TIMESTAMPTZ := date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
    v_id BIGINT;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'reserve_spend requires READ COMMITTED';
    END IF;

    -- NaN sorts above every number, so these ranges exclude it. COALESCE excludes NULL.
    IF NOT COALESCE(
        regexp_replace(p_provider, '^\s+|\s+$', '', 'g') <> ''
        AND regexp_replace(p_model_id, '^\s+|\s+$', '', 'g') <> ''
        AND p_ttl_seconds BETWEEN 1 AND 3600
        AND p_estimated_usd >= 0.000001 AND p_estimated_usd < 'NaN'
        AND p_run_cap BETWEEN 0 AND 0.25
        AND p_daily_cap BETWEEN 0 AND 1.50
        AND p_global_cap BETWEEN 0 AND 10.00,
        FALSE
    ) THEN
        RAISE EXCEPTION 'invalid spend estimate or cap';
    END IF;

    PERFORM pg_advisory_xact_lock(741901);

    -- One statement, so every total comes from the same snapshot. A call still in
    -- flight at midnight UTC counts toward the new day until it is settled.
    SELECT
        COALESCE(SUM(COALESCE(actual_usd, estimated_usd)) FILTER (WHERE run_id = p_run_id), 0),
        COALESCE(SUM(COALESCE(actual_usd, estimated_usd))
            FILTER (WHERE created_at >= v_today OR status = 'RESERVED'), 0),
        COALESCE(SUM(COALESCE(actual_usd, estimated_usd)), 0),
        COALESCE(BOOL_OR(actual_usd > estimated_usd)
            FILTER (
                WHERE (created_at >= v_today OR settled_at >= v_today)
                  AND lower(regexp_replace(provider, '^\s+|\s+$', '', 'g')) = lower(regexp_replace(p_provider, '^\s+|\s+$', '', 'g'))
                  AND lower(regexp_replace(model_id, '^\s+|\s+$', '', 'g')) = lower(regexp_replace(p_model_id, '^\s+|\s+$', '', 'g'))
            ), FALSE)
    INTO v_run_spent, v_daily_spent, v_global_spent, v_overrun
    FROM spend_ledger
    WHERE status IN ('RESERVED', 'SETTLED', 'UNKNOWN_TIMEOUT');

    IF v_overrun THEN
        RETURN QUERY SELECT NULL::BIGINT, 'ESTIMATE_OVERRUN', v_run_spent, v_daily_spent, v_global_spent;
        RETURN;
    END IF;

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
        regexp_replace(p_provider, '^\s+|\s+$', '', 'g'),
        regexp_replace(p_model_id, '^\s+|\s+$', '', 'g'),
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
