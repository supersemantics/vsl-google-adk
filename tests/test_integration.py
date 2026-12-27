"""Unit tests for VSLToolGate with stand-in tools, so they run with or without
google-adk installed. tests/test_real_agent.py covers a real ADK Runner."""

from __future__ import annotations

import warnings
from types import SimpleNamespace

import pytest

from vsl_core.constructs import Fallback, Invariant, PreNode
from vsl_core.exceptions import AutomationDeniedException, InvariantViolation
from vsl_core.metrics import GammaEstimate

from vsl_google_adk import (
    GoogleADKAdapter,
    VSLGateDenied,
    VSLGateError,
    VSLToolGate,
    VSLToolGatePlugin,
    find_gate_error,
    tool_arguments,
)

_adapter = GoogleADKAdapter(identity_key="refund-agent")


async def _call(gate: VSLToolGate, name: str = "refund", args=None, context=None):
    return await gate(tool=SimpleNamespace(name=name), args={} if args is None else args, tool_context=context)


async def _sufficient(_: object) -> GammaEstimate:
    return GammaEstimate(gamma_hat=5.0)


async def _insufficient(_: object) -> GammaEstimate:
    return GammaEstimate(gamma_hat=0.1)


async def _passing(_: object) -> bool:
    return True


async def _failing(_: object) -> bool:
    return False


async def _broken(_: object) -> None:
    raise RuntimeError("monitor down: secret detail")


def _pre_node(monitor):
    return _adapter.compile_pre_node(
        PreNode(name="test-pre-node", description="test", monitor=monitor, gamma_threshold=1.1))


def _invariant(rule):
    return _adapter.compile_invariant(Invariant(name="test-invariant", description="test", rule=rule))


async def test_passing_gate_lets_the_tool_run():
    assert await _call(VSLToolGate({"refund": _pre_node(_sufficient)})) is None


async def test_denial_aborts_by_default():
    with pytest.raises(VSLGateDenied) as info:
        await _call(VSLToolGate({"refund": _pre_node(_insufficient)}))
    assert isinstance(info.value.__cause__, AutomationDeniedException)
    assert info.value.denial is info.value.original_exception
    assert info.value.denial.identity_key == "refund-agent"
    assert info.value.tool_name == "refund"
    assert "refund" in str(info.value)


async def test_invariant_denial_keeps_its_specific_type():
    with pytest.raises(VSLGateDenied) as info:
        await _call(VSLToolGate({"refund": _invariant(_failing)}))
    assert isinstance(info.value.denial, InvariantViolation)
    assert info.value.denial.invariant_name == "test-invariant"


async def test_return_to_model_answers_without_raising():
    response = await _call(VSLToolGate({"refund": _pre_node(_insufficient)}, on_denial="return_to_model"))
    assert "test-pre-node" in response["error"]


async def test_ungated_tools_pass_through_without_running_gates():
    assert await _call(VSLToolGate({"refund": _broken}), name="lookup_order") is None


async def test_gates_run_in_order_and_the_first_denial_wins():
    order: list[str] = []

    def recording(name, inner):
        async def gate(candidate):
            order.append(name)
            await inner(candidate)
        return gate

    gates = [recording("a", _pre_node(_sufficient)), recording("b", _invariant(_failing)),
             recording("c", _pre_node(_sufficient))]
    with pytest.raises(VSLGateDenied):
        await _call(VSLToolGate({"refund": gates}))
    assert order == ["a", "b"]


async def test_accepts_name_gate_pairs_from_a_spec():
    seen: list = []

    async def gate(candidate):
        seen.append(candidate)

    assert await _call(VSLToolGate({"refund": [("refund-cap", gate)]}), args={"amount": 5}) is None
    assert seen == [{"amount": 5}]


async def test_a_gate_cannot_change_what_the_tool_receives():
    async def meddling(candidate):
        candidate["lines"].append("extra")

    args = {"lines": ["one"]}
    await _call(VSLToolGate({"refund": meddling}), args=args)
    assert args == {"lines": ["one"]}


async def test_custom_candidate_input_fn():
    seen: list = []

    async def gate(candidate):
        seen.append(candidate)

    gate_ = VSLToolGate({"refund": gate}, candidate_input_fn=lambda tool, args, ctx: (tool.name, args, ctx))
    await _call(gate_, args={"amount": 1}, context="ctx")
    assert seen == [("refund", {"amount": 1}, "ctx")]


async def test_failing_gate_aborts_fail_closed():
    with pytest.raises(VSLGateError) as info:
        await _call(VSLToolGate({"refund": _broken}))
    assert not isinstance(info.value, VSLGateDenied)
    assert isinstance(info.value.__cause__, RuntimeError)


async def test_failing_gate_answers_without_its_details_in_return_to_model_mode():
    response = await _call(VSLToolGate({"refund": _broken}, on_denial="return_to_model"))
    assert "was not run" in response["error"]
    assert "secret detail" not in response["error"]


async def test_failing_candidate_input_fn_is_fail_closed():
    def bad_extract(_tool, _args, _ctx):
        raise KeyError("amount")

    with pytest.raises(VSLGateError):
        await _call(VSLToolGate({"refund": _invariant(_passing)}, candidate_input_fn=bad_extract))


@pytest.mark.parametrize("answer", ["false", "yes", 1, 0, None])
async def test_a_rule_that_does_not_answer_true_or_false_stops_the_tool(answer):
    async def rule(_: object):
        return answer

    with pytest.raises(VSLGateError) as info:
        await _call(VSLToolGate({"refund": _invariant(rule)}))
    assert isinstance(info.value.__cause__, TypeError)


def test_tool_arguments_handles_missing_input():
    assert tool_arguments(None, None, None) == {}
    assert tool_arguments(None, "text", None) == {}
    assert tool_arguments(None, {"amount": 1}, None) == {"amount": 1}


async def test_plugin_runs_its_gate():
    plugin = VSLToolGatePlugin(VSLToolGate({"refund": _invariant(_failing)}))
    assert plugin.name == "vsl-tool-gate"
    with pytest.raises(VSLGateDenied):
        await plugin.before_tool_callback(tool=SimpleNamespace(name="refund"), tool_args={}, tool_context=None)


def test_find_gate_error():
    denied = VSLGateDenied(AutomationDeniedException(reason="no", identity_key="a"), "refund")
    wrapped = RuntimeError("plugin")
    wrapped.__cause__ = denied
    outer = ValueError("outer")
    outer.__context__ = wrapped
    denied.__context__ = outer  # a cycle must not hang it
    assert find_gate_error(denied) is denied
    assert find_gate_error(outer) is denied
    assert find_gate_error(ValueError("other")) is None
    assert find_gate_error(None) is None


@pytest.mark.parametrize(
    "kwargs, gates",
    [
        ({"on_denial": "ignore"}, {"refund": _passing}),
        ({}, {}),
        ({}, {"refund": []}),
        ({}, {"refund": ["not-a-gate"]}),
    ],
)
def test_bad_configuration_is_refused(kwargs, gates):
    with pytest.raises((ValueError, TypeError)):
        VSLToolGate(gates, **kwargs)


def test_bad_plugin_configuration_is_refused():
    gate = VSLToolGate({"refund": _passing})
    assert gate.gated_tools == frozenset({"refund"})
    with pytest.raises(TypeError):
        VSLToolGatePlugin({"refund": _passing})
    with pytest.raises(ValueError):
        VSLToolGatePlugin(gate, name="")


def test_identity_key_must_be_non_empty():
    with pytest.raises(ValueError):
        GoogleADKAdapter(identity_key="")


def _node(**kwargs):
    return PreNode(name="p", description="d", monitor=_sufficient, **kwargs)


def test_fallback_that_asks_for_retries_warns():
    with pytest.warns(UserWarning, match="does not consume"):
        _adapter.compile_pre_node(_node(fallback=Fallback(max_retries=5)))


@pytest.mark.parametrize("kwargs", [{}, {"fallback": Fallback(on_failure="AUTOMATION_DENIED", max_retries=0)}])
def test_other_fallbacks_do_not_warn(kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _adapter.compile_pre_node(_node(**kwargs))
