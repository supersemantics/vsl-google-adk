"""BEFORE: Google's small business loan agent, exactly as it ships.

An orchestrator calls four sub-agents as tools: document extraction, underwriting,
pricing, then the loan decision. This file only loads the code in upstream/ and,
for an offline run, swaps the cloud services for the stand-ins in offline.py.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "upstream" / "small-business-loan-agent"))

# Upstream refuses to import without these. In an offline run nothing connects with them.
os.environ.setdefault("MODEL_NAME", "gemini-3.8-flash")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "offline-demo")

from google.adk.apps import App  # noqa: E402
from google.cloud import firestore  # noqa: E402

from offline import InMemoryFirestore, ScriptedJudge, ScriptedModel, Step  # noqa: E402

firestore.Client = InMemoryFirestore  # the demo never needs a real database

import app.callbacks.after_agent_callback.callback as judge_callback  # noqa: E402
from app.agent import app as upstream_app  # noqa: E402
from app.agent import root_agent  # noqa: E402

AGENTS = {root_agent.name: root_agent,
          **{tool.agent.name: tool.agent for tool in root_agent.tools if hasattr(tool, "agent")}}


def use_script(steps: dict[str, list[Step]], verdicts: list[bool]) -> None:
    """Run every agent, and upstream's judge, from a scenario's script instead of Gemini."""
    for name, agent in AGENTS.items():
        agent.model = ScriptedModel(steps.get(name, []))
    judge_callback.Client = ScriptedJudge(verdicts)


def build_app() -> App:
    return upstream_app
