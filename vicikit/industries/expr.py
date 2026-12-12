"""A tiny, safe arithmetic expression language for derived lead fields in preset YAML.

Allowed: numbers, strings, field names, + - * / // % **, comparisons, and/or/not, ``a if c else b``,
and the functions min, max, round, abs, int, float. Anything else (attributes, subscripts, lambdas,
comprehensions, other calls) is rejected at load time, so evaluating a validated expression is safe.
"""
from __future__ import annotations

import ast
from typing import Any, Dict, Set

FUNCS = {"min": min, "max": max, "round": round, "abs": abs, "int": int, "float": float}
_OK = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Call, ast.Name, ast.Load,
       ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd,
       ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)


class ExprError(ValueError):
    pass


def compile_expr(src: str, names: Set[str]):
    try:
        tree = ast.parse(str(src), mode="eval")
    except SyntaxError as e:
        raise ExprError(f"bad expression {src!r}: {e.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _OK):
            raise ExprError(f"expression {src!r}: {type(node).__name__} is not allowed")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCS or node.keywords:
                raise ExprError(f"expression {src!r}: only {sorted(FUNCS)} may be called")
        elif isinstance(node, ast.Name) and node.id not in FUNCS and node.id not in names:
            raise ExprError(f"expression {src!r}: unknown name {node.id!r}")
    return compile(tree, "<preset-expr>", "eval")


def evaluate(code, env: Dict[str, Any]):
    return eval(code, {"__builtins__": {}, **FUNCS}, env)  # noqa: S307  (AST-whitelisted above)
