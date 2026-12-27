"""VSLToolGate and VSLToolGatePlugin: apply compiled VSL gates before a Google ADK
tool call runs.

vsl-core does not intercept anything on its own: a compiled gate only ever
raises or returns, on demand, when called. This module is that call site for
Google's Agent Development Kit. ADK awaits the before-tool callbacks
immediately before the tool would run, so the gate completes strictly before
the guarded tool's side effect (F1 pre-commitment).

Two ways to register the same gate
----------------------------------
``VSLToolGate`` is an agent callback. It covers the one agent it is set on:

    LlmAgent(..., before_tool_callback=[other_callback, VSLToolGate({...})])

``VSLToolGatePlugin`` wraps a VSLToolGate as a runner-wide plugin. It covers
every agent the runner reaches:

    App(name=..., root_agent=..., plugins=[VSLToolGatePlugin(VSLToolGate({...}))])

Ordering: ADK runs all plugins before any agent callback. An agent callback can
still rewrite the arguments after the plugin's gate has passed them. Put
VSLToolGate last in ``before_tool_callback`` where an agent does that.

How a denial reaches your code
------------------------------
A before-tool callback that returns a dict does not stop the run: the tool does
not run, but the model is handed the dict as the tool's response, may retry or
carry on, and the run ends normally. For an enforcement layer that is fail-open
at the level of the run.

So by default (``on_denial="abort"``) a denial raises ``VSLGateDenied`` out of
``runner.run_async(...)``, carrying the gate's ``AutomationDeniedException`` (or
the more specific ``InvariantViolation``) as ``.denial`` and ``__cause__``.

ADK wraps anything a *plugin* raises in a ``RuntimeError``. With
VSLToolGatePlugin, use ``find_gate_error()`` to get the VSLGateDenied back:

    except Exception as error:
        gate_error = find_gate_error(error)
        if gate_error is None:
            raise

``on_denial="return_to_model"`` returns ``{"error": reason}`` instead: the model
is told and the run continues. The tool still never runs, but your code is not
told about the denial.

If a gate itself fails (a monitor that raises something other than a denial),
the gate fails closed in both modes: ``"abort"`` raises ``VSLGateError`` chained
to the error, ``"return_to_model"`` answers with an error. The tool never runs
unguarded.

The module still imports without google-adk, so the gate logic can be unit
tested alone.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, Union

from vsl_core.conformance.protocol import CompiledGate
from vsl_core.exceptions import AutomationDeniedException

try:
    from google.adk.plugins.base_plugin import BasePlugin as _BasePlugin
except ImportError:  # allow tests to import this module without google-adk

    class _BasePlugin:  # type: ignore[no-redef]
        """Stand-in for google.adk's BasePlugin when google-adk is absent."""

        def __init__(self, name: str) -> None:
            self.name = name


OnDenial = Literal["abort", "return_to_model"]
_ON_DENIAL_VALUES = ("abort", "return_to_model")

# A tool's gates: one compiled gate, a list of them, or the (name, gate) pairs
# vsl_core.spec's Specification.compile() returns for a decision point.
GateSpec = Union[CompiledGate, Sequence[Union[CompiledGate, "tuple[str, CompiledGate]"]]]

# (tool, args, tool_context) -> what the gates evaluate.
CandidateInputFn = Callable[[Any, "dict[str, Any]", Any], Any]


class VSLGateError(Exception):
    """A VSL gate failed (not a denial) and the tool was not run unguarded.

    The gate's own error is ``original_exception`` and ``__cause__``.
    ``tool_name`` is the tool that did not run.
    """

    def __init__(self, error: Exception, tool_name: str | None = None) -> None:
        super().__init__(error, tool_name)
        self.original_exception = error
        self.tool_name = tool_name

    def __str__(self) -> str:
        return (
            f"VSL gate for '{self.tool_name}' failed; not running the tool unguarded: "
            f"{self.original_exception}"
        )


class VSLGateDenied(VSLGateError):
    """A VSL gate denied a tool call and the run was aborted, fail-closed.

    ``denial`` is the gate's own ``AutomationDeniedException`` (or the more
    specific ``InvariantViolation``); it is also ``__cause__`` and
    ``original_exception``. ``tool_name`` is the tool that was not run.
    """

    def __init__(self, denial: AutomationDeniedException, tool_name: str | None = None) -> None:
        super().__init__(denial, tool_name)
        self.denial = denial

    def __str__(self) -> str:
        tool = f" '{self.tool_name}'" if self.tool_name else ""
        return f"VSL gate denied tool call{tool}: {self.denial}"


def find_gate_error(error: BaseException | None) -> VSLGateError | None:
    """The VSLGateError (or VSLGateDenied) behind `error`, or None.

    Follows ``__cause__`` and ``__context__``, so it sees through the
    ``RuntimeError`` ADK raises when a plugin raises. Returns `error` itself when
    it already is a VSLGateError.
    """
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        if isinstance(current, VSLGateError):
            return current
        seen.add(id(current))
        pending += [current.__context__, current.__cause__]
    return None


def tool_arguments(tool: Any, args: Any, tool_context: Any) -> dict[str, Any]:
    """The tool call's arguments as a plain dict: the default ``candidate_input_fn``.

    A deep copy, so a gate cannot change what the tool receives. Missing or
    non-dict arguments give ``{}``, so a monitor reading them fails closed.
    """
    return copy.deepcopy(dict(args)) if isinstance(args, Mapping) else {}


def _normalise(tool_name: str, gates: GateSpec) -> tuple[CompiledGate, ...]:
    items: Sequence[Any] = [gates] if callable(gates) else gates
    result: list[CompiledGate] = []
    for item in items:
        if isinstance(item, tuple) and len(item) == 2 and callable(item[1]):
            item = item[1]
        if not callable(item):
            raise TypeError(f"Gate for tool '{tool_name}' is not callable: {item!r}.")
        result.append(item)
    if not result:
        raise ValueError(f"Tool '{tool_name}' has an empty gate list; leave it out to keep it ungated.")
    return tuple(result)


class VSLToolGate:
    """ADK ``before_tool_callback`` that applies VSL gates before tools run.

    ``gates_by_tool_name`` maps a tool name to its gates: one compiled gate, a
    list of them (run in order, the first denial wins), or the (name, gate)
    pairs ``vsl_core.spec``'s ``Specification.compile()`` returns. Tools not in
    the mapping pass through ungated.

    ``candidate_input_fn(tool, args, tool_context)`` builds what the gates
    evaluate; it defaults to ``tool_arguments``.

    On denial the tool never runs. What the caller sees depends on
    ``on_denial`` (see the module docstring).
    """

    def __init__(
        self,
        gates_by_tool_name: Mapping[str, GateSpec],
        *,
        candidate_input_fn: CandidateInputFn | None = None,
        on_denial: OnDenial = "abort",
    ) -> None:
        if on_denial not in _ON_DENIAL_VALUES:
            raise ValueError(f"on_denial must be one of {_ON_DENIAL_VALUES}, got {on_denial!r}.")
        if not gates_by_tool_name:
            raise ValueError("gates_by_tool_name is empty: VSLToolGate would gate nothing.")
        self._gates = {tool: _normalise(tool, gates) for tool, gates in gates_by_tool_name.items()}
        self._extract = candidate_input_fn or tool_arguments
        self._on_denial = on_denial

    @property
    def gated_tools(self) -> frozenset[str]:
        return frozenset(self._gates)

    async def __call__(self, tool: Any, args: dict[str, Any], tool_context: Any) -> dict[str, Any] | None:
        """Gate the tool call. ADK awaits this before the tool runs; None lets it run."""
        tool_name = getattr(tool, "name", None)
        gates = self._gates.get(tool_name) if tool_name is not None else None
        if gates is None:
            return None

        try:
            candidate = self._extract(tool, args, tool_context)
            for gate in gates:
                await gate(candidate)
        except AutomationDeniedException as denial:
            if self._on_denial == "abort":
                raise VSLGateDenied(denial, tool_name) from denial
            reason = getattr(denial, "reason", None) or denial
            return {"error": f"DENIED: {reason}"}
        except Exception as error:
            if self._on_denial == "abort":
                raise VSLGateError(error, tool_name) from error
            return {"error": f"VSL gate for '{tool_name}' failed; the tool was not run."}

        # Only reached if every gate returned normally (F1 pre-commitment).
        return None


class VSLToolGatePlugin(_BasePlugin):
    """Applies a VSLToolGate to every agent a Runner reaches, as an ADK plugin.

    ADK wraps what a plugin raises in a ``RuntimeError``; ``find_gate_error()``
    returns the VSLGateDenied inside it.
    """

    def __init__(self, gate: VSLToolGate, *, name: str = "vsl-tool-gate") -> None:
        if not isinstance(gate, VSLToolGate):
            raise TypeError(f"gate must be a VSLToolGate, got {gate!r}.")
        if not name:
            raise ValueError("name must be a non-empty string.")
        super().__init__(name=name)
        self.gate = gate

    async def before_tool_callback(
        self, *, tool: Any, tool_args: dict[str, Any], tool_context: Any
    ) -> dict[str, Any] | None:
        return await self.gate(tool, tool_args, tool_context)
