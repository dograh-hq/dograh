import ast
import math
import operator
from typing import Any

MAX_EXPRESSION_LENGTH = 500
MAX_RESULT_BITS = 1024
_MAX_DEPTH = 64


def _checked_number(value: object) -> int | float:
    # Exact types exclude booleans as well as strings and complex numbers.
    if type(value) is int:
        if value.bit_length() > MAX_RESULT_BITS:
            raise ValueError("Calculator result is too large.")
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("Only finite real numbers are supported.")


def _power(base: float, exponent: float) -> int | float | complex:
    # For a b-bit magnitude >= 2, the result needs at least (b-1)*n + 1
    # bits. Reject before pow allocates it. Even a borderline result then
    # needs less than twice the bit limit before the exact size check.
    if (
        isinstance(base, int)
        and isinstance(exponent, int)
        and exponent > 0
        and (base.bit_length() - 1) * exponent >= MAX_RESULT_BITS
    ):
        raise ValueError("Calculator result is too large.")
    return operator.pow(base, exponent)


_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: _power,
}


def _evaluate(node: ast.expr, depth: int = 0) -> int | float:
    if depth > _MAX_DEPTH:
        raise ValueError("Expression is nested too deeply.")
    if isinstance(node, ast.Constant):
        return _checked_number(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _evaluate(node.operand, depth + 1)
        return -operand if isinstance(node.op, ast.USub) else operand
    if isinstance(node, ast.BinOp) and (operation := _BINARY_OPS.get(type(node.op))):
        left = _evaluate(node.left, depth + 1)
        right = _evaluate(node.right, depth + 1)
        return _checked_number(operation(left, right))
    raise ValueError("Unsupported arithmetic expression.")


def safe_calculator(expr: str) -> int | float:
    """Evaluate only bounded numeric arithmetic on the call's event loop."""
    if not isinstance(expr, str) or not expr:
        raise ValueError("Expression must be a non-empty string.")
    if len(expr) > MAX_EXPRESSION_LENGTH:
        raise ValueError(f"Expression exceeds {MAX_EXPRESSION_LENGTH} characters.")
    try:
        node = ast.parse(expr.strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        raise ValueError("Invalid arithmetic expression.") from None
    try:
        return _evaluate(node)
    except ZeroDivisionError:
        raise ValueError("Cannot divide by zero.") from None
    except OverflowError:
        raise ValueError("Calculator result is too large.") from None


def get_calculator_tools() -> list[dict[str, Any]]:
    """Get calculator tool definitions for LLM function calling."""
    return [
        {
            "type": "function",
            "function": {
                "name": "safe_calculator",
                "description": "Perform simple arithmetic calculations",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": (
                                f"Arithmetic expression up to {MAX_EXPRESSION_LENGTH} characters "
                                "using real numbers, +, -, *, /, **, %, and parentheses. "
                                "Example: 2000 + 5000"
                            ),
                        }
                    },
                    "required": ["expression"],
                },
            },
        }
    ]
