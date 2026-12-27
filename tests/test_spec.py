"""A governance spec (vsl-core's vsl-governance.yaml) drives VSLToolGate:
Specification.compile() hands a decision point's gates to GoogleADKAdapter, and a
real ADK Runner runs them before the tool whose name is the decision point.

Uses vsl-core's own refund example spec (tests/spec/, copied unchanged).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("google.adk")

from google.adk.agents import LlmAgent  # noqa: E402

from vsl_core.exceptions import InvariantViolation  # noqa: E402
from vsl_core.ledger import Enforcement, VerbaLedger  # noqa: E402
from vsl_core.spec import build_spec  # noqa: E402

from vsl_google_adk import GoogleADKAdapter, VSLGateDenied, VSLToolGate  # noqa: E402

from .test_real_agent import ScriptedModel, _run, _runner  # noqa: E402

SPEC_DIR = Path(__file__).parent / "spec"


@pytest.fixture(scope="module")
def spec():
    sys.path.insert(0, str(SPEC_DIR))  # so the spec's "refund_rules:..." names import
    try:
        yield build_spec(SPEC_DIR / "refund-agent.yaml")
    finally:
        sys.path.remove(str(SPEC_DIR))


def _setup(spec, arguments: dict, decision_id: str):
    ledger = VerbaLedger()
    executed: list[float] = []

    def issue_refund(amount: float, customer_history: list[float]) -> str:
        """Issue a refund."""
        executed.append(amount)
        ledger.write_action(identity_key="refund-agent", action_name="issue_refund", decision_id=decision_id)
        return "ok"

    gates = spec.compile(GoogleADKAdapter(identity_key="refund-agent"), "issue_refund",
                         ledger=ledger, decision_id=decision_id)
    agent = LlmAgent(name="refund_agent", model=ScriptedModel(calls=[("issue_refund", arguments)]),
                     tools=[issue_refund], before_tool_callback=VSLToolGate({"issue_refund": gates}))
    return _runner(agent), ledger, executed, [name for name, _ in gates]


def _allowed(ledger):
    return [e.payload["allowed"] for e in ledger.store.all_entries() if "allowed" in e.payload]


def test_spec_gates_come_in_spec_order(spec):
    assert _setup(spec, {}, "d0")[3] == ["refund-cap", "refund-within-history"]


async def test_allowed_by_every_spec_gate(spec):
    runner, ledger, executed, _ = _setup(spec, {"amount": 60, "customer_history": [40, 80]}, "d1")
    await _run(runner)
    assert executed == [60]
    assert ledger.enforcement("d1") == Enforcement.BEFORE_ACTION
    assert _allowed(ledger) == [True, True]


async def test_denied_by_the_spec_pre_node(spec):
    runner, ledger, executed, _ = _setup(spec, {"amount": 100, "customer_history": [40, 80]}, "d2")
    with pytest.raises(VSLGateDenied) as info:
        await _run(runner)
    assert executed == []
    assert not isinstance(info.value.denial, InvariantViolation)
    assert _allowed(ledger) == [True, False]


async def test_blocked_by_the_spec_invariant(spec):
    runner, ledger, executed, _ = _setup(spec, {"amount": 600, "customer_history": [400]}, "d3")
    with pytest.raises(VSLGateDenied) as info:
        await _run(runner)
    assert executed == []
    assert info.value.denial.invariant_name == "refund-cap"
    assert _allowed(ledger) == [False]
