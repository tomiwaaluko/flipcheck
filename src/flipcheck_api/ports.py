"""Dependency ports and lazy runtime adapters for WP15 (core), WP17 (engine), and WP19 (presets)."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

from contracts.schemas import (
    ApprovalTarget,
    ClauseSpec,
    CompilationPayload,
    EngineJobRequest,
    EngineVariablesResponse,
    FindingRow,
    HouseholdInputRow,
    LIVE_ENGINE_VERSION,
    OpenQuestion,
    PresetResponse,
    RunCreateRequest,
    Scalar,
    SourceExcerpt,
    SourceOrigin,
    UnmappedSentence,
)


class HouseholdResultLike(Protocol):
    household_id: str
    value: Scalar
    error: str | None


class CorePort(Protocol):
    def compile_expression(
        self, rule: Any, input_fields: Any = None, output_type: Any = None
    ) -> Any: ...

    def build_compile_prompt(self, request: RunCreateRequest) -> tuple[str, str]: ...

    def check_compilation(
        self, payload: CompilationPayload, sources: list[SourceExcerpt]
    ) -> list[UnmappedSentence]: ...

    def validate_compilation(
        self,
        payload: CompilationPayload,
        sources: list[SourceExcerpt],
        input_fields: Any = None,
        output_type: Any = None,
    ) -> dict[str, Any]: ...

    def surface_open_questions(
        self,
        rule: Any,
        clauses: Sequence[ClauseSpec] | None = None,
        existing: Sequence[OpenQuestion] | None = None,
    ) -> list[OpenQuestion]: ...

    def generate_households(self, target: ApprovalTarget) -> list[HouseholdInputRow]: ...

    def build_findings(
        self,
        target: ApprovalTarget,
        households: list[HouseholdInputRow],
        engine_values: dict[str, Scalar],
    ) -> list[FindingRow]: ...


class EnginePort(Protocol):
    def warm(self) -> None: ...

    def evaluate_chunk(
        self, request: EngineJobRequest, households: Sequence[HouseholdInputRow]
    ) -> Sequence[HouseholdResultLike]: ...


class PresetPort(Protocol):
    def list_presets(self) -> list[PresetResponse]: ...

    def match_preset(self, request: RunCreateRequest, request_hash: str) -> PresetResponse | None: ...

    def get_recorded_compilation(self, case_id: str) -> CompilationPayload | None: ...

    def get_recorded_compilation_source_origin(self, case_id: str) -> SourceOrigin | None: ...


class EngineVariablesPort(Protocol):
    def get_engine_variables(self) -> EngineVariablesResponse: ...


class LazyCoreAdapter:
    """Default production adapter importing WP15's flipcheck_core lazily."""

    def compile_expression(
        self,
        rule: Any,
        input_fields: Any = None,
        output_type: Any = None,
    ) -> Any:
        from flipcheck_core.expr import compile_expression as _compile_expression

        return _compile_expression(rule, input_fields, output_type)

    def get_compile_error_type(self) -> type[Exception]:
        from flipcheck_core.expr import CompileError

        return CompileError

    def build_compile_prompt(self, request: RunCreateRequest) -> tuple[str, str]:
        from flipcheck_core.prompts import build_compile_prompt as _build_compile_prompt

        return _build_compile_prompt(request)

    def check_compilation(
        self, payload: CompilationPayload, sources: list[SourceExcerpt]
    ) -> list[UnmappedSentence]:
        from flipcheck_core.checker import check_compilation as _check_compilation

        return _check_compilation(payload, sources)

    def validate_compilation(
        self,
        payload: CompilationPayload,
        sources: list[SourceExcerpt],
        input_fields: Any = None,
        output_type: Any = None,
    ) -> dict[str, Any]:
        from flipcheck_core.checker import validate_compilation as _validate_compilation

        return _validate_compilation(payload, sources, input_fields, output_type)

    def surface_open_questions(
        self,
        rule: Any,
        clauses: Sequence[ClauseSpec] | None = None,
        existing: Sequence[OpenQuestion] | None = None,
    ) -> list[OpenQuestion]:
        from flipcheck_core.boundary import surface_open_questions as _surface_open_questions

        return _surface_open_questions(rule, clauses=clauses, existing=existing)

    def generate_households(self, target: ApprovalTarget, *, is_preset: bool = False) -> list[HouseholdInputRow]:
        from flipcheck_core.boundary import generate_households as _generate_households

        sig = inspect.signature(_generate_households)
        if "is_preset" in sig.parameters:
            return _generate_households(target, is_preset=is_preset)
        return _generate_households(target)

    def build_findings(
        self,
        target: ApprovalTarget,
        households: list[HouseholdInputRow],
        engine_values: dict[str, Scalar],
        *,
        historical_values: dict[str, Scalar] | None = None,
        preset_disclosure: str | None = None,
        data_origin: Any = None,
    ) -> list[FindingRow]:
        from flipcheck_core.scorer import build_findings as _build_findings

        sig = inspect.signature(_build_findings)
        kwargs: dict[str, Any] = {}
        if "historical_values" in sig.parameters and historical_values is not None:
            kwargs["historical_values"] = historical_values
        if "preset_disclosure" in sig.parameters and preset_disclosure is not None:
            kwargs["preset_disclosure"] = preset_disclosure
        if "data_origin" in sig.parameters and data_origin is not None:
            kwargs["data_origin"] = data_origin
        return _build_findings(target, households, engine_values, **kwargs)


class LazyEngineAdapter:
    """Default production adapter importing WP17's flipcheck_engine.runner lazily."""

    def warm(self) -> None:
        from flipcheck_engine.runner import warm as _warm

        _warm(exit_on_rss_exceeded=False)

    def evaluate_chunk(
        self, request: EngineJobRequest, households: Sequence[HouseholdInputRow]
    ) -> Sequence[HouseholdResultLike]:
        from flipcheck_engine.runner import evaluate_chunk as _evaluate_chunk

        return _evaluate_chunk(request, households, exit_on_timeout=False, exit_on_rss_exceeded=False)


class OptionalPresetAdapter:
    """Loads presets dynamically from flipcheck_api.presets when WP19 is installed."""

    def list_presets(self) -> list[PresetResponse]:
        try:
            from flipcheck_api import presets as _presets  # type: ignore[attr-defined]
        except ImportError:
            return []
        if hasattr(_presets, "list_presets"):
            return list(_presets.list_presets())
        return []

    def match_preset(self, request: RunCreateRequest, request_hash: str) -> PresetResponse | None:
        from contracts.schemas import compute_request_hash

        normalized_hash = compute_request_hash(request.model_copy(update={"use_cached_preset": False}))
        for preset in self.list_presets():
            preset_hash = compute_request_hash(preset.request.model_copy(update={"use_cached_preset": False}))
            if preset.case_id == request.case_id and preset_hash == normalized_hash:
                return preset
        return None

    def get_preset_document(self, case_id: str) -> Any | None:
        try:
            from flipcheck_api import presets as _presets  # type: ignore[attr-defined]
        except ImportError:
            return None
        if hasattr(_presets, "get_preset_document"):
            return _presets.get_preset_document(case_id)
        return None

    def get_recorded_compilation(self, case_id: str) -> CompilationPayload | None:
        try:
            from flipcheck_api import presets as _presets  # type: ignore[attr-defined]
        except ImportError:
            return None
        if hasattr(_presets, "get_recorded_compilation"):
            return _presets.get_recorded_compilation(case_id)
        return None

    def get_recorded_compilation_source_origin(self, case_id: str) -> SourceOrigin | None:
        try:
            from flipcheck_api import presets as _presets  # type: ignore[attr-defined]
        except ImportError:
            return None
        if hasattr(_presets, "get_recorded_compilation_source_origin"):
            return _presets.get_recorded_compilation_source_origin(case_id)
        return None


class DefaultEngineVariablesAdapter:
    """Loads supported variables from the warm flipcheck_engine runner."""

    def get_engine_variables(self) -> EngineVariablesResponse:
        try:
            from flipcheck_engine import runner as _runner
        except ImportError:
            return EngineVariablesResponse(
                engine_version=LIVE_ENGINE_VERSION,
                output_variables=[],
                input_fields=[],
            )
        if hasattr(_runner, "get_engine_variables"):
            sig = inspect.signature(_runner.get_engine_variables)
            if "wait_for_lock" in sig.parameters:
                return _runner.get_engine_variables(wait_for_lock=False)
            return _runner.get_engine_variables()
        return EngineVariablesResponse(
            engine_version=LIVE_ENGINE_VERSION,
            output_variables=[],
            input_fields=[],
        )


def is_compile_error(exc: Exception, core: Any) -> bool:
    """Check whether exc is flipcheck_core.expr.CompileError (or ValueError fallback)."""
    getter = getattr(core, "get_compile_error_type", None)
    if callable(getter):
        try:
            err_cls = getter()
            if isinstance(exc, err_cls):
                return True
        except ImportError:
            pass
    try:
        from flipcheck_core.expr import CompileError

        if isinstance(exc, CompileError):
            return True
    except ImportError:
        pass
    return exc.__class__.__name__ == "CompileError"


def invoke_compile_expression(core: Any, rule: Any, target_or_req: Any = None) -> Any:
    """Invoke core.compile_expression(rule) (or 3-arg variant with field/output metadata)."""
    fn = core.compile_expression
    sig = inspect.signature(fn)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 3 and target_or_req is not None:
        return fn(rule, target_or_req.input_fields, target_or_req.output_variable.type)
    return fn(rule)


def invoke_generate_households(core: Any, target: ApprovalTarget, *, is_preset: bool = False) -> list[HouseholdInputRow]:
    fn = core.generate_households
    sig = inspect.signature(fn)
    if "is_preset" in sig.parameters:
        return list(fn(target, is_preset=is_preset))
    return list(fn(target))


def invoke_build_findings(
    core: Any,
    target: ApprovalTarget,
    households: list[HouseholdInputRow],
    engine_values: dict[str, Scalar],
    *,
    historical_values: dict[str, Scalar] | None = None,
    preset_disclosure: str | None = None,
    data_origin: Any = None,
) -> list[FindingRow]:
    fn = core.build_findings
    sig = inspect.signature(fn)
    kwargs: dict[str, Any] = {}
    if "historical_values" in sig.parameters and historical_values is not None:
        kwargs["historical_values"] = historical_values
    if "preset_disclosure" in sig.parameters and preset_disclosure is not None:
        kwargs["preset_disclosure"] = preset_disclosure
    if "data_origin" in sig.parameters and data_origin is not None:
        kwargs["data_origin"] = data_origin
    return list(fn(target, households, engine_values, **kwargs))


@dataclass(frozen=True)
class ModelCompileOutcome:
    payload: CompilationPayload
    provider: str
    model_id: str
    input_tokens: int
    output_tokens: int
    cost_usd: Any
    latency_ms: int
    fallback_used: bool
