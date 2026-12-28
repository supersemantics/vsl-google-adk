# vsl-google-adk

A [Google Agent Development Kit](https://adk.dev/) (`google-adk`) adapter for [vsl-core](https://github.com/supersemantics/VSL-Core): implements `vsl_core.conformance.protocol.VSLAdapter` and provides `VSLToolGate`, a before-tool callback that gates tool calls an agent makes before they fire.

Requires vsl-core 0.6 and google-adk 1.38 or later (1.x and 2.x).

Is:

- A `VSLAdapter` implementation (`GoogleADKAdapter`) that passes `vsl_core.conformance.suite.run_conformance_suite` with an empty result.
- `VSLToolGate`, a `before_tool_callback` that awaits the compiled gates before the tool runs, so each gate completes strictly before the guarded tool's side effect (F1 pre-commitment), and makes a denial abort the run fail-closed.
- `VSLToolGatePlugin`, the same gate as an ADK plugin, covering every agent a runner reaches.
- A home for vsl-core governance specs: `Specification.compile()` hands a decision point's gates straight to `VSLToolGate`.

Is not:

- A replacement for `vsl-core`: the PreNode/Invariant/Fallback/TerminalState constructs, the ledger and the governance vocabulary all live there. This package only compiles and wires them into ADK.
- Automatic interception. The gate must be set on an agent or added to an app's plugins.
- A gate on tools that run inside the model, such as Gemini's built-in Google Search and code execution. ADK runs no tool callback for those.

## See the difference

[demo/](https://github.com/supersemantics/vsl-google-adk/tree/HEAD/demo) runs Google's own open-source loan agent twice, without and with VSL. When the model skips the approval step, or marks an ineligible $700,000 loan as eligible, the original approves the loan. The VSL version stops before the decision is recorded. It runs offline, with no Google account.

## Install

```bash
pip install vsl-google-adk
```

This installs vsl-core (`super-semantics-vsl`, imported as `vsl_core`) and `google-adk` with it. From a local clone of this repo: `pip install -e ".[dev]"`.

ADK uses Gemini by default; any ADK model works.

## Usage

```python
import asyncio

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types

from vsl_core.constructs import PreNode
from vsl_core.ledger import VerbaLedger
from vsl_core.metrics import ROBUST_GAMMA_DEFAULT_THRESHOLD, GammaEstimate
from vsl_google_adk import GoogleADKAdapter, VSLGateDenied, VSLToolGate

REFUND_LIMIT = 500.0
REFUND_GATE = "refund-within-policy"
ledger = VerbaLedger()

def issue_refund(amount: float) -> str:
    """Issue a refund.

    Args:
        amount: Refund amount in USD.
    """
    return f"Refunded {amount}"

async def refund_headroom(candidate) -> GammaEstimate:
    amount = float(candidate.get("amount", 0.0))
    # A ratio where 1.0 is break-even; 0.0 for a missing amount, so the gate fails closed.
    estimate = GammaEstimate(gamma_hat=REFUND_LIMIT / amount if amount > 0 else 0.0)
    ledger.write_gate_decision(
        identity_key="refund-agent",
        primitive_name=REFUND_GATE,
        estimate=estimate,
        gamma_threshold=ROBUST_GAMMA_DEFAULT_THRESHOLD,
    )
    return estimate

gate = GoogleADKAdapter(identity_key="refund-agent").compile_pre_node(PreNode(
    name=REFUND_GATE,
    description="Refunds must stay comfortably inside the policy limit.",
    monitor=refund_headroom,
    gamma_threshold=ROBUST_GAMMA_DEFAULT_THRESHOLD,
))

agent = LlmAgent(
    name="refund_agent",
    model="gemini-3.5-flash",
    instruction="Use issue_refund to process refund requests.",
    tools=[issue_refund],
    before_tool_callback=VSLToolGate({"issue_refund": gate}),
)

async def main():
    runner = InMemoryRunner(agent=agent, app_name="refunds")
    session = await runner.session_service.create_session(app_name="refunds", user_id="u1")
    message = types.Content(role="user", parts=[types.Part(text="Refund 900 to order 1234")])
    try:
        async for event in runner.run_async(user_id="u1", session_id=session.id, new_message=message):
            ...
    except VSLGateDenied as denied:
        print(f"Refund denied before it ran: {denied.denial.reason}")

asyncio.run(main())
```

`compile_invariant` works the same way with an `Invariant`. Its denial carries the more specific `InvariantViolation` as `denied.denial`.

`VSLToolGate` takes a mapping from tool name to gates. Tools not in the mapping pass through ungated, so the name must match the tool's ADK name exactly. A tool can have one gate or a list of them; they run in list order and the first denial wins:

```python
VSLToolGate({"issue_refund": [cap_gate, budget_gate], "email_customer": recipient_gate})
```

## One agent, or every agent

An ADK callback belongs to one agent. It does not cover that agent's sub-agents, or an agent it calls through `AgentTool`. To gate a tool wherever it is called, wrap the gate in a plugin:

```python
from google.adk.apps import App
from vsl_google_adk import VSLToolGatePlugin, find_gate_error

app = App(name="refunds", root_agent=agent,
          plugins=[VSLToolGatePlugin(VSLToolGate({"issue_refund": gate}))])
runner = InMemoryRunner(app=app)

try:
    async for event in runner.run_async(...):
        ...
except Exception as error:
    denied = find_gate_error(error)
    if denied is None:
        raise
    print(denied)
```

ADK wraps anything a plugin raises in a `RuntimeError`, so `except VSLGateDenied` does not catch a plugin's denial. `find_gate_error()` returns the `VSLGateDenied` or `VSLGateError` inside, or `None` when the error is something else. An `AgentTool` created with `include_plugins=False` is not covered.

## Order matters when callbacks rewrite arguments

ADK callbacks may change a tool's arguments, and the gate only sees the arguments as they are when it runs:

- In a `before_tool_callback` list, put `VSLToolGate` last, after anything that rewrites arguments.
- ADK runs all plugins before any agent callback. If an agent has a callback that rewrites a gated tool's arguments, a plugin gate has already approved the old ones. Set `VSLToolGate` on that agent too, last in its list.

A callback or plugin that answers the call itself, by returning a dict, skips the later ones. The gate then does not run, and neither does the tool.

## How a denial reaches your code

Returning a dict from a before-tool callback does not stop the run. The tool does not run, but the model is handed the dict as the tool's response, may retry or carry on, and the run ends normally, so your code never learns about the denial. For a governance gate that is fail-open at the level of the run.

So by default (`on_denial="abort"`) a denial raises `VSLGateDenied` out of `runner.run_async(...)`. `denied.denial` is the gate's `AutomationDeniedException` or `InvariantViolation` (also the exception's `__cause__`), and `denied.tool_name` is the tool that did not run. The model is not called again in that run, and the session can be used again afterwards. ADK 2.x also logs the denial with a full traceback at `ERROR` level, as it does for any exception that ends a run.

Two places can still hide a denial from your code. The gated tool never runs in either:

- **`runner.run()` before google-adk 2.8.0.** The synchronous runner loses whatever the run raised, and its events just end. Use `run_async()`, or google-adk 2.8.0 or later.
- **An agent inside an `AgentTool`.** To the outer agent, the denial is that tool failing. An `on_tool_error_callback` there, or a plugin that handles tool errors such as ADK's reflect-and-retry plugin, can answer it and carry on.

`on_denial="return_to_model"` answers with `{"error": "DENIED: ..."}` instead: the model gets the reason and the run continues. The tool still never runs. Use it only when you want the model to explain the refusal or take another route, knowing your code is not told.

A gate that fails for another reason (a monitor raising `RuntimeError`, say) raises `VSLGateError` in `"abort"` mode and answers with an error in `"return_to_model"` mode, so the tool never runs unguarded. `VSLGateDenied` is a subclass of `VSLGateError`, so `except VSLGateError` catches both.

## What else in the turn runs

When the model asks for several tools in one turn, each gated tool's gates still run before that tool. ADK starts the turn's tool calls together, so an ungated tool in the same turn may already have run, or be part-way through, when a gated one aborts. ADK has no setting to run them one at a time. If a tool must not run beside a denied one, gate it too.

## Using a governance spec

vsl-core's `vsl-governance.yaml` names decision points and the gates on each. Name a decision point after the tool it guards, and `Specification.compile()` gives you its gates, in the spec's order, ready for `VSLToolGate`:

```python
from vsl_core.spec import build_spec

spec = build_spec("refund-agent.yaml")
gates = spec.compile(GoogleADKAdapter(identity_key="refund-agent"), "issue_refund",
                     ledger=ledger, decision_id=lambda candidate: candidate["decision_id"])
agent = LlmAgent(..., before_tool_callback=VSLToolGate(
    {"issue_refund": gates}, candidate_input_fn=with_decision_id))  # see the next section
```

With `ledger=`, vsl-core records every gate decision itself, so the rule and monitor functions stay pure. `tests/test_spec.py` runs vsl-core's own refund example spec through a real agent.

## One decision id for the gate and the tool

`candidate_input_fn(tool, args, tool_context)` builds what the gates evaluate. By default it is `tool_arguments`, a copy of the arguments. ADK gives every tool call an id, and both the gate and the tool can read it, so use it to group a decision's ledger records:

```python
def decision_id(tool_context):
    return f"{tool_context.invocation_id}:{tool_context.function_call_id}"

def with_decision_id(tool, args, tool_context):
    return {**tool_arguments(tool, args, tool_context), "decision_id": decision_id(tool_context)}

def issue_refund(amount: float, tool_context: ToolContext) -> str:
    """Issue a refund."""
    ledger.write_action(identity_key="refund-agent", action_name="issue_refund",
                        decision_id=decision_id(tool_context))
    ...
```

`ledger.enforcement(decision_id)` then returns `BEFORE_ACTION`, `AFTER_ACTION` or `NOT_OBSERVED`, computed from the order of the records.

## Writing gate values honestly

vsl-core never measures Gamma: your monitor computes `gamma_hat` and the gate only compares it, passing when it is strictly above `max(threshold, 1 + delta_estimation_error)`.

- Build it as a ratio where 1.0 is break-even: a limit divided by the requested amount, a judge's score divided by its break-even score.
- Return `0.0` when the input is missing or unreadable, so the gate fails closed.
- Never pass a raw 0–1 confidence, or a confidence the model supplies in the tool's own arguments.
- Keep thresholds above 1.0 (`ROBUST_GAMMA_HIGH_STAKES_THRESHOLD`, 1.2, for payments, medical and legal actions). For a rule that must never be broken, use an `Invariant`.

## `VSLToolGate` doesn't consume `Fallback`

A `PreNode`'s `Fallback` is policy data only here: on denial `VSLToolGate` acts once, immediately, with no retry loop. `compile_pre_node` warns (`UserWarning`) when a `Fallback` asks for retries, so this can't be silently assumed. A Fallback that denies at once (`on_failure="AUTOMATION_DENIED"` or `max_retries=0`) is what `VSLToolGate` does anyway, so it compiles without a warning.

## Recording decisions: the ledger doesn't write itself

Nothing in this package writes to a `VerbaLedger`. That is the application's choice, and vsl-core's conformance contract forbids an adapter from making it. Either pass `ledger=` to `Specification.compile()`, or record each gate's decision from inside its monitor or rule with `write_gate_decision()`, as in the usage example above:

- For a PreNode, pass the monitor's `GammaEstimate` and the PreNode's `gamma_threshold`. `allowed` is then computed with the same check the gate makes, and a contradiction is refused.
- For an Invariant, pass `allowed=holds`.
- Pass a `decision_id` to group a decision's records.

A denied gate's record flags drift, so follow it from your `except VSLGateDenied` block with a `PRE_NODE` entry (the block) and, for an Invariant, the `TERMINAL` entry it ends in, as `examples/refund_agent.py` does. `ledger.audit()` then still lists the `VERIFICATION` and human-authorised transition a reviewer owes. An agent with no ledger calls produces working gates and no audit trail, and this package won't warn you.

`VerbaLedger` accepts any `LedgerStore`: `JsonlLedgerStore` for a local append-only file, or the optional immudb store in vsl-core.

## Example

`examples/refund_agent.py` runs a Gemini-backed refund agent with a hard-cap Invariant and a budget PreNode on `issue_refund`, three requests (allowed, denied, blocked), and prints each decision's enforcement and the ledger's integrity.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The tests need no Google credentials: `tests/test_real_agent.py` and `tests/test_spec.py` drive a real ADK `Runner` with a scripted model. ADK's live (bidirectional streaming) mode is not tested.

## License

Apache License 2.0. See [LICENSE](https://github.com/supersemantics/vsl-google-adk/blob/HEAD/LICENSE).
