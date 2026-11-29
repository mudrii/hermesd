"""Identify dependency markers confined to named extras without install dependencies."""

from __future__ import annotations

import ast
import re

_MARKER_VALUE = r"""(?:[A-Za-z_][\w.]*|"[^"]*"|'[^']*')"""
_MARKER_COMPARISON = re.compile(
    rf"{_MARKER_VALUE}\s*(?:===|==|!=|<=|>=|~=|<|>|not\s+in|in)\s*{_MARKER_VALUE}"
)
_EXTRA_NAME = r"""(?:"[A-Za-z0-9][A-Za-z0-9._-]*"|'[A-Za-z0-9][A-Za-z0-9._-]*')"""
_NAMED_EXTRA = re.compile(rf"(?:extra\s*==\s*{_EXTRA_NAME}|{_EXTRA_NAME}\s*==\s*extra)")
_BOOLEAN_EXPRESSION = re.compile(r"(?:True|False|and|or|[()\s])+")


def requires_named_extra(marker: str) -> bool:
    """Prove a marker requires an extra on every platform and Python version."""
    # Named extras compare false for a plain install. Treat other conditions
    # as possibly true, since the check runs on only one build platform.
    expression = _MARKER_COMPARISON.sub(
        lambda atom: " False " if _NAMED_EXTRA.fullmatch(atom[0]) else " True ", marker
    ).strip()
    if not _BOOLEAN_EXPRESSION.fullmatch(expression):
        return False
    try:
        return _requires_extra(ast.parse(expression, mode="eval").body)
    except (RecursionError, SyntaxError):
        return False


def _requires_extra(node: ast.expr) -> bool:
    if isinstance(node, ast.BoolOp):
        terms = (_requires_extra(value) for value in node.values)
        return any(terms) if isinstance(node.op, ast.And) else all(terms)
    return isinstance(node, ast.Constant) and node.value is False
