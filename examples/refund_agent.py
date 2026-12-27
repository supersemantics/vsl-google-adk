"""Refund agent gated by vsl-core through vsl-google-adk.

A Google ADK agent on Gemini with two VSL governance primitives wired as one
VSLToolGate. Every call the model makes to issue_refund is gated before the tool
runs:

- Invariant ("refund-hard-cap"): the amount must never exceed $1000.
- PreNode ("refund-within-budget"): the refund must leave headroom in the
  remaining daily budget. Its monitor returns budget / amount, a ratio where
  1.0 is break-even, and records every decision with write_gate_decision().

Both gates run before issue_refund, and the tool records itself with
write_action() under the same decision id (ADK's own id for the tool call), so
ledger.enforcement(decision_id) shows whether they held.

A denial aborts the run (VSLGateDenied), so this code sees it, and the model is
never handed a tool error to talk its way around.

Setup:
    pip install vsl-google-adk
    export GOOGLE_API_KEY=...        # or Vertex AI credentials
    export GEMINI_MODEL=...          # optional

Run:
    python examples/refund_agent.py
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.adk.tools import ToolContext
from google.genai import types

from vsl_core.constructs import Invariant, PreNode
from vsl_core.exceptions import InvariantViolation
from vsl_core.ledger import JsonlLedgerStore, LedgerEntryType, VerbaLedger
from vsl_core.metrics import ROBUST_GAMMA_DEFAULT_THRESHOLD, GammaEstimate

from vsl_google_adk import GoogleADKAdapter, VSLGateDenied, VSLToolGate, tool_arguments

AGENT_ID = "refund-agent"
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
HARD_CAP = 1000.0
DAILY_BUDGET_REMAINING = 500.0
BUDGET_GATE = "refund-within-budget"
CAP_GATE = "refund-hard-cap"

ledger = VerbaLedger(JsonlLedgerStore("refund-ledger.jsonl", fsync=True))
decisions: list[str] = []  # ids of the refund decisions made in the current request


def decision_id(tool_context: ToolContext) -> str:
    return f"{tool_context.invocation_id}:{tool_context.function_call_id}"


def candidate(tool: Any, args: dict[str, Any], tool_context: ToolContext) -> dict[str, Any]:
    """What the gates evaluate: the model's arguments plus the id of this decision."""
    decisions.append(decision_id(tool_context))
    return {**tool_arguments(tool, args, tool_context), "decision_id": decisions[-1]}


def issue_refund(amount: float, order_id: str, tool_context: ToolContext) -> str:
    """Issue a refund for an order.

    Args:
        amount: Refund amount in USD.
        order_id: The order to refund.
    """
    ledger.write_action(
        identity_key=AGENT_ID, action_name="issue_refund", decision_id=decision_id(tool_context)
    )
    return f"REFUNDED: ${amount:.2f} on order {order_id}"


async def budget_headroom(candidate: dict[str, Any]) -> GammaEstimate:
    amount = float(candidate.get("amount", 0.0))
    # Ratio where 1.0 is break-even; 0.0 for a missing or bad amount, so the gate fails closed.
    estimate = GammaEstimate(gamma_hat=DAILY_BUDGET_REMAINING / amount if amount > 0 else 0.0)
    ledger.write_gate_decision(
        identity_key=AGENT_ID,
        primitive_name=BUDGET_GATE,                     # must equal the PreNode's name
        estimate=estimate,
        gamma_threshold=ROBUST_GAMMA_DEFAULT_THRESHOLD,  # must equal the PreNode's threshold
        decision_id=candidate["decision_id"],
    )
    return estimate


async def under_hard_cap(candidate: dict[str, Any]) -> bool:
    holds = 0.0 < float(candidate.get("amount", 0.0)) <= HARD_CAP
    ledger.write_gate_decision(
        identity_key=AGENT_ID, primitive_name=CAP_GATE, allowed=holds, decision_id=candidate["decision_id"]
    )
    return holds


def build_agent() -> LlmAgent:
    adapter = GoogleADKAdapter(identity_key=AGENT_ID)
    cap_gate = adapter.compile_invariant(Invariant(
        name=CAP_GATE,
        description=f"Amount must never exceed ${HARD_CAP:.0f}.",
        rule=under_hard_cap,
    ))
    budget_gate = adapter.compile_pre_node(PreNode(
        name=BUDGET_GATE,
        description="A refund must leave headroom in the remaining daily budget.",
        monitor=budget_headroom,
        gamma_threshold=ROBUST_GAMMA_DEFAULT_THRESHOLD,
    ))
    return LlmAgent(
        name="refund_agent",
        model=MODEL,
        instruction="You are a refund agent. Always call issue_refund to process refund requests.",
        tools=[issue_refund],
        # Gates run in list order before every issue_refund call: hard cap -> budget -> tool.
        before_tool_callback=VSLToolGate(
            {"issue_refund": [cap_gate, budget_gate]}, candidate_input_fn=candidate
        ),
    )


def record_denial(denied: VSLGateDenied) -> None:
    """A denial is drift as far as audit() is concerned: record the block (PRE_NODE)
    and, for a hard-cap breach, the Terminal State it ends in, as vsl-core's
    check_decision() does. audit() then still lists the VERIFICATION and the
    human-authorised transition a reviewer owes."""
    ledger.write(
        LedgerEntryType.PRE_NODE,
        identity_key=AGENT_ID,
        decision_id=decisions[-1],
        payload={"escalated_to": "refund-approvers", "reason": denied.denial.reason},
    )
    if isinstance(denied.denial, InvariantViolation):
        ledger.write(
            LedgerEntryType.TERMINAL,
            identity_key=AGENT_ID,
            decision_id=decisions[-1],
            payload={"terminal_state": "refund-escalated", "reason": denied.denial.reason},
        )


async def main() -> None:
    runner = InMemoryRunner(agent=build_agent(), app_name="refunds")

    for request in (
        "Refund $250 on order A-100.",    # within budget: refunded
        "Refund $480 on order B-200.",    # 500/480 = 1.04, not above 1.1: denied
        "Refund $5000 on order C-300.",   # above the hard cap: blocked
    ):
        decisions.clear()
        print(f"\nUser: {request}")
        session = await runner.session_service.create_session(app_name="refunds", user_id="demo")
        message = types.Content(role="user", parts=[types.Part(text=request)])
        try:
            async for event in runner.run_async(user_id="demo", session_id=session.id, new_message=message):
                if event.is_final_response() and event.content:
                    print("Agent:", "".join(part.text or "" for part in event.content.parts or []))
        except VSLGateDenied as denied:
            kind = "BLOCKED (hard cap)" if isinstance(denied.denial, InvariantViolation) else "DENIED (budget)"
            print(f"  {kind}: {denied.denial.reason}")
            record_denial(denied)
        for decision in decisions:
            print(f"  Enforcement: {ledger.enforcement(decision).value}")

    print("\nLedger intact:", ledger.verify_integrity())


if __name__ == "__main__":
    asyncio.run(main())
