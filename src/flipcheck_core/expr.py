"""Typed, null-propagating rule expression compiler.

The model emits JSON arrays rather than code. This module is deliberately not
an eval wrapper: every operator is whitelisted explicitly, AST bounds
(depth <= 32, nodes <= 256, JSON bytes <= 16384) are enforced via
contracts.schemas, and field references are checked against the declared input
contract before a rule can be approved or executed.
"""

from __future__ import annotations

import math
import operator
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Callable

from contracts.schemas import (
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_RULE_JSON_BYTES,
    InputFieldSpec,
    OutputVarType,
    normalize_json,
    validate_ast_bounds,
)

from .schema import field_map, is_numeric_type, normalize_type

MAX_DEPTH = MAX_AST_DEPTH
MAX_NODES = MAX_AST_NODES


class CompileError(ValueError):
    """Raised when a rule AST is syntactically, structurally, or type-invalid."""


COMPARISONS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}
ARITHMETIC = {
    "add": operator.add,
    "sub": operator.sub,
    "mul": operator.mul,
    "div": operator.truediv,
}


def _finite_number(value: Any) -> bool:
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def literal_type(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "bool"
    if type(value) is int:
        if not _finite_number(value):
            raise CompileError(f"numeric literal out of finite float range: {value!r}")
        return "int"
    if type(value) is float:
        if not math.isfinite(value):
            raise CompileError(f"non-finite float literal: {value!r}")
        return "float"
    if isinstance(value, str):
        return "string"
    raise CompileError(f"unsupported literal {value!r}")


def numeric(kind: str) -> bool:
    return kind == "any" or is_numeric_type(kind)


def unify_types(left: str, right: str) -> str | None:
    if left == "any":
        return right
    if right == "any":
        return left
    if left == right:
        return left
    if left == "null":
        return right
    if right == "null":
        return left
    if is_numeric_type(left) and is_numeric_type(right):
        return "float" if "float" in {left, right} else "int"
    if {left, right} <= {"enum", "string"}:
        return "string" if "string" in {left, right} else "enum"
    if {left, right} <= {"date", "string"}:
        return "string"
    return None


def comparable(op: str, left: str, right: str) -> bool:
    if left == "any" or right == "any":
        return True
    if op in {"eq", "ne"}:
        return unify_types(left, right) is not None
    if is_numeric_type(left) and is_numeric_type(right):
        return True
    if {left, right} <= {"date", "string"} and "date" in {left, right}:
        return True
    return left == right and left in {"string", "date", "enum"}


def kleene_and(values: list[Any]) -> Any:
    if False in values:
        return False
    if None in values:
        return None
    return True


def kleene_or(values: list[Any]) -> Any:
    if True in values:
        return True
    if None in values:
        return None
    return False


def expression_variables(node: Any) -> set[str]:
    if not isinstance(node, list) or not node:
        return set()
    if node[0] == "var" and len(node) == 2 and isinstance(node[1], str):
        return {node[1]}
    out: set[str] = set()
    for child in node[1:]:
        out.update(expression_variables(child))
    return out


def _reject_decimal_nodes(node: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        return
    if isinstance(node, Decimal):
        raise CompileError(f"unsupported literal {node!r}")
    if isinstance(node, (list, tuple)):
        for item in node:
            _reject_decimal_nodes(item, depth + 1)


def compile_expression(
    rule: Any,
    input_fields: Mapping[str, Any] | Sequence[InputFieldSpec | Mapping[str, Any]] | None = None,
    output_type: str | OutputVarType | None = None,
) -> tuple[Callable[[dict[str, Any]], Any], dict[str, Any]]:
    """Compile a declarative rule AST and return ``(evaluate, metadata)``.

    Calling convention (preserved from the reused ``expr.py``):
      - Standard 3-argument call:
        ``compile_expression(rule, input_fields, output_type)``
        where ``input_fields`` is a mapping ``{field_name: field_spec}`` (or a
        sequence of ``InputFieldSpec`` / field dicts) and ``output_type`` is
        the declared output type (e.g. ``"bool"``, ``"float"``, ``"int"``,
        ``"enum"``, or ``OutputVarType``).
      - Structural 1-argument call:
        ``compile_expression(rule)`` validates AST bounds, operators, arities,
        and literals without field-contract or output-type constraints.

    The returned ``evaluate(inputs)`` function uses ``None`` as an unknown /
    undecided value with Kleene 3-valued propagation. ``metadata`` contains
    ``variables``, ``anchors``, ``enum_literals``, ``constants``, and ``type``.
    Raises ``CompileError`` on any malformed literal, overflow, AST bound
    violation, unknown field, or type error.
    """

    if rule is None:
        raise CompileError("rule expression cannot be null")

    _reject_decimal_nodes(rule)
    try:
        normalized_rule = normalize_json(rule)
        validate_ast_bounds(normalized_rule)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise CompileError(str(exc)) from exc

    fields: dict[str, str] | None
    if input_fields is None:
        fields = None
    else:
        try:
            mapped = field_map(input_fields)
        except ValueError as exc:
            raise CompileError(str(exc)) from exc
        fields = {name: normalize_type(spec.get("type")) for name, spec in mapped.items()}

    resolved_output_type = normalize_type(output_type) if output_type is not None else None

    variables: set[str] = set()
    anchors: dict[str, set[float]] = defaultdict(set)
    enum_literals: dict[str, set[str]] = defaultdict(set)
    constants: set[float] = set()

    def parse(node: Any, depth: int = 0) -> tuple[str, Callable[[dict[str, Any]], Any]]:
        if depth > MAX_DEPTH:
            raise CompileError("expression exceeds maximum nesting")
        if not isinstance(node, list):
            kind = literal_type(node)
            if _finite_number(node):
                constants.add(float(node))
            return kind, lambda _x, value=node: value
        if not node or not isinstance(node[0], str):
            raise CompileError("expression array must start with an operator")
        op, *args = node
        if op == "var":
            if len(args) != 1 or not isinstance(args[0], str) or not args[0]:
                raise CompileError("var takes exactly one field name")
            name = args[0]
            if fields is not None and name not in fields:
                raise CompileError(f"unknown input field {name}")
            variables.add(name)
            field_kind = fields[name] if fields is not None else "any"
            return field_kind, lambda x, name=name: x.get(name)

        children = [parse(arg, depth + 1) for arg in args]
        types = [kind for kind, _fn in children]
        fns = [fn for _kind, fn in children]

        if op in {"and", "or"}:
            if len(children) < 2:
                raise CompileError(f"{op} needs at least two arguments")
            if any(kind not in {"bool", "null", "any"} for kind in types):
                raise CompileError(f"{op} arguments must be Boolean or null")
            combiner = kleene_and if op == "and" else kleene_or
            return "bool", lambda x, fns=fns, combiner=combiner: combiner([fn(x) for fn in fns])

        if op == "not":
            if len(children) != 1 or types[0] not in {"bool", "null", "any"}:
                raise CompileError("not takes one Boolean or null argument")
            return "bool", lambda x, fn=fns[0]: None if fn(x) is None else not fn(x)

        if op == "if":
            if len(children) != 3 or types[0] not in {"bool", "null", "any"}:
                raise CompileError("if takes a Boolean condition and two branches")
            branch_type = unify_types(types[1], types[2])
            if branch_type is None:
                raise CompileError(f"if branches have incompatible types {types[1]} and {types[2]}")

            def evaluate_if(x: dict[str, Any], condition=fns[0], yes=fns[1], no=fns[2]) -> Any:
                decision = condition(x)
                if decision is True:
                    return yes(x)
                if decision is False:
                    return no(x)
                return None

            return branch_type, evaluate_if

        if op == "coalesce":
            if len(children) < 2:
                raise CompileError("coalesce needs at least two arguments")
            merged = types[0]
            for kind in types[1:]:
                merged = unify_types(merged, kind)
                if merged is None:
                    raise CompileError("coalesce arguments have incompatible types")

            def evaluate_coalesce(x: dict[str, Any], fns=fns) -> Any:
                for fn in fns:
                    value = fn(x)
                    if value is not None:
                        return value
                return None

            return merged, evaluate_coalesce

        if op in COMPARISONS:
            if len(children) != 2 or not comparable(op, types[0], types[1]):
                raise CompileError(f"invalid operands to {op}: {types}")

            def compare(x: dict[str, Any], left_fn=fns[0], right_fn=fns[1], operation=COMPARISONS[op]) -> Any:
                left, right = left_fn(x), right_fn(x)
                if left is None or right is None:
                    return None
                try:
                    return bool(operation(left, right))
                except (TypeError, ValueError, OverflowError):
                    return None

            for variable_index, constant_index in ((0, 1), (1, 0)):
                variable_node = args[variable_index]
                constant_node = args[constant_index]
                if isinstance(variable_node, list) and len(variable_node) == 2 and variable_node[0] == "var":
                    field_name = variable_node[1]
                    if not expression_variables(constant_node):
                        try:
                            constant_value = fns[constant_index]({})
                        except Exception:
                            constant_value = None
                        if _finite_number(constant_value):
                            anchors[field_name].add(float(constant_value))
                        elif isinstance(constant_value, str):
                            enum_literals[field_name].add(constant_value)
            return "bool", compare

        if op in ARITHMETIC:
            if len(children) < 2 or any(not numeric(kind) for kind in types):
                raise CompileError(f"{op} takes numeric arguments")

            def arithmetic(
                x: dict[str, Any],
                fns=fns,
                operation=ARITHMETIC[op],
                operator_name=op,
            ) -> Any:
                values = [fn(x) for fn in fns]
                if any(value is None for value in values):
                    return None
                try:
                    result = values[0]
                    for value in values[1:]:
                        if operator_name == "div" and value == 0:
                            return None
                        result = operation(result, value)
                    if not _finite_number(result):
                        return None
                    return result
                except (TypeError, ValueError, OverflowError, ZeroDivisionError):
                    return None

            out_type = "float" if op == "div" or "float" in types else ("any" if "any" in types else "int")
            return out_type, arithmetic

        if op in {"min", "max"}:
            if len(children) < 2 or any(not numeric(kind) for kind in types):
                raise CompileError(f"{op} takes numeric arguments")
            chooser = min if op == "min" else max

            def evaluate_extreme(x: dict[str, Any], fns=fns, chooser=chooser) -> Any:
                values = [fn(x) for fn in fns]
                if any(value is None for value in values):
                    return None
                try:
                    return chooser(values)
                except (TypeError, ValueError):
                    return None

            out_type = "float" if "float" in types else ("any" if "any" in types else "int")
            return out_type, evaluate_extreme

        if op in {"abs", "round", "floor", "ceil"}:
            if len(children) != 1 or not numeric(types[0]):
                raise CompileError(f"{op} takes one numeric argument")
            operations = {
                "abs": abs,
                "round": lambda value: math.floor(value + 0.5) if value >= 0 else math.ceil(value - 0.5),
                "floor": math.floor,
                "ceil": math.ceil,
            }

            def evaluate_unary(x: dict[str, Any], fn=fns[0], operation=operations[op]) -> Any:
                value = fn(x)
                if value is None:
                    return None
                try:
                    result = operation(value)
                except (TypeError, ValueError, OverflowError):
                    return None
                return result if _finite_number(result) else None

            return types[0] if op == "abs" else "int", evaluate_unary

        raise CompileError(f"unsupported expression operator {op!r}")

    rule_type, evaluate = parse(normalized_rule)
    if resolved_output_type is not None:
        compatible = unify_types(rule_type, resolved_output_type)
        if compatible is None or (
            resolved_output_type in {"bool", "int", "float", "enum"} and compatible != resolved_output_type
        ):
            if not (resolved_output_type == "float" and rule_type == "int") and not (
                resolved_output_type == "enum" and rule_type in {"enum", "string"}
            ):
                raise CompileError(f"rule returns {rule_type}, not required output type {resolved_output_type}")

    metadata = {
        "variables": sorted(variables),
        "anchors": {name: sorted(values) for name, values in anchors.items()},
        "enum_literals": {name: sorted(values) for name, values in enum_literals.items()},
        "constants": sorted(constants),
        "type": rule_type,
    }
    return evaluate, metadata
