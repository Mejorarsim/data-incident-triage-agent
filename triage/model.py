"""The boundary between the agent loop and whichever model drives it.

The loop only knows the Model protocol below and a provider neutral
transcript. Each provider gets a small adapter that translates to and from
that transcript, so the loop and its tests never depend on one vendor.

Transcript items are plain dicts:

    {"role": "user", "content": "..."}
    {"role": "assistant", "text": "..." or None, "tool_calls": [{"id", "name", "arguments"}]}
    {"role": "tool", "call_id": "...", "name": "...", "content": "<json>"}
"""

import json
import os
from dataclasses import dataclass, field
from typing import Callable, Protocol


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class ModelTurn:
    tool_calls: list[ToolCall] = field(default_factory=list)
    text: str | None = None


class Model(Protocol):
    name: str

    def next_turn(self, system: str, transcript: list[dict], tools: list[dict]) -> ModelTurn:
        """Return the model's next move given everything said so far."""


class ScriptedModel:
    """A stand in that plays back fixed turns. Used by tests, needs no key.

    Each step is a ModelTurn, or a function of the transcript that returns
    one, for scripts that must react to a tool result. When the script runs
    out, the last step repeats.
    """

    def __init__(self, steps: list[ModelTurn | Callable[[list[dict]], ModelTurn]], name: str = "scripted"):
        self.name = name
        self._steps = steps
        self._position = 0

    def next_turn(self, system: str, transcript: list[dict], tools: list[dict]) -> ModelTurn:
        step = self._steps[min(self._position, len(self._steps) - 1)]
        self._position += 1
        return step(transcript) if callable(step) else step


def call(name: str, call_id: str | None = None, **arguments) -> ModelTurn:
    """Shorthand for a turn holding one tool call."""
    return ModelTurn([ToolCall(call_id or f"call_{name}", name, arguments)])


class OpenAIResponsesModel:
    """Adapter for the OpenAI Responses API with function tools.

    The application manages the loop: each request carries the whole input
    list, and every item the API returned (function calls and any reasoning
    items) is passed back unchanged on the next request.

    The key is read from the OPENAI_API_KEY environment variable by the
    OpenAI client. It is never written to a file by this project.
    """

    def __init__(self, model: str | None = None, client=None):
        self.name = model or os.environ.get("TRIAGE_MODEL", "")
        if not self.name:
            raise RuntimeError("Set TRIAGE_MODEL to the OpenAI model to use.")
        if client is None:
            from openai import OpenAI  # imported here so tests need no SDK

            client = OpenAI()
        self._client = client
        self._returned: list[list] = []  # raw output items, one list per assistant turn

    @staticmethod
    def _tools(tools: list[dict]) -> list[dict]:
        return [
            {"type": "function", "name": t["function"]["name"],
             "description": t["function"]["description"], "parameters": t["function"]["parameters"]}
            for t in tools
        ]

    def _input(self, transcript: list[dict]) -> list:
        items, turn = [], 0
        for entry in transcript:
            if entry["role"] == "user":
                items.append({"role": "user", "content": entry["content"]})
            elif entry["role"] == "assistant":
                items.extend(self._returned[turn])
                turn += 1
            else:
                items.append({"type": "function_call_output", "call_id": entry["call_id"], "output": entry["content"]})
        return items

    def next_turn(self, system: str, transcript: list[dict], tools: list[dict]) -> ModelTurn:
        response = self._client.responses.create(
            model=self.name, instructions=system, input=self._input(transcript), tools=self._tools(tools),
        )
        output = list(response.output)
        self._returned.append(output)
        calls = [
            ToolCall(item.call_id, item.name, json.loads(item.arguments or "{}"))
            for item in output if getattr(item, "type", None) == "function_call"
        ]
        return ModelTurn(calls, getattr(response, "output_text", None) or None)
