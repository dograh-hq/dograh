"""Arithmetic and resource limits for the built-in workflow calculator."""

import asyncio
import operator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from api.services.workflow.pipecat_engine_custom_tools import CustomToolManager
from api.services.workflow.tools.calculator import (
    MAX_EXPRESSION_LENGTH,
    MAX_RESULT_BITS,
    safe_calculator,
)


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("2000 + 5000", 7000),
        (" (10 - 2) * -3 + +4 ", -20),
        ("1.25 * 4 / 2", 2.5),
        ("-7 % 3", 2),
        ("2 ** 10", 1024),
        ("2 ** 3 ** 2", 512),
        ("-2 ** 2", -4),
        ("(-2) ** -3", -0.125),
        ("9 ** 0.5", 3.0),
        ("1.5e-2 * 100", 1.5),
        ("0 ** 0", 1),
    ],
)
def test_calculator_preserves_arithmetic(expression, expected):
    assert safe_calculator(expression) == expected


def test_power_is_checked_before_computing_the_outer_result(monkeypatch):
    # Use a small boundary case so even a regression is safe to run in CI.
    power = Mock(wraps=operator.pow)
    monkeypatch.setattr(operator, "pow", power)
    with pytest.raises(ValueError, match="too large"):
        safe_calculator("2 ** (2 ** 10)")
    power.assert_called_once_with(2, 10)


def test_maximum_integer_is_exact():
    maximum = (1 << MAX_RESULT_BITS) - 1
    assert safe_calculator(str(maximum)) == maximum
    assert safe_calculator(f"(-2) ** {MAX_RESULT_BITS - 1}") == -(
        1 << (MAX_RESULT_BITS - 1)
    )
    with pytest.raises(ValueError, match="too large"):
        safe_calculator(str(maximum + 1))


@pytest.mark.parametrize(
    "expression",
    [
        "(-2) ** 1024",
        "3 ** 700",  # Passes the early lower bound but exceeds the exact limit.
        "(2 ** 1023 + 2 ** 1023) - 2 ** 1023",
        "(2 ** 600 * 2 ** 600) % 7",
        "1e308 ** 2",
    ],
)
def test_oversized_intermediates_are_rejected(expression):
    with pytest.raises(ValueError, match="too large"):
        safe_calculator(expression)


def test_input_length_and_nesting_are_bounded():
    at_limit = "1".ljust(MAX_EXPRESSION_LENGTH)
    assert safe_calculator(at_limit) == 1
    with pytest.raises(ValueError, match="characters"):
        safe_calculator(at_limit + " ")
    with pytest.raises(ValueError, match="nested"):
        safe_calculator("-" * 80 + "1")


@pytest.mark.parametrize(
    "expression",
    [
        None,
        42,
        "",
        "  ",
        "1 +",
        "1 / 0",
        "1 % 0",
        "0 ** -1",
        "True + 1",
        "None",
        "'ab' * 2",
        "b'abc'",
        "1j",
        "(-1) ** 0.5",
        "1e999",
        "1e308 * 2",
        "1 / (1e308 * 2)",
        "2 // 1",
        "1 << 2",
        "x",
        "abs(-2)",
        "(1).real",
        "[1, 2]",
        "1 if True else 0",
    ],
)
def test_only_finite_real_arithmetic_is_accepted(expression):
    with pytest.raises(ValueError):
        safe_calculator(expression)


async def test_registered_calculator_can_continue_after_a_rejection(mock_engine):
    CustomToolManager(mock_engine)._register_calculator_handler()
    name, handler = mock_engine.active_agent.llm.register_function.call_args.args
    assert name == "safe_calculator"

    async def call(call_id, expression):
        callback = AsyncMock()
        params = SimpleNamespace(
            function_name=name,
            tool_call_id=call_id,
            arguments={"expression": expression},
            result_callback=callback,
        )
        async with asyncio.timeout(2):
            await handler(params)
        callback.assert_awaited_once()
        return callback.await_args.args[0]

    assert await call("oversize", "2 ** 1024") == {
        "error": "Calculator result is too large."
    }
    assert await call("normal", "25 * 4") == {"expression": "25 * 4", "result": 100}
