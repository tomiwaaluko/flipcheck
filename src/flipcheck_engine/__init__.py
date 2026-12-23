"""Warm in-process PolicyEngine US 2.239.23 runner and batching helpers (WP17)."""

from flipcheck_engine.batching import (
    build_multi_situation,
    build_situation,
    group_by_same_fields,
    jsonable,
    period_for_definition,
    scalar_output,
)
from flipcheck_engine.runner import (
    DEFAULT_RSS_LIMIT_BYTES,
    EngineMemoryError,
    EngineTimeoutError,
    HouseholdResult,
    check_rss_watchdog,
    evaluate_chunk,
    get_engine_variables,
    get_rss_bytes,
    warm,
)

__all__ = [
    "DEFAULT_RSS_LIMIT_BYTES",
    "EngineMemoryError",
    "EngineTimeoutError",
    "HouseholdResult",
    "build_multi_situation",
    "build_situation",
    "check_rss_watchdog",
    "evaluate_chunk",
    "get_engine_variables",
    "get_rss_bytes",
    "group_by_same_fields",
    "jsonable",
    "period_for_definition",
    "scalar_output",
    "warm",
]
