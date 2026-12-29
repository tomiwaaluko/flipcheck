"""Warm in-process policyengine-us==2.239.23 simulation runner.

Concurrency, memory, and timeout model:
1. A single module-level ``threading.Lock`` (``_ENGINE_LOCK``) serializes all
   engine initialization and ``Simulation`` execution inside the ``--workers 1``
   backend process.
2. ``warm()`` imports ``policyengine_us`` once, initializes the shared
   ``CountryTaxBenefitSystem`` (and caches its variable definitions), and runs
   a minimal warm-up check so requests avoid cold import latency.
3. Because a Python thread running inside C/NumPy/OpenFisca cannot be safely
   killed via ``threading``, ``evaluate_chunk()`` enforces
   ``ENGINE_CHUNK_TIMEOUT_SECONDS`` using two layers:
   - Cooperative deadline checks before every ``same_fields`` vectorized
     sub-chunk and every fallback individual household evaluation (stopping
     via ``stop_event`` cleanly at sub-chunk boundaries).
   - A daemon worker thread awaited via ``done_event.wait(timeout=remaining)``.
     If a single ``Simulation.calculate()`` call wedges past the chunk
     deadline, ``evaluate_chunk()`` wakes up on time, keeps ``_ENGINE_LOCK``
     held, marks ``_ENGINE_TAINTED = True`` so no concurrent work touches the
     engine, schedules process exit when ``FLIPCHECK_EXIT_ON_TIMEOUT`` is
     enabled (letting the container supervisor restart and the Postgres lease
     reaper reclaim the job within ``LEASE_TTL_SECONDS``), and raises
     ``EngineTimeoutError``.
4. An RSS watchdog checks resident set size against ``1.4 GB``
   (``DEFAULT_RSS_LIMIT_BYTES = 1_400_000_000``) after ``gc.collect()`` and
   triggers graceful shutdown (``SIGTERM``) if exceeded.
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as _datetime
import enum
import gc
import importlib.metadata
import io
import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from contracts.schemas import (
    ENGINE_CHUNK_SIZE,
    ENGINE_CHUNK_TIMEOUT_SECONDS,
    LIVE_ENGINE_VERSION,
    EngineJobRequest,
    EngineVariablesResponse,
    HouseholdInputRow,
    InputFieldSpec,
    OutputVariableSpec,
    OutputVarType,
    Scalar,
)
from flipcheck_engine.batching import (
    build_multi_situation,
    build_situation,
    definition_period_for,
    group_indexed_by_same_fields,
    jsonable,
    normalize_entity_plural,
    period_for_definition,
    scalar_output,
    variable_entity_plural,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_RSS_LIMIT_BYTES = 1_400_000_000

_ENGINE_LOCK = threading.Lock()
_SIMULATION_CLS: Any = None
_WARM_SYSTEM: Any = None
_VARIABLE_DEFINITIONS: dict[str, Any] = {}
_ENGINE_VARIABLES_CACHE: EngineVariablesResponse | None = None
_ENGINE_TAINTED = False


@dataclass(frozen=True, slots=True)
class HouseholdResult:
    """Single household evaluation result returned by ``evaluate_chunk``."""

    household_id: str
    value: Scalar
    error: str | None = None


class EngineTimeoutError(TimeoutError):
    """Raised when chunk evaluation exceeds ``ENGINE_CHUNK_TIMEOUT_SECONDS``."""

    def __init__(
        self,
        message: str,
        partial_results: tuple[HouseholdResult, ...] = (),
        *,
        restart_required: bool = False,
    ) -> None:
        super().__init__(message)
        self.partial_results = partial_results
        self.restart_required = restart_required


class EngineUnavailableError(RuntimeError):
    """Raised when engine metadata cannot be read without waiting for warm-up."""


class EngineMemoryError(MemoryError):
    """Raised when process RSS exceeds the 1.4 GB safety watchdog before a chunk."""


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _log_event(level: int, event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    LOGGER.log(level, json.dumps(payload, sort_keys=True, default=str))


def get_rss_bytes() -> int:
    """Return current process resident set size (RSS) in bytes."""

    statm_path = "/proc/self/statm"
    if os.path.exists(statm_path):
        try:
            with open(statm_path, encoding="ascii") as handle:
                parts = handle.read().split()
            if len(parts) >= 2:
                return int(parts[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError):
            pass

    if sys.platform == "win32":
        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        k32_get_pmi = getattr(kernel32, "K32GetProcessMemoryInfo", None)
        if k32_get_pmi is None:
            k32_get_pmi = ctypes.windll.psapi.GetProcessMemoryInfo  # type: ignore[attr-defined]
        k32_get_pmi.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        k32_get_pmi.restype = ctypes.c_int
        process_handle = kernel32.GetCurrentProcess()
        if k32_get_pmi(process_handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0

    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(usage if sys.platform == "darwin" else usage * 1024)


def _trigger_graceful_restart(*, force_exit_delay: float = 10.0) -> None:
    """Ask the single-worker process to exit cleanly so the supervisor restarts it."""

    pid = os.getpid()
    if hasattr(signal, "SIGTERM") and sys.platform != "win32":
        def _escalate() -> None:
            os._exit(143)

        timer = threading.Timer(force_exit_delay, _escalate)
        timer.daemon = True
        timer.start()
        os.kill(pid, signal.SIGTERM)
        return
    os._exit(1)


def completion_grace_seconds(timeout_seconds: float) -> float:
    return min(5.0, max(0.5, float(timeout_seconds) * 0.05))


def _resolve_rss_limit(max_rss_bytes: int | None) -> int:
    if max_rss_bytes is not None:
        return max_rss_bytes
    raw = os.environ.get("FLIPCHECK_MAX_RSS_BYTES")
    if raw:
        return int(raw)
    return DEFAULT_RSS_LIMIT_BYTES


def check_rss_watchdog(
    max_rss_bytes: int | None = None,
    *,
    collect_garbage: bool = True,
    exit_on_exceeded: bool | None = None,
    raise_on_exceeded: bool = False,
    on_exceeded: Callable[[int, int], None] | None = None,
) -> int:
    """Measure current RSS and trigger graceful restart if above ``max_rss_bytes``."""

    limit = _resolve_rss_limit(max_rss_bytes)
    rss = get_rss_bytes()
    if rss > limit and collect_garbage:
        gc.collect()
        rss = get_rss_bytes()

    if rss > limit:
        rss_mb = round(rss / 1_000_000, 2)
        limit_mb = round(limit / 1_000_000, 2)
        _log_event(
            logging.ERROR,
            "rss_watchdog_exceeded",
            rss_bytes=rss,
            rss_mb=rss_mb,
            limit_bytes=limit,
            limit_mb=limit_mb,
        )
        should_exit = _env_flag("FLIPCHECK_EXIT_ON_RSS", True) if exit_on_exceeded is None else exit_on_exceeded
        if on_exceeded is not None:
            on_exceeded(rss, limit)
        elif should_exit:
            _trigger_graceful_restart()
        if raise_on_exceeded:
            raise EngineMemoryError(f"process RSS {rss_mb} MB exceeds watchdog limit {limit_mb} MB")
    return rss


def _verify_installed_engine_version() -> str | None:
    try:
        installed = importlib.metadata.version("policyengine-us")
    except importlib.metadata.PackageNotFoundError:
        return None
    if installed != LIVE_ENGINE_VERSION:
        raise RuntimeError(
            f"installed policyengine-us=={installed} does not match required {LIVE_ENGINE_VERSION}"
        )
    return installed


def _ensure_warm_locked() -> tuple[Any, dict[str, Any]]:
    global _SIMULATION_CLS, _WARM_SYSTEM, _VARIABLE_DEFINITIONS

    if _SIMULATION_CLS is not None and _WARM_SYSTEM is not None:
        return _SIMULATION_CLS, _VARIABLE_DEFINITIONS

    started = time.monotonic()
    installed_version = _verify_installed_engine_version()
    with contextlib.redirect_stdout(io.StringIO()):
        from policyengine_us import CountryTaxBenefitSystem, Simulation

        system = getattr(Simulation, "default_tax_benefit_system_instance", None)
        if system is None:
            system = CountryTaxBenefitSystem()
            try:
                Simulation.default_tax_benefit_system_instance = system
            except Exception:
                pass

    _SIMULATION_CLS = Simulation
    _WARM_SYSTEM = system
    _VARIABLE_DEFINITIONS = dict(getattr(system, "variables", {}) or {})
    latency_ms = int((time.monotonic() - started) * 1000)
    rss_bytes = get_rss_bytes()
    _log_event(
        logging.INFO,
        "engine_warm",
        engine_version=installed_version or LIVE_ENGINE_VERSION,
        latency_ms=latency_ms,
        rss_mb=round(rss_bytes / 1_000_000, 2),
        variable_count=len(_VARIABLE_DEFINITIONS),
    )
    return _SIMULATION_CLS, _VARIABLE_DEFINITIONS


def _validate_request_entities(request: EngineJobRequest, variable_definitions: dict[str, Any]) -> None:
    """Defense-in-depth check that declared entities match engine metadata (H5)."""

    if not variable_definitions:
        return
    out_name = request.output_variable.name
    actual_out_entity = variable_entity_plural(variable_definitions, out_name)
    if actual_out_entity is not None:
        declared_out_entity = normalize_entity_plural(request.output_variable.entity)
        if actual_out_entity != declared_out_entity:
            raise ValueError(
                f"output_variable {out_name!r} has engine entity {actual_out_entity!r}, "
                f"got {declared_out_entity!r}"
            )

    for field in request.input_fields:
        actual_entity = variable_entity_plural(variable_definitions, field.name)
        if actual_entity is not None:
            declared_entity = normalize_entity_plural(field.entity)
            if actual_entity != declared_entity:
                raise ValueError(
                    f"input_field {field.name!r} has engine entity {actual_entity!r}, "
                    f"got {declared_entity!r}"
                )


def _evaluate_individual(
    simulation_cls: Any,
    request: EngineJobRequest,
    variable_definitions: dict[str, Any],
    output_period: str,
    row: HouseholdInputRow,
) -> HouseholdResult:
    simulation = None
    try:
        situation = build_situation(
            request.period,
            request.input_fields,
            row.inputs,
            variable_definitions,
        )
        simulation = simulation_cls(
            situation=situation,
            default_input_period=request.period,
            default_calculation_period=request.period,
        )
        raw_output = simulation.calculate(request.output_variable.name, output_period)
        return HouseholdResult(household_id=row.id, value=scalar_output(raw_output), error=None)
    except Exception as exc:
        return HouseholdResult(household_id=row.id, value=None, error=str(exc)[:2000])
    finally:
        del simulation


def _evaluate_subchunk_vectorized(
    simulation_cls: Any,
    request: EngineJobRequest,
    variable_definitions: dict[str, Any],
    output_period: str,
    subchunk: Sequence[tuple[int, HouseholdInputRow]],
) -> list[tuple[int, HouseholdResult]]:
    rows = [row for _, row in subchunk]
    simulation = None
    try:
        situation = build_multi_situation(
            request.period,
            request.input_fields,
            rows,
            variable_definitions,
        )
        simulation = simulation_cls(
            situation=situation,
            default_input_period=request.period,
            default_calculation_period=request.period,
        )
        decoded = jsonable(simulation.calculate(request.output_variable.name, output_period))
        values = decoded if isinstance(decoded, list) else [decoded]
        if len(values) != len(rows):
            raise ValueError(
                f"batched output length {len(values)} does not match household count {len(rows)}"
            )
        return [
            (index, HouseholdResult(household_id=row.id, value=scalar_output(value), error=None))
            for (index, row), value in zip(subchunk, values)
        ]
    finally:
        del simulation


def _map_variable_type(value_type: Any) -> str | None:
    if value_type is bool:
        return "bool"
    if value_type is int:
        return "int"
    if value_type is float:
        return "float"
    if isinstance(value_type, type) and issubclass(value_type, enum.Enum):
        return "enum"
    if value_type is _datetime.date:
        return "date"
    if value_type is str:
        return "string"
    return None


def _map_variable_unit(name: str, var_type: str, raw_unit: Any, definition_period: Any) -> str:
    unit_text = str(raw_unit).strip() if raw_unit is not None else ""
    period_text = str(definition_period or "").strip().lower()
    if unit_text == "currency-USD":
        if period_text == "month":
            return "USD/month"
        if period_text == "year":
            return "USD/year"
        if period_text == "eternity" or not period_text:
            return "USD"
        return f"USD/{period_text}"
    if unit_text == "hour":
        return "hours/week" if "week" in name else "hours"
    if not unit_text or unit_text in {"None", "/1", "\x01"}:
        if name == "age":
            return "years"
        if var_type == "int":
            return "count"
        if var_type == "float" and any(tok in name for tok in ("rate", "ratio", "fraction", "share")):
            return "fraction"
        return "none"
    return unit_text[:64]


def _build_engine_variables(variable_definitions: dict[str, Any]) -> EngineVariablesResponse:
    """Build EngineVariablesResponse from warm PolicyEngine variable metadata."""

    allowed_entities = {"person", "household", "spm_unit", "family", "tax_unit", "marital_unit"}
    output_types = {"bool": OutputVarType.BOOL, "float": OutputVarType.FLOAT, "int": OutputVarType.INT, "enum": OutputVarType.ENUM}
    output_variables: list[OutputVariableSpec] = []
    input_fields: list[InputFieldSpec] = []

    for name in sorted(variable_definitions):
        if not name or len(name) > 128:
            continue
        variable = variable_definitions[name]
        entity_obj = getattr(variable, "entity", None)
        entity_key = str(getattr(entity_obj, "key", "") or "").strip().lower()
        if entity_key not in allowed_entities:
            continue
        var_type = _map_variable_type(getattr(variable, "value_type", None))
        if var_type is None:
            continue

        raw_def = getattr(variable, "label", None) or getattr(variable, "documentation", None) or name
        definition = str(raw_def).replace("\x00", " ").strip() or name
        possible_values = getattr(variable, "possible_values", None)
        if var_type == "enum" and possible_values is not None:
            try:
                enum_names = [str(member.name) for member in possible_values]
            except Exception:
                enum_names = []
            if 1 <= len(enum_names) <= 10 and "values:" not in definition.lower():
                definition = f"{definition}; values: {', '.join(enum_names)}"
        definition = definition[:1000]

        unit = _map_variable_unit(
            name,
            var_type,
            getattr(variable, "unit", None),
            getattr(variable, "definition_period", None),
        )

        try:
            input_fields.append(
                InputFieldSpec(
                    name=name,
                    entity=entity_key,
                    type=var_type,
                    unit=unit,
                    definition=definition,
                )
            )
            if var_type in output_types:
                output_variables.append(
                    OutputVariableSpec(
                        name=name,
                        entity=entity_key,
                        type=output_types[var_type],
                        definition=definition,
                    )
                )
        except Exception:
            continue

    return EngineVariablesResponse(
        engine_version=LIVE_ENGINE_VERSION,
        output_variables=output_variables,
        input_fields=input_fields,
    )


def get_engine_variables(*, wait_for_lock: bool = True) -> EngineVariablesResponse:
    """Return supported output variables and input fields from the warm engine."""

    global _ENGINE_VARIABLES_CACHE

    if _ENGINE_VARIABLES_CACHE is not None:
        return _ENGINE_VARIABLES_CACHE
    if _ENGINE_TAINTED:
        raise EngineTimeoutError(
            "engine worker thread is tainted after an earlier timeout; restart required",
            restart_required=True,
        )

    def _load_locked() -> EngineVariablesResponse:
        global _ENGINE_VARIABLES_CACHE
        if _ENGINE_VARIABLES_CACHE is not None:
            return _ENGINE_VARIABLES_CACHE
        _, variable_definitions = _ensure_warm_locked()
        _ENGINE_VARIABLES_CACHE = _build_engine_variables(variable_definitions)
        return _ENGINE_VARIABLES_CACHE

    if wait_for_lock:
        with _ENGINE_LOCK:
            return _load_locked()

    if not _ENGINE_LOCK.acquire(blocking=False):
        raise EngineUnavailableError("PolicyEngine warm-up is in progress")
    try:
        return _load_locked()
    finally:
        _ENGINE_LOCK.release()


def warm(
    *,
    max_rss_bytes: int | None = None,
    exit_on_rss_exceeded: bool | None = None,
) -> None:
    """Import and initialize ``policyengine-us==2.239.23`` once in-process."""

    if _ENGINE_TAINTED:
        raise EngineTimeoutError(
            "engine worker thread is tainted after an earlier timeout; restart required",
            restart_required=True,
        )
    with _ENGINE_LOCK:
        _ensure_warm_locked()
    check_rss_watchdog(
        max_rss_bytes=max_rss_bytes,
        collect_garbage=False,
        exit_on_exceeded=exit_on_rss_exceeded,
        raise_on_exceeded=True,
    )


def evaluate_chunk(
    request: EngineJobRequest,
    households: Sequence[HouseholdInputRow],
    *,
    timeout_seconds: float | None = None,
    max_rss_bytes: int | None = None,
    exit_on_timeout: bool | None = None,
    exit_on_rss_exceeded: bool | None = None,
) -> list[HouseholdResult]:
    """Evaluate households against warm ``policyengine-us==2.239.23``.

    Households are grouped by exact ``same_fields`` input key signature and
    evaluated in vectorized sub-chunks of up to ``ENGINE_CHUNK_SIZE`` (40),
    falling back to per-household evaluation if a sub-chunk raises.
    """

    global _ENGINE_TAINTED

    if request.engine_version != LIVE_ENGINE_VERSION:
        raise ValueError(f"flipcheck_engine supports only {LIVE_ENGINE_VERSION}, got {request.engine_version!r}")
    if not households:
        return []
    if _ENGINE_TAINTED:
        raise EngineTimeoutError(
            "engine worker thread is tainted after an earlier timeout; restart required",
            restart_required=True,
        )

    check_rss_watchdog(
        max_rss_bytes=max_rss_bytes,
        collect_garbage=True,
        exit_on_exceeded=exit_on_rss_exceeded,
        raise_on_exceeded=True,
    )

    resolved_timeout = float(
        timeout_seconds
        if timeout_seconds is not None
        else os.environ.get("ENGINE_CHUNK_TIMEOUT_SECONDS", ENGINE_CHUNK_TIMEOUT_SECONDS)
    )
    if resolved_timeout <= 0:
        raise ValueError("timeout_seconds must be positive")

    deadline = time.monotonic() + resolved_timeout
    acquired = _ENGINE_LOCK.acquire(timeout=resolved_timeout)
    if not acquired:
        raise EngineTimeoutError(
            f"timed out waiting {resolved_timeout:.1f}s for exclusive engine lock",
            restart_required=True,
        )

    keep_lock_held = False
    started = time.monotonic()
    try:
        simulation_cls, variable_definitions = _ensure_warm_locked()
        _validate_request_entities(request, variable_definitions)

        output_period = period_for_definition(
            request.period,
            definition_period_for(variable_definitions, request.output_variable.name),
        )
        indexed_rows = list(enumerate(households))
        subchunks = group_indexed_by_same_fields(indexed_rows, chunk_size=ENGINE_CHUNK_SIZE)
        results_by_index: dict[int, HouseholdResult] = {}
        worker_error: list[BaseException] = []
        stop_event = threading.Event()
        done_event = threading.Event()

        def _worker() -> None:
            try:
                for subchunk in subchunks:
                    if stop_event.is_set() or time.monotonic() >= deadline:
                        return
                    try:
                        paired = _evaluate_subchunk_vectorized(
                            simulation_cls,
                            request,
                            variable_definitions,
                            output_period,
                            subchunk,
                        )
                        for idx, res in paired:
                            results_by_index[idx] = res
                        gc.collect()
                    except Exception:
                        for idx, row in subchunk:
                            if stop_event.is_set() or time.monotonic() >= deadline:
                                return
                            results_by_index[idx] = _evaluate_individual(
                                simulation_cls,
                                request,
                                variable_definitions,
                                output_period,
                                row,
                            )
                            gc.collect()
            except BaseException as exc:  # pragma: no cover - defensive boundary
                worker_error.append(exc)
            finally:
                done_event.set()

        worker_thread = threading.Thread(target=_worker, name="flipcheck-engine-eval", daemon=True)
        worker_thread.start()

        remaining = max(0.0, deadline - time.monotonic())
        finished = done_event.wait(timeout=remaining)
        if not finished:
            stop_event.set()
            finished = done_event.wait(timeout=completion_grace_seconds(resolved_timeout))
            worker_thread.join(timeout=0.05)
        if not finished and len(results_by_index) == len(indexed_rows):
            finished = True
        if not finished:
            partial = tuple(
                results_by_index[i] for i in range(len(indexed_rows)) if i in results_by_index
            )
            if worker_thread.is_alive():
                # A Python thread cannot be killed safely inside C/NumPy/OpenFisca.
                # Keep _ENGINE_LOCK held and taint the process so no concurrent
                # evaluation collides with the wedged thread.
                _ENGINE_TAINTED = True
                keep_lock_held = True
                _log_event(
                    logging.ERROR,
                    "engine_chunk_hung_timeout",
                    run_id=str(request.run_id),
                    timeout_seconds=resolved_timeout,
                    completed=len(partial),
                    total=len(indexed_rows),
                )
                should_exit = (
                    _env_flag("FLIPCHECK_EXIT_ON_TIMEOUT", True)
                    if exit_on_timeout is None
                    else exit_on_timeout
                )
                if should_exit:
                    _trigger_graceful_restart()
            raise EngineTimeoutError(
                f"engine chunk exceeded {resolved_timeout:.1f}s timeout "
                f"({len(partial)}/{len(indexed_rows)} households completed)",
                partial_results=partial,
                restart_required=worker_thread.is_alive(),
            )

        if worker_error:
            raise worker_error[0]

        if len(results_by_index) != len(indexed_rows):
            partial = tuple(
                results_by_index[i] for i in range(len(indexed_rows)) if i in results_by_index
            )
            raise EngineTimeoutError(
                f"engine chunk stopped at {resolved_timeout:.1f}s deadline "
                f"({len(partial)}/{len(indexed_rows)} households completed)",
                partial_results=partial,
            )

        ordered = [results_by_index[i] for i in range(len(indexed_rows))]
        latency_ms = int((time.monotonic() - started) * 1000)
        rss_bytes = check_rss_watchdog(
            max_rss_bytes=max_rss_bytes,
            collect_garbage=False,
            exit_on_exceeded=exit_on_rss_exceeded,
            raise_on_exceeded=False,
        )
        _log_event(
            logging.INFO,
            "engine_chunk_complete",
            run_id=str(request.run_id),
            households=len(ordered),
            subchunks=len(subchunks),
            latency_ms=latency_ms,
            rss_mb=round(rss_bytes / 1_000_000, 2),
        )
        return ordered
    finally:
        if not keep_lock_held:
            _ENGINE_LOCK.release()


def _reset_for_tests() -> None:
    """Reset module-level warm state for isolated unit tests."""

    global _SIMULATION_CLS, _WARM_SYSTEM, _VARIABLE_DEFINITIONS, _ENGINE_VARIABLES_CACHE, _ENGINE_TAINTED
    if _ENGINE_LOCK.locked():
        raise RuntimeError("cannot reset engine state while lock is held")
    _SIMULATION_CLS = None
    _WARM_SYSTEM = None
    _VARIABLE_DEFINITIONS = {}
    _ENGINE_VARIABLES_CACHE = None
    _ENGINE_TAINTED = False
