"""Unit tests for flipcheck_core.expr (AST bounds, CompileError, Kleene 3-valued logic)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from contracts.schemas import MAX_AST_DEPTH, MAX_AST_NODES, MAX_RULE_JSON_BYTES, InputFieldSpec, OutputVarType
from flipcheck_core.expr import CompileError, compile_expression, expression_variables


def _nested_not(depth: int):
    node = True
    for _ in range(depth):
        node = ["not", node]
    return node


def test_calling_conventions_and_typed_inputs():
    fields_dict = {
        "income": {"name": "income", "entity": "spm_unit", "type": "float", "unit": "USD/month", "definition": "Income"},
        "eligible": {"name": "eligible", "entity": "spm_unit", "type": "bool", "unit": "none", "definition": "Eligible"},
    }
    fields_list = [InputFieldSpec.model_validate(spec) for spec in fields_dict.values()]
    rule = ["if", ["and", ["var", "eligible"], ["le", ["var", "income"], 1000]], 50.0, 0.0]

    eval_dict, meta_dict = compile_expression(rule, fields_dict, "float")
    eval_list, meta_list = compile_expression(rule, fields_list, OutputVarType.FLOAT)
    eval_struct, meta_struct = compile_expression(rule)

    assert meta_dict["variables"] == ["eligible", "income"]
    assert meta_list["anchors"] == {"income": [1000.0]}
    assert meta_struct["variables"] == ["eligible", "income"]

    hh = {"eligible": True, "income": 1000}
    assert eval_dict(hh) == 50.0
    assert eval_list(hh) == 50.0
    assert eval_struct(hh) == 50.0


def test_ast_depth_node_and_byte_limits_are_enforced():
    fields = {"x": {"type": "int"}}

    compile_expression(_nested_not(MAX_AST_DEPTH), fields, "bool")
    with pytest.raises(CompileError, match="depth"):
        compile_expression(_nested_not(MAX_AST_DEPTH + 1), fields, "bool")

    compile_expression(["add"] + [1] * (MAX_AST_NODES - 1), fields, "int")
    with pytest.raises(CompileError, match="node count"):
        compile_expression(["add"] + [1] * MAX_AST_NODES, fields, "int")

    padding = MAX_RULE_JSON_BYTES - len('["eq","a",""]')
    compile_expression(["eq", "a", "a" * padding], fields, "bool")
    with pytest.raises(CompileError, match="bytes"):
        compile_expression(["eq", "a", "a" * (padding + 1)], fields, "bool")


@pytest.mark.parametrize(
    "bad_rule",
    [
        None,
        ["var"],
        ["var", ""],
        ["var", 123],
        ["if"],
        ["if", True, 1],
        ["eval", "1"],
        ["eq", ["var", "x"], 10**400],
        ["add", 1, 10**400],
        ["eq", ["var", "x"], 2**53 + 1],
        ["eq", ["var", "x"], float("nan")],
        ["eq", ["var", "x"], float("inf")],
        ["eq", ["var", "x"], Decimal("1.5")],
        ["eq", ["var", "s"], "a\x00b"],
        ["eq", ["var", "s"], "\ud800"],
        {"var": "x"},
    ],
)
def test_malformed_literals_overflow_and_operators_raise_compile_error(bad_rule):
    fields = {"x": {"type": "float"}, "s": {"type": "string"}}
    with pytest.raises(CompileError):
        compile_expression(bad_rule, fields, None)


def test_kleene_logic_null_propagation_rounding_and_runtime_overflow():
    fields = {"a": {"type": "bool"}, "b": {"type": "bool"}, "x": {"type": "float"}}
    evaluate, _ = compile_expression(["and", ["var", "a"], ["var", "b"]], fields, "bool")
    assert evaluate({"a": False, "b": None}) is False
    assert evaluate({"a": True, "b": None}) is None
    assert evaluate({"a": True, "b": True}) is True

    eval_or, _ = compile_expression(["or", ["var", "a"], ["var", "b"]], fields, "bool")
    assert eval_or({"a": True, "b": None}) is True
    assert eval_or({"a": False, "b": None}) is None

    eval_if, _ = compile_expression(["if", ["var", "a"], 10, None], fields, "int")
    assert eval_if({"a": True}) == 10
    assert eval_if({"a": False}) is None
    assert eval_if({"a": None}) is None

    eval_round, _ = compile_expression(["round", ["var", "x"]], fields, "int")
    assert eval_round({"x": 2.5}) == 3
    assert eval_round({"x": -2.5}) == -3

    eval_div, _ = compile_expression(["div", 10, ["var", "x"]], fields, "float")
    assert eval_div({"x": 0}) is None

    eval_mul, _ = compile_expression(["mul", ["var", "x"], 1e200], fields, "float")
    assert eval_mul({"x": 1e200}) is None

    assert expression_variables(["if", ["le", ["var", "x"], 5], ["var", "a"], False]) == {"x", "a"}
