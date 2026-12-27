"""Stand-ins so the upstream loan agent runs on a laptop with no Google Cloud account.

- InMemoryFirestore replaces the Firestore client upstream saves its process state in.
- ScriptedModel replaces Gemini: it replays the steps a scenario gives each agent.
- ScriptedJudge replaces the model call inside upstream's LLM-as-judge callback.

Everything else that runs is upstream's own code.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from google.adk.models import BaseLlm, LlmResponse
from google.cloud import firestore
from google.genai import types
from pydantic import PrivateAttr


class InMemoryFirestore:
    """The part of firestore.Client that upstream's ProcessStateService uses."""

    documents: dict[tuple[str, str], dict] = {}  # shared, as upstream makes a client per call

    def __init__(self, **_: Any) -> None:
        self._path: tuple[str, ...] = ()

    def collection(self, name: str) -> InMemoryFirestore:
        return self._at(name)

    def document(self, name: str) -> InMemoryFirestore:
        return self._at(name)

    def _at(self, name: str) -> InMemoryFirestore:
        child = InMemoryFirestore()
        child._path = (*self._path, name)
        return child

    def set(self, data: dict) -> None:
        self.documents[self._path] = {key: _stored(value) for key, value in data.items()}

    def update(self, data: dict) -> None:
        for dotted, value in data.items():
            *parents, last = dotted.split(".")
            target = self.documents[self._path]
            for parent in parents:
                target = target.setdefault(parent, {})
            if isinstance(value, firestore.ArrayUnion):
                target[last] = target.get(last, []) + list(value.values)
            else:
                target[last] = _stored(value)

    def get(self) -> SimpleNamespace:
        data = copy.deepcopy(self.documents.get(self._path))
        return SimpleNamespace(exists=data is not None, to_dict=lambda: data)


def _stored(value: Any) -> Any:
    return datetime.now(UTC) if value is firestore.SERVER_TIMESTAMP else copy.deepcopy(value)


@dataclass
class Call:
    """The model asks for a tool."""

    tool: str
    args: dict = field(default_factory=dict)


@dataclass
class CopyResult:
    """The model answers with the last tool result, as its output schema asks, except for
    any values it gets wrong."""

    wrong: dict = field(default_factory=dict)


Step = Call | CopyResult | Mapping | str


class ScriptedModel(BaseLlm):
    """Replays one agent's steps, in order. A dict is structured output; a str is a reply."""

    model: str = "scripted"
    _steps: list = PrivateAttr(default_factory=list)

    def __init__(self, steps: list[Step]) -> None:
        super().__init__()
        self._steps = list(steps)

    async def generate_content_async(self, llm_request, stream=False):
        step = self._steps.pop(0)
        if isinstance(step, Call):
            part = types.Part(function_call=types.FunctionCall(name=step.tool, args=dict(step.args)))
        elif isinstance(step, CopyResult):
            result = llm_request.contents[-1].parts[-1].function_response.response
            part = types.Part(text=json.dumps({**result, **step.wrong}))
        else:
            part = types.Part(text=step if isinstance(step, str) else json.dumps(step))
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


class ScriptedJudge:
    """Stands in for the google.genai Client in upstream's judge. Give it the verdict for each turn."""

    def __init__(self, verdicts: list[bool]) -> None:
        self._verdicts = list(verdicts)
        self.aio = SimpleNamespace(models=self)

    def __call__(self, **_: Any) -> ScriptedJudge:  # upstream calls Client(project=..., location=...)
        return self

    async def generate_content(self, **_: Any) -> SimpleNamespace:
        valid = self._verdicts.pop(0)
        return SimpleNamespace(text=json.dumps({
            "is_valid": valid, "trajectory_correct": valid, "grounded_in_context": valid,
            "response_complete": True, "reasoning": "scripted"}))
