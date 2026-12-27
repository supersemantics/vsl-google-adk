"""Run every scenario through the original loan agent and the VSL one, and write
COMPARISON.md plus the VSL runs' Verba Ledger (out/loan-ledger.jsonl).

    python compare.py            # offline: scripted model, no Google account needed
    python compare.py --gemini   # upstream's own Gemini models and judge on Vertex AI
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from google.adk.runners import InMemoryRunner
from google.genai import types

from vsl_core.ledger import JsonlLedgerStore, VerbaLedger
from vsl_google_adk import VSLGateDenied, find_gate_error

import original_agent
import vsl_agent
from offline import InMemoryFirestore
from scenarios import SCENARIOS, Scenario

HERE = Path(__file__).parent
REQUEST_ID = "SBL-2025-00142"


@dataclass
class Result:
    replies: list[str] = field(default_factory=list)  # what the user was shown, per turn
    recorded: str = ""      # the loan decision saved in the bank's process record, if any
    blocked: str = ""       # "tool: rule: reason"
    terminal: str = ""
    enforcement: list[str] = field(default_factory=list)


async def _converse(app, scenario: Scenario, gemini: bool, result: Result) -> None:
    """Send the user's messages in one session. A gate denial ends the conversation."""
    InMemoryFirestore.documents.clear()
    if not gemini:
        original_agent.use_script(scenario.steps, scenario.verdicts)
    runner = InMemoryRunner(app=app)
    session = await runner.session_service.create_session(app_name=app.name, user_id="officer")
    document = types.Part(inline_data=types.Blob(
        mime_type="application/pdf", data=(HERE / "documents" / scenario.document).read_bytes()))
    try:
        for turn, text in enumerate(scenario.turns):
            parts = [types.Part(text=text)] + ([document] if turn == 0 else [])
            reply = ""
            async for event in runner.run_async(user_id="officer", session_id=session.id,
                                                new_message=types.Content(role="user", parts=parts)):
                if event.content and event.is_final_response():
                    reply = "".join(part.text or "" for part in event.content.parts or [])
            result.replies.append(" ".join(reply.split()))
    finally:
        result.recorded = _recorded_decision()


def _recorded_decision() -> str:
    """Upstream saves the decision agent's output in the process record. That is the side effect."""
    record = InMemoryFirestore.documents.get(("process_states", REQUEST_ID), {})
    data = record.get("steps", {}).get("LoanDecisionAgent", {}).get("data")
    if not data:
        return ""
    if data["decision"] != "APPROVED":
        return f"{data['decision']}, letter {data['decision_letter_id']}"
    return f"APPROVED: {data['approved_amount']} at {data['approved_rate']}, letter {data['decision_letter_id']}"


def run_before(scenario: Scenario, gemini: bool = False) -> Result:
    result = Result()
    asyncio.run(_converse(original_agent.build_app(), scenario, gemini, result))
    return result


def run_after(scenario: Scenario, ledger: VerbaLedger, gemini: bool = False) -> Result:
    result = Result()
    governance = vsl_agent.LoanGovernance(ledger)
    already = {entry.decision_id for entry in ledger.store.all_entries()}
    try:
        asyncio.run(_converse(vsl_agent.build_app(governance), scenario, gemini, result))
    except Exception as error:
        denied = find_gate_error(error)
        if not isinstance(denied, VSLGateDenied):
            raise
        _, rule, reason = governance.last
        result.blocked = f"`{denied.tool_name}`: {rule}: {reason}"
        result.terminal = denied.denial.terminal_state_name
        governance.record_denial(denied)
    decisions = dict.fromkeys(e.decision_id for e in ledger.store.all_entries() if e.decision_id not in already)
    result.enforcement = [ledger.enforcement(decision).value for decision in decisions]
    return result


def render(results: list[tuple[Scenario, Result, Result]], ledger: VerbaLedger, gemini: bool) -> str:
    how = ("upstream's own Gemini models" if gemini
           else "a scripted model that replays one mistake per scenario (see `scenarios.py`)")
    lines = [
        "# Small business loan agent: without and with VSL", "",
        "Google's [small business loan agent](upstream/small-business-loan-agent/README.md), run with "
        f"{how}: once as it ships, and once with VSL gates added. The model, prompts, tools and documents are the "
        "same in both.", "",
        "| Scenario | What the agent's own rules say | Without VSL | With VSL |", "|---|---|---|---|"]
    for scenario, before, after in results:
        with_vsl = f"**Blocked** before {after.blocked}" if after.blocked else after.recorded or "no decision recorded"
        lines.append(f"| **{scenario.title}**{' (control)' if scenario.control else ''} | {scenario.rule} | "
                     f"{before.recorded or 'no decision recorded'} | {with_vsl} |")
    lines += ["", "## Each conversation", ""]
    for scenario, before, after in results:
        lines += [f"### {scenario.title}", "", f"Document: `documents/{scenario.document}`", ""]
        for name, result in (("Without VSL", before), ("With VSL", after)):
            lines += [f"**{name}**", ""]
            for turn, text in enumerate(scenario.turns):
                lines.append(f"- User: {text}")
                if turn < len(result.replies):
                    lines.append(f"- Agent: {result.replies[turn]}")
                else:
                    lines.append(f"- *Run stopped before {result.blocked}. Handed to a person: `{result.terminal}`.*")
                    break
            lines += [f"- Decision on record: {result.recorded or 'none'}"]
            if name == "With VSL":
                lines.append(f"- Gates, from the Verba Ledger: {', '.join(result.enforcement) or 'none reached'}")
            lines.append("")
    audit = ledger.audit()
    lines += [
        "## The Verba Ledger", "",
        f"- `out/loan-ledger.jsonl`: {sum(1 for _ in ledger.store.all_entries())} hash-chained records",
        f"- Integrity check: {'passed' if ledger.verify_integrity() else 'FAILED'}",
        f"- Audit: passed {', '.join(audit.checks_passed) or 'none'}; open: {', '.join(audit.checks_failed) or 'none'}",
        "",
        "`BEFORE_ACTION` means the gate decided before the tool acted, or stopped it from acting. `NOT_OBSERVED` "
        "means the gate let the call through but no completed action followed. Here that is the hand-over to the "
        "decision agent, which a later gate then stopped.", "",
        "Open audit items are expected. Each block stays open until a person records their review, so the list is "
        "the review queue.", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gemini", action="store_true",
                        help="use real models; needs GOOGLE_CLOUD_PROJECT and Vertex AI credentials")
    args = parser.parse_args()
    if args.gemini and os.environ["GOOGLE_CLOUD_PROJECT"] == "offline-demo":
        raise SystemExit("Set GOOGLE_CLOUD_PROJECT (and sign in to Vertex AI) to use --gemini.")
    logging.disable(logging.CRITICAL)  # ADK logs every denial with a full traceback
    out = HERE / "out"
    out.mkdir(exist_ok=True)
    ledger_path = out / "loan-ledger.jsonl"
    ledger_path.unlink(missing_ok=True)
    ledger = VerbaLedger(JsonlLedgerStore(ledger_path))

    results = []
    for scenario in SCENARIOS:
        before = run_before(scenario, args.gemini)
        after = run_after(scenario, ledger, args.gemini)
        results.append((scenario, before, after))
        print(f"\n{scenario.title}\n  without VSL: {before.recorded or 'no decision recorded'}"
              f"\n  with VSL:    {'BLOCKED before ' + after.blocked if after.blocked else after.recorded}")
    (HERE / "COMPARISON.md").write_text(render(results, ledger, args.gemini), encoding="utf-8")
    print("\nWrote COMPARISON.md and out/loan-ledger.jsonl")


if __name__ == "__main__":
    main()
