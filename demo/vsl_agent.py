"""AFTER: the same loan agent with VSL gates and a Verba Ledger. Nothing else changes.

The gates are added as one plugin on the App. That matters here: the tool that
records the decision, finalize_loan_decision, belongs to a sub-agent the
orchestrator calls through AgentTool, and a plugin covers that sub-agent too.
"""

from __future__ import annotations

from typing import Any

from google.adk.apps import App
from google.adk.plugins.base_plugin import BasePlugin

from vsl_core.constructs import Invariant, TerminalState
from vsl_core.ledger import LedgerEntryType, VerbaLedger

from vsl_google_adk import GoogleADKAdapter, VSLGateDenied, VSLToolGate, VSLToolGatePlugin

import original_agent
import policy

AGENT_ID = "small-business-loan-agent"
HUMAN_APPROVAL = TerminalState(name="awaiting-loan-approval",
                               description="No loan decision is made until a person approves the priced terms.")
CREDIT_REVIEW = TerminalState(name="credit-review",
                              description="The file doesn't match the bank's rules; a credit officer must review it.")


class LoanGovernance:
    """The gates for one App, and why each one decided what it did."""

    def __init__(self, ledger: VerbaLedger) -> None:
        self.ledger = ledger
        self.adapter = GoogleADKAdapter(identity_key=AGENT_ID)
        self.last: tuple[str, str, str] | None = None  # (decision id, rule, reason)

    def rule(self, name: str, description: str, check: Any, terminal: TerminalState) -> Any:
        """A policy check as a vsl-core Invariant that records its own decision."""
        async def holds(facts: dict[str, Any]) -> bool:
            try:
                result, reason = check(facts)
            except Exception as error:  # unreadable records fail closed, with a reason
                result, reason = False, f"could not check: {error!r}"
            self.last = (facts["decision_id"], name, reason)
            self.ledger.write_gate_decision(identity_key=AGENT_ID, primitive_name=name, allowed=result,
                                            decision_id=facts["decision_id"], extra_payload={"detail": reason})
            return result

        return self.adapter.compile_invariant(
            Invariant(name=name, description=description, rule=holds, on_violation=terminal))

    def gates(self) -> VSLToolGate:
        return VSLToolGate({
            # The orchestrator handing over to the decision agent.
            "LoanDecisionAgent": self.rule(
                "human-approved-terms", "A person approved the loan after seeing its price.",
                policy.human_approved, HUMAN_APPROVAL),
            # The decision agent recording the decision.
            "finalize_loan_decision": [
                self.rule("eligibility-matches-rules", "The recorded eligibility is what the bank's rules give.",
                          policy.eligibility_matches_rules, CREDIT_REVIEW),
                self.rule("terms-match-pricing", "The recorded terms are what the pricing tool calculated.",
                          policy.terms_match_pricing, CREDIT_REVIEW),
            ],
        }, candidate_input_fn=facts)

    def record_denial(self, denied: VSLGateDenied) -> None:
        """The block, and the Terminal State it ends in. ledger.audit() then keeps the
        review open until a person signs it off."""
        decision, _, reason = self.last
        payload = {"reason": denied.denial.reason, "detail": reason}
        self.ledger.write(LedgerEntryType.PRE_NODE, identity_key=AGENT_ID, decision_id=decision,
                          payload={"escalated_to": "credit-officers", **payload})
        self.ledger.write(LedgerEntryType.TERMINAL, identity_key=AGENT_ID, decision_id=decision,
                          payload={"terminal_state": denied.denial.terminal_state_name, **payload})


def decision_id(tool_context: Any) -> str:
    return f"{tool_context.invocation_id}:{tool_context.function_call_id}"


def facts(tool: Any, args: dict[str, Any], tool_context: Any) -> dict[str, Any]:
    """What the rules read: the agents' recorded outputs and the conversation, not the model's word."""
    return {"state": tool_context.state.to_dict(), "events": list(tool_context.session.events),
            "decision_id": decision_id(tool_context)}


class ActionRecorder(BasePlugin):
    """Writes an ACTION record when a gated tool has run, so the ledger can show the order."""

    def __init__(self, ledger: VerbaLedger, tools: frozenset[str]) -> None:
        super().__init__(name="ledger-action-recorder")
        self.ledger, self.tools = ledger, tools

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result) -> None:
        if tool.name in self.tools:
            self.ledger.write_action(identity_key=AGENT_ID, action_name=tool.name,
                                     decision_id=decision_id(tool_context))


def build_app(governance: LoanGovernance) -> App:
    upstream = original_agent.build_app()
    gate = governance.gates()
    return App(name=upstream.name, root_agent=upstream.root_agent,
               plugins=[VSLToolGatePlugin(gate), ActionRecorder(governance.ledger, gate.gated_tools)])
