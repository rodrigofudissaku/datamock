"""Arithmetic formulas over a row, e.g. 'quantity * unit_price' or 'round(subtotal * 1.08, 2)'.

Only numbers, column names, + - * /, parentheses and round/min/max/abs are allowed, so a plan
file can never run arbitrary code. Math is done in Decimal. A null operand, or a division by
zero, makes the result null.
"""

from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import List, Optional

FUNCTIONS = {"round", "min", "max", "abs"}
_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div)


class ExprError(ValueError):
    pass


class _Null(Exception):
    pass


@lru_cache(maxsize=512)
def parse(src: str) -> ast.Expression:
    if not isinstance(src, str) or not src.strip():
        raise ExprError("expr must be a non-empty string")
    try:
        tree = ast.parse(src.strip(), mode="eval")
    except SyntaxError as e:
        raise ExprError(f"cannot parse {src!r}: {e.msg}")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, ast.Name) + _OPS):
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, _OPS):
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            continue
        if isinstance(node, (ast.USub, ast.UAdd)):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            continue
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS
                and not node.keywords):
            continue
        raise ExprError(
            f"{src!r} uses something formulas can't: only numbers, column names, + - * /, "
            f"parentheses and {', '.join(sorted(FUNCTIONS))}() are allowed"
        )
    return tree


def names(src: str) -> List[str]:
    """Column names a formula reads (function names excluded)."""
    tree = parse(src)
    funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    found = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Name) and id(n) not in funcs),
                   key=lambda n: (n.lineno, n.col_offset))
    out: List[str] = []
    for n in found:
        if n.id not in out:
            out.append(n.id)
    return out


def evaluate(src: str, row: dict) -> Optional[Decimal]:
    try:
        return _eval(parse(src).body, row, src)
    except _Null:
        return None


def _number(value, name: str, src: str) -> Decimal:
    if value is None:
        raise _Null()
    if isinstance(value, bool):
        raise ExprError(f"{src!r}: column {name} is true/false, not a number")
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ExprError(f"{src!r}: column {name} holds {value!r}, not a number")


def _eval(node, row: dict, src: str) -> Decimal:
    if isinstance(node, ast.Constant):
        return Decimal(str(node.value))
    if isinstance(node, ast.Name):
        return _number(row.get(node.id), node.id, src)
    if isinstance(node, ast.UnaryOp):
        v = _eval(node.operand, row, src)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = _eval(node.left, row, src), _eval(node.right, row, src)
        if isinstance(node.op, ast.Add):
            return a + b
        if isinstance(node.op, ast.Sub):
            return a - b
        if isinstance(node.op, ast.Mult):
            return a * b
        if b == 0:
            raise _Null()
        return a / b
    if isinstance(node, ast.Call):
        args = [_eval(a, row, src) for a in node.args]
        fn = node.func.id
        if fn == "round":
            if not 1 <= len(args) <= 2:
                raise ExprError(f"{src!r}: round() takes a value and optional digits")
            digits = int(args[1]) if len(args) == 2 else 0
            return args[0].quantize(Decimal(1).scaleb(-digits))
        if fn == "abs":
            if len(args) != 1:
                raise ExprError(f"{src!r}: abs() takes one value")
            return abs(args[0])
        if not args:
            raise ExprError(f"{src!r}: {fn}() needs at least one value")
        return min(args) if fn == "min" else max(args)
    raise ExprError(f"{src!r}: unsupported expression")
