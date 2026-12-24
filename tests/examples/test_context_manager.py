"""The example context manager keeps no state but the messages."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

import pytest

_PATH = Path(__file__).parents[2] / "docs/examples/context-manager/context_manager.py"


@pytest.fixture(scope="module")
def manager() -> ModuleType:
    spec = importlib.util.spec_from_file_location("context_manager_example", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up here.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Conversation:
    """Plays Vibe: sends the messages, and records what the model's calls got."""

    def __init__(self, manager: ModuleType) -> None:
        self.manager = manager
        self.messages: list[dict[str, Any]] = []
        self._add(role="system", text="rules")

    def _add(self, **message: Any) -> None:
        self.messages.append({"index": len(self.messages), **message})

    def user(self, text: str) -> None:
        self._add(role="user", text=text)

    def call(self, name: str, arguments: dict[str, Any], text: str, ok: bool = True):
        call_id = f"call-{len(self.messages)}"
        call = {"id": call_id, "name": name, "arguments": arguments}
        self._add(role="assistant", text="", tool_calls=[call])
        self._add(
            role="tool",
            name=name,
            tool_call_id=call_id,
            outcome="success" if ok else "failure",
            text=text,
        )

    def edits(self, upto: int | None = None) -> list[dict[str, Any]]:
        return self.manager.transform_context(
            {
                "session_id": "s",
                "context_window": 1_000,
                "messages": self.messages[:upto],
            },
            "s",
        )["edits"]

    def compress(self, start: str, end: str, summary: str = "short") -> str:
        self.edits()
        arguments = {
            "ranges": [{"start": start, "end": end, "topic": "t", "summary": summary}]
        }
        result = self.manager.call_tool({
            "name": "compress",
            "arguments": arguments,
            "_meta": {"ai.mistral/session_id": "s"},
        })
        text = result["content"][0]["text"]
        self.call("mcp_context__compress", arguments, text, not result["isError"])
        return text


def _replaced(edits: list[dict[str, Any]]) -> list[tuple[int, int]]:
    return [(e["start"], e["end"]) for e in edits if e["type"] == "replace"]


@pytest.fixture
def conversation(manager: ModuleType) -> _Conversation:
    conversation = _Conversation(manager)
    conversation.user("first request")
    for number in range(3):  # messages 2-7
        conversation.call("bash", {"command": f"{number}"}, f"output {number} " * 40)
    conversation.user("second request")  # message 8
    return conversation


def test_blocks_follow_a_rewind_and_merge(conversation: _Conversation) -> None:
    assert conversation.compress("m2", "m4").startswith("Stored block b1")
    after_first = len(conversation.messages)
    assert _replaced(conversation.edits()) == [(2, 6)]

    assert conversation.compress("b1", "m6").startswith("Stored block b2")
    assert _replaced(conversation.edits()) == [(2, 8)]

    # The rewind drops the second call, and with it the merge.
    assert _replaced(conversation.edits(upto=after_first)) == [(2, 6)]


@pytest.mark.parametrize(
    ("start", "end", "summary", "reason"),
    [
        ("m2", "m8", "short", "current request"),
        ("m4", "m2", "short", "comes after"),
        ("m3", "m4", "short", "no 'm3'"),
        ("b1", "b1", "short", "no 'b1'"),
        ("m2", "m2", "long " * 200, "longer"),
    ],
)
def test_a_refused_range_leaves_the_context_alone(
    conversation: _Conversation, start: str, end: str, summary: str, reason: str
) -> None:
    assert reason in conversation.compress(start, end, summary)
    assert _replaced(conversation.edits()) == []


def test_what_is_sent_changes_only_when_the_model_compresses(
    conversation: _Conversation,
) -> None:
    """Growing the conversation never edits an earlier message differently:
    that is what keeps the provider's cached prefix, reminders included.
    """

    def by_place(edits: list[dict[str, Any]], upto: int) -> list[dict[str, Any]]:
        placed = [e for e in edits if e.get("index", e.get("start", 0)) < upto]
        return sorted(placed, key=lambda e: (e.get("index", e.get("start", 0)), str(e)))

    conversation.compress("m2", "m4")
    for number in range(30):
        before = conversation.edits()
        length = len(conversation.messages)
        conversation.call("bash", {"command": f"more {number}"}, "x" * 300)
        assert by_place(conversation.edits(), length) == by_place(before, length)
    assert "context is nearly full" in str(conversation.edits())


def test_a_repeated_result_is_dropped_only_with_a_compression(
    conversation: _Conversation,
) -> None:
    for _ in range(2):  # messages 9-12
        conversation.call("bash", {"command": "same"}, "same output " * 20)
    assert "set_tool_result" not in str(conversation.edits())

    conversation.compress("m2", "m6")

    dropped = [e for e in conversation.edits() if e["type"] == "set_tool_result"]
    assert [e["index"] for e in dropped] == [10]
