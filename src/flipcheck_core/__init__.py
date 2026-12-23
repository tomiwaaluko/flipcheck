"""Deterministic core for Flipcheck: AST compiler, checker, boundary generator, and scorer."""

from .boundary import generate_households, surface_open_questions
from .checker import check_compilation, indexed_sentences, split_sentences, validate_compilation
from .expr import CompileError, compile_expression, expression_variables
from .prompts import build_compile_prompt
from .scorer import build_findings, values_match

__all__ = [
    "CompileError",
    "build_compile_prompt",
    "build_findings",
    "check_compilation",
    "compile_expression",
    "expression_variables",
    "generate_households",
    "indexed_sentences",
    "split_sentences",
    "surface_open_questions",
    "validate_compilation",
    "values_match",
]
