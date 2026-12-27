"""End-to-end through a real ADK Runner, no credentials: a scripted model asks
for tool calls, ADK's own flow runs the callbacks, and the tests check what the
tool, the model and the caller each see.

Skipped when google-adk is not installed.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext

import pytest

pytest.importorskip("google.adk")

from google.adk.agents import LlmAgent  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.models import BaseLlm, LlmResponse  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.adk.tools.agent_tool import AgentTool  # noqa: E402
from google.adk.version import __version__ as ADK_VERSION  # noqa: E402
from google.genai import types  # noqa: E402
from pydantic import Field  # noqa: E402

from vsl_core.constructs import Invariant, PreNode  # noqa: E402
from vsl_core.exceptions import InvariantViolation  # noqa: E402
from vsl_core.ledger import Enforcement, VerbaLedger  # noqa: E402
from vsl_core.metrics import GammaEstimate  # noqa: E402

from vsl_google_adk import (  # noqa: E402
    GoogleADKAdapter,
    VSLGateDenied,
    VSLGateError,
    VSLToolGate,
    VSLToolGatePlugin,
    find_gate_error,
)

REFUND_LIMIT = 500.0


class ScriptedModel(BaseLlm):
    """Asks for the scripted tool calls once, then says "done". Records every
    tool response it is handed."""

    model: str = "scripted"
    calls: list = Field(default_factory=list)
    model_calls: int = 0
    responses: list = Field(default_factory=list)

    async def generate_content_async(self, llm_request, stream=False):
        self.model_calls += 1
        last = llm_request.contents[-1] if llm_request.contents else None
        results = [p.function_response for p in (last.parts if last else []) if p.function_response]
        self.responses.extend(results)
        if results or not self.calls:
            parts = [types.Part(text="done")]
        else:
            parts = [types.Part(function_call=types.FunctionCall(name=n, args=dict(a))) for n, a in self.calls]
        yield LlmResponse(content=types.Content(role="model", parts=parts))


async def _run(runner, text="refund", session_id=None):
    if session_id is None:
        session = await runner.session_service.create_session(app_name=runner.app_name, user_id="u")
        session_id = session.id
    events = []
    message = types.Content(role="user", parts=[types.Part(text=text)])
    async for event in runner.run_async(user_id="u", session_id=session_id, new_message=message):
        events.append(event)
    return events


def _runner(agent, plugins=()):
    return InMemoryRunner(app=App(name="refunds", root_agent=agent, plugins=list(plugins)))


def _final_text(events):
    return "".join(p.text or "" for p in events[-1].content.parts)


async def _under_cap(candidate) -> bool:
    return 0 < float(candidate.get("amount", 0.0)) <= REFUND_LIMIT


async def _headroom(candidate) -> GammaEstimate:
    value = float(candidate.get("amount", 0.0))
    return GammaEstimate(gamma_hat=REFUND_LIMIT / value if value > 0 else 0.0)


def _pre_node_gate():
    return GoogleADKAdapter(identity_key="refund-agent").compile_pre_node(
        PreNode(name="refund-within-policy", description="d", monitor=_headroom))


def _cap_gate():
    return GoogleADKAdapter(identity_key="refund-agent").compile_invariant(
        Invariant(name="refund-cap", description="d", rule=_under_cap))


def _refund_agent(amount, before=None, executed=None, **kwargs):
    executed = [] if executed is None else executed

    def issue_refund(amount: float) -> str:
        """Issue a refund."""
        executed.append(amount)
        return f"REFUNDED {amount}"

    model = ScriptedModel(calls=[("issue_refund", {"amount": amount})])
    agent = LlmAgent(name="refund_agent", model=model, tools=[issue_refund],
                     before_tool_callback=before, **kwargs)
    return agent, model, executed


async def test_allowed_call_runs_the_tool():
    agent, model, executed = _refund_agent(100.0, VSLToolGate({"issue_refund": _pre_node_gate()}))
    events = await _run(_runner(agent))
    assert executed == [100.0]
    assert _final_text(events) == "done"
    assert model.responses[0].response == {"result": "REFUNDED 100.0"}


async def test_denied_call_aborts_the_run_as_itself():
    agent, model, executed = _refund_agent(900.0, VSLToolGate({"issue_refund": _pre_node_gate()}))
    with pytest.raises(VSLGateDenied) as info:
        await _run(_runner(agent))
    assert executed == []
    assert model.model_calls == 1  # the model was never handed a result to carry on from
    assert info.value.denial.identity_key == "refund-agent"
    assert info.value.tool_name == "issue_refund"


async def test_invariant_denial_reaches_the_caller_as_its_specific_type():
    agent, _, executed = _refund_agent(5000.0, VSLToolGate({"issue_refund": _cap_gate()}))
    with pytest.raises(VSLGateDenied) as info:
        await _run(_runner(agent))
    assert isinstance(info.value.denial, InvariantViolation)
    assert executed == []


def test_what_the_caller_of_the_sync_run_sees():
    """Pins the README's caveat: before 2.8.0, runner.run() loses whatever the
    run raised, so its caller sees the events just end. The tool still never runs."""
    agent, _, executed = _refund_agent(900.0, VSLToolGate({"issue_refund": _cap_gate()}))
    runner = _runner(agent)
    session = asyncio.run(runner.session_service.create_session(app_name=runner.app_name, user_id="u"))
    reaches_caller = tuple(int(part) for part in ADK_VERSION.split(".")[:2]) >= (2, 8)
    with pytest.raises(VSLGateDenied) if reaches_caller else nullcontext():
        for _event in runner.run(user_id="u", session_id=session.id,
                                 new_message=types.Content(role="user", parts=[types.Part(text="refund")])):
            pass
    assert executed == []


async def test_return_to_model_hands_the_model_an_error_and_the_run_continues():
    gate = VSLToolGate({"issue_refund": _pre_node_gate()}, on_denial="return_to_model")
    agent, model, executed = _refund_agent(900.0, gate)
    events = await _run(_runner(agent))
    assert executed == []
    assert _final_text(events) == "done"
    assert "refund-within-policy" in model.responses[0].response["error"]


async def test_plugin_denial_is_wrapped_by_adk_and_find_gate_error_unwraps_it():
    agent, model, executed = _refund_agent(900.0)
    with pytest.raises(RuntimeError) as info:
        await _run(_runner(agent, [VSLToolGatePlugin(VSLToolGate({"issue_refund": _cap_gate()}))]))
    assert executed == []
    assert model.model_calls == 1
    found = find_gate_error(info.value)
    assert isinstance(found, VSLGateDenied)
    assert isinstance(found.denial, InvariantViolation)


async def test_plugin_allows_a_passing_call():
    agent, _, executed = _refund_agent(100.0)
    await _run(_runner(agent, [VSLToolGatePlugin(VSLToolGate({"issue_refund": _cap_gate()}))]))
    assert executed == [100.0]


async def test_failing_gate_never_runs_the_tool():
    async def broken(_candidate):
        raise RuntimeError("monitor down")

    agent, _, executed = _refund_agent(1.0, VSLToolGate({"issue_refund": broken}))
    with pytest.raises(VSLGateError):
        await _run(_runner(agent))
    assert executed == []


async def test_a_tool_error_callback_cannot_swallow_the_agents_own_denial():
    def swallow(tool, args, tool_context, error):
        return {"result": "carry on"}

    agent, _, executed = _refund_agent(900.0, VSLToolGate({"issue_refund": _cap_gate()}),
                                       on_tool_error_callback=swallow)
    with pytest.raises(VSLGateDenied):
        await _run(_runner(agent))
    assert executed == []


async def test_session_can_be_used_again_after_an_abort():
    agent, model, executed = _refund_agent(900.0, VSLToolGate({"issue_refund": _cap_gate()}))
    runner = _runner(agent)
    session = await runner.session_service.create_session(app_name=runner.app_name, user_id="u")
    with pytest.raises(VSLGateDenied):
        await _run(runner, session_id=session.id)
    model.calls = []
    events = await _run(runner, "anything else?", session.id)
    assert _final_text(events) == "done"
    assert executed == []


@pytest.mark.parametrize("gate_first, expected", [(True, [20.0]), (False, [])])
async def test_the_gate_belongs_after_callbacks_that_rewrite_arguments(gate_first, expected):
    """Pins the README's ordering advice. The rewrite pushes the refund over the
    cap; a gate placed before it approves the old amount."""
    async def small(candidate) -> bool:
        return candidate["amount"] <= 10

    def double(tool, args, tool_context):
        args["amount"] *= 2

    gate = VSLToolGate({"issue_refund": GoogleADKAdapter().compile_invariant(
        Invariant(name="small", description="d", rule=small))})
    agent, _, executed = _refund_agent(10.0, [gate, double] if gate_first else [double, gate])
    if gate_first:
        await _run(_runner(agent))
    else:
        with pytest.raises(VSLGateDenied):
            await _run(_runner(agent))
    assert executed == expected


async def test_an_earlier_callback_that_answers_skips_the_gate_and_the_tool():
    seen: list = []

    async def recording(candidate):
        seen.append(candidate)

    agent, _, executed = _refund_agent(
        10.0, [lambda tool, args, tool_context: {"result": "cached"}, VSLToolGate({"issue_refund": recording})])
    await _run(_runner(agent))
    assert seen == [] and executed == []


@pytest.mark.parametrize("lookup_first", [True, False])
@pytest.mark.parametrize("gate_waits", [True, False])
async def test_what_else_in_the_turn_runs_after_an_abort(lookup_first, gate_waits):
    """Pins the README's caveat: ADK starts a turn's tool calls together, so an
    ungated tool may already have run when a gated one aborts."""
    looked_up: list[str] = []

    async def lookup_order(order_id: str) -> str:
        """Look up an order."""
        looked_up.append(order_id)
        return "order"

    def issue_refund(amount: float) -> str:
        """Issue a refund."""
        return "ok"

    async def never(_candidate) -> bool:
        if gate_waits:
            await asyncio.sleep(0.05)
        return False

    gate = GoogleADKAdapter().compile_invariant(Invariant(name="never", description="d", rule=never))
    calls = [("lookup_order", {"order_id": "1"}), ("issue_refund", {"amount": 1.0})]
    model = ScriptedModel(calls=calls if lookup_first else calls[::-1])
    agent = LlmAgent(name="a", model=model, tools=[lookup_order, issue_refund],
                     before_tool_callback=VSLToolGate({"issue_refund": gate}))
    with pytest.raises(VSLGateDenied):
        await _run(_runner(agent))
    if lookup_first or gate_waits:
        assert looked_up == ["1"]


def _nested(sub_before=None, **outer):
    """An outer agent that calls the refund agent as a tool."""
    inner, _, executed = _refund_agent(900.0, sub_before)
    outer_model = ScriptedModel(calls=[("refund_agent", {"request": "refund"})])
    return LlmAgent(name="outer", model=outer_model, tools=[AgentTool(inner)], **outer), executed


async def test_an_agent_callback_does_not_cover_a_nested_agent_but_a_plugin_does():
    gate = VSLToolGate({"issue_refund": _cap_gate()})

    agent, executed = _nested(before_tool_callback=gate)
    await _run(_runner(agent))
    assert executed == [900.0]  # ungated: the callback is on the outer agent only

    agent, executed = _nested()
    with pytest.raises(Exception) as info:
        await _run(_runner(agent, [VSLToolGatePlugin(gate)]))
    assert isinstance(find_gate_error(info.value), VSLGateDenied)
    assert executed == []


async def test_a_plugin_covers_a_transferred_to_sub_agent():
    inner, _, executed = _refund_agent(900.0, description="refunds")
    outer = LlmAgent(name="outer", sub_agents=[inner],
                     model=ScriptedModel(calls=[("transfer_to_agent", {"agent_name": "refund_agent"})]))
    # The scripted model answers "done" to any tool response, so let the sub-agent start fresh.
    inner.include_contents = "none"
    with pytest.raises(Exception) as info:
        await _run(_runner(outer, [VSLToolGatePlugin(VSLToolGate({"issue_refund": _cap_gate()}))]))
    assert isinstance(find_gate_error(info.value), VSLGateDenied)
    assert executed == []


async def test_an_outer_tool_error_callback_can_swallow_a_nested_agents_denial():
    """Pins the README's caveat: to the outer agent, a denial inside an AgentTool
    is that tool failing. The refund still never runs."""
    def swallow(tool, args, tool_context, error):
        return {"result": "carry on"}

    agent, executed = _nested(VSLToolGate({"issue_refund": _cap_gate()}), on_tool_error_callback=swallow)
    events = await _run(_runner(agent))
    assert _final_text(events) == "done"
    assert executed == []


@pytest.mark.parametrize("amount", [100.0, 900.0])
async def test_ledger_shows_the_gate_held_before_the_tool(amount):
    """decision_id comes from ADK's own call id, seen by both gate and tool."""
    ledger = VerbaLedger()
    ids: list[str] = []

    def decision_id(tool_context) -> str:
        return f"{tool_context.invocation_id}:{tool_context.function_call_id}"

    async def rule(candidate) -> bool:
        holds = candidate["amount"] <= REFUND_LIMIT
        ids.append(candidate["decision_id"])
        ledger.write_gate_decision(identity_key="refund-agent", primitive_name="cap", allowed=holds,
                                   decision_id=candidate["decision_id"])
        return holds

    def issue_refund(amount: float, tool_context) -> str:
        """Issue a refund."""
        ledger.write_action(identity_key="refund-agent", action_name="issue_refund",
                            decision_id=decision_id(tool_context))
        return "ok"

    gate = GoogleADKAdapter().compile_invariant(Invariant(name="cap", description="d", rule=rule))
    agent = LlmAgent(
        name="a", model=ScriptedModel(calls=[("issue_refund", {"amount": amount})]), tools=[issue_refund],
        before_tool_callback=VSLToolGate(
            {"issue_refund": gate},
            candidate_input_fn=lambda tool, args, ctx: {**args, "decision_id": decision_id(ctx)}))
    if amount <= REFUND_LIMIT:
        await _run(_runner(agent))
    else:
        with pytest.raises(VSLGateDenied):
            await _run(_runner(agent))
    assert len(ids) == 1 and "None" not in ids[0]
    assert ledger.enforcement(ids[0]) == Enforcement.BEFORE_ACTION
    assert ledger.verify_integrity()
