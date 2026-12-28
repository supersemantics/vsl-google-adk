# Changelog

What changed in each release, and why. Newest first.

## 0.1.0 (2026-12-29): first version

**Added:** `GoogleADKAdapter`, a vsl-core `VSLAdapter` that passes `run_conformance_suite`;
`VSLToolGate`, an ADK `before_tool_callback` that runs compiled gates before named tools; and
`VSLToolGatePlugin`, which applies the same gate to every agent a runner reaches.

- **Abort by default.** Answering an ADK before-tool callback with a dict only hands the model an
  error and the run ends normally, which is fail-open for a governance gate. `on_denial="abort"`
  raises `VSLGateDenied` out of `runner.run_async(...)`. `on_denial="return_to_model"` answers with
  an error instead.
- **`find_gate_error()`.** ADK wraps what a plugin raises in a `RuntimeError`; this returns the
  `VSLGateDenied` inside it.
- **Fail-closed on gate errors.** A gate that raises anything else gives `VSLGateError` (abort) or an
  error response (return to model). A rule must return `True` or `False`, checked with vsl-core's own
  `require_bool`; anything else is a gate error.
- **Several gates per tool**, in order, first denial wins; accepts the `(name, gate)` pairs
  `Specification.compile()` returns, so a vsl-core governance spec drives the gate directly.
- **Gates get a copy of the arguments**, so a gate cannot change what the tool receives.

**Demo:** `demo/` runs Google's open-source small business loan agent without and with VSL, offline.

Tested with vsl-core 0.6.0 against google-adk 1.38.0 and 1.40.0 (Python 3.10), 2.0.0 and 2.9.2
(Python 3.11) and 2.17.1 (Python 3.11 and 3.13). The tests pin the ADK behaviour the README relies
on: plugins run before agent callbacks, a turn's tool calls start together, and before 2.8.0 the
synchronous `runner.run()` loses the exception.
