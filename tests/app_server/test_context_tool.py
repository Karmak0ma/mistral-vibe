"""What a context tool may do to a request, and what its failures cost."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter
import pytest

from mistralai_vibe_local_harness.protocol import JsonObject, RustMessage
from mistralai_vibe_local_harness.vibe._context_tool import (
    ContextEditError,
    ContextToolProjector,
    ContextToolRequest,
    apply_context_edits,
    describe_messages,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPNormalizedResult,
    MCPRuntimeFailure,
)


def _text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def _messages() -> list[RustMessage]:
    return TypeAdapter(list[RustMessage]).validate_python([
        {"role": "system", "content": [_text("rules")]},
        {"role": "user", "content": [_text("do it")]},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "content": [{"type": "text", "text": "private"}]},
                {
                    "type": "tool_call",
                    "id": "a",
                    "name": "bash",
                    "arguments": {
                        "type": "json",
                        "raw": '{"command":"ls"}',
                        "value": {"command": "ls"},
                    },
                },
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "a",
            "name": "bash",
            "outcome": "success",
            "content": [
                _text("files"),
                {"type": "image", "data": "AAAA", "mimeType": "image/png"},
            ],
        },
        {"role": "user", "content": [_text("next")]},
    ])


def test_the_view_names_reasoning_and_images_never_sends_them() -> None:
    view = describe_messages(_messages())

    assert view[2] == {
        "index": 2,
        "role": "assistant",
        "text": "",
        "tool_calls": [{"id": "a", "name": "bash", "arguments": {"command": "ls"}}],
    }
    assert isinstance(view[3], dict)
    assert view[3]["text"] == "files\n[image]"


def test_edits_change_the_request_and_not_the_context() -> None:
    messages = _messages()
    untouched = [message.model_copy(deep=True) for message in messages]

    edited = apply_context_edits(
        messages,
        {
            "edits": [
                {"type": "replace", "start": 2, "end": 4, "text": "listed the files"},
                {"type": "append", "index": 1, "text": "[m1]"},
                {"type": "append", "index": 4, "text": "[m4]"},
            ]
        },
    )

    assert [
        (view["role"], view["text"], view.get("context"))
        for view in describe_messages(edited)
        if isinstance(view, dict)
    ] == [
        ("system", "rules", None),
        ("user", "do it\n[m1]", None),
        ("user", "listed the files", True),
        ("user", "next\n[m4]", None),
    ]
    assert messages == untouched


def test_a_reply_keeps_its_reasoning_and_order_when_edited() -> None:
    edited = apply_context_edits(
        _messages(),
        {
            "edits": [
                {
                    "type": "set_reply",
                    "index": 2,
                    "text": "[m2]",
                    "arguments": {"a": {"command": "[removed]"}},
                },
                {"type": "insert", "index": 5, "text": "a reminder"},
            ]
        },
    )

    # The text comes before the call: after it, a provider would take the reply
    # for one to go on with.
    assert [part["type"] for part in edited[2].model_dump()["content"]] == [
        "reasoning",
        "text",
        "tool_call",
    ]
    reply, reminder = describe_messages(edited)[2], describe_messages(edited)[-1]
    assert isinstance(reply, dict) and isinstance(reminder, dict)
    assert reply["text"] == "[m2]"
    assert reply["tool_calls"] == [
        {"id": "a", "name": "bash", "arguments": {"command": "[removed]"}}
    ]
    assert reminder["text"] == "a reminder"


@pytest.mark.parametrize(
    ("edits", "reason"),
    [
        ([{"type": "replace", "start": 0, "end": 2, "text": "x"}], "system prompt"),
        ([{"type": "replace", "start": 1, "end": 3, "text": "x"}], "separates"),
        ([{"type": "replace", "start": 3, "end": 5, "text": "x"}], "separates"),
        ([{"type": "replace", "start": 4, "end": 9, "text": "x"}], "does not exist"),
        (
            [
                {"type": "replace", "start": 1, "end": 4, "text": "x"},
                {"type": "replace", "start": 2, "end": 5, "text": "y"},
            ],
            "overlap",
        ),
        (
            [
                {"type": "replace", "start": 4, "end": 5, "text": "x"},
                {"type": "append", "index": 4, "text": "y"},
            ],
            "also replaced",
        ),
        ([{"type": "append", "index": 2, "text": "x"}], "is a reply"),
        ([{"type": "insert", "index": 3, "text": "x"}], "separates"),
        ([{"type": "insert", "index": 0, "text": "x"}], "nothing can be inserted"),
        (
            [
                {"type": "replace", "start": 1, "end": 4, "text": "x"},
                {"type": "insert", "index": 2, "text": "y"},
            ],
            "also replaced",
        ),
        ([{"type": "set_reply", "index": 1, "text": "x"}], "not a reply"),
        ([{"type": "set_reply", "index": 2, "arguments": {"b": {}}}], "no tool call"),
        ([{"type": "append", "index": -1, "text": "x"}], "does not exist"),
        ([{"type": "set_tool_result", "index": 1, "text": "x"}], "not a tool result"),
        ([{"type": "drop", "index": 1}], "edits.0"),
        (None, "edits"),
    ],
)
def test_an_edit_that_would_break_the_request_is_refused(
    edits: object, reason: str
) -> None:
    with pytest.raises(ContextEditError, match=reason):
        apply_context_edits(_messages(), {"edits": edits})


def _request(turn_id: str) -> ContextToolRequest:
    return ContextToolRequest("session", turn_id, "model", 1000)


@pytest.mark.asyncio
async def test_a_failing_tool_rests_until_the_next_turn_and_is_told_once() -> None:
    calls = 0

    async def broken(_arguments: JsonObject) -> MCPNormalizedResult:
        nonlocal calls
        calls += 1
        raise MCPRuntimeFailure("mcp_timeout", "MCP call timed out")

    async def working(_arguments: JsonObject) -> MCPNormalizedResult:
        edit = {"type": "append", "index": 1, "text": "[m1]"}
        return MCPNormalizedResult(structured_content={"edits": [edit]})

    projector = ContextToolProjector(lambda: [("broken", broken), ("ok", working)])
    messages = _messages()

    told = []
    for _ in range(5):
        sent, failures = await projector.project(_request("turn-1"), messages)
        # One server's failure does not cost the other's edits.
        assert sent[1] != messages[1]
        told.extend(failure.server_name for failure in failures)
    assert (calls, told) == (3, ["broken"])

    _, failures = await projector.project(_request("turn-2"), messages)
    assert (calls, len(failures)) == (4, 1)
