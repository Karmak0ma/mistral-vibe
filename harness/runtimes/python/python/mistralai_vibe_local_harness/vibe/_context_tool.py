"""Let an MCP server's *context tool* rewrite what the agent model is sent.

A user names one tool of a stdio MCP server as its ``context_tool``. Before each
agent model call the Runtime calls that tool with the request's messages, and
the tool answers with edits. The Session's history is never touched: the edits
apply to the outgoing request only, so rewind, fork, export and compaction
still see every message.

Two choices keep a context tool honest and simple to write:

- It receives a flat view of the messages, not the Harness protocol, so its
  contract does not change when that protocol does.
- It returns edits by message index, not a new message list. A message no edit
  names goes out exactly as it was, with its images and the provider's signed
  reasoning, which never have to make the trip to the tool and back.

A context tool needs no storage of its own. An index names the same message in
every request until a compaction rebuilds the history, and the calls the model
made to the server's other tools are in the messages too. What the tool decided
can therefore be worked out again from the messages, which is what makes it
follow a rewind or a fork without being told.

Any failure sends the request as it was: a context tool can make a request
smaller, never stop one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import logging
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from mistralai_vibe_local_harness.protocol import (
    JsonObject,
    RustAssistantMessage,
    RustAssistantPart,
    RustContentBlock,
    RustJsonToolArguments,
    RustMessage,
    RustModelToolCallPart,
    RustReasoningPart,
    RustSystemMessage,
    RustTextContentBlock,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPNormalizedResult,
    MCPRuntimeFailure,
)

logger = logging.getLogger(__name__)

# How long the model waits for one call. The pool enforces it rather than this
# module: a call abandoned here would keep the server's queue busy behind it.
CONTEXT_TOOL_TIMEOUT_S: Final = 15.0
# After this many failures in a row the tool is left alone until the next Turn,
# so a hung server costs a Turn a bounded wait and not one per model call.
_MAX_FAILURES_PER_TURN: Final = 3

type ContextToolCall = Callable[[JsonObject], Awaitable[MCPNormalizedResult]]


class ContextEditError(ValueError):
    """The edits a context tool returned do not fit the request."""


class _Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _ReplaceEdit(_Edit):
    """Send ``text`` in place of the messages from ``start`` up to ``end``."""

    type: Literal["replace"]
    start: int
    end: int
    text: str = Field(min_length=1)


class _InsertEdit(_Edit):
    """Send one more message with ``text`` before message ``index``."""

    type: Literal["insert"]
    index: int
    text: str = Field(min_length=1)


class _AppendEdit(_Edit):
    """Add ``text`` to the end of the system prompt, a user message or a tool result."""

    type: Literal["append"]
    index: int
    text: str = Field(min_length=1)


class _ToolResultEdit(_Edit):
    """Send ``text`` as the content of a tool result."""

    type: Literal["set_tool_result"]
    index: int
    text: str = Field(min_length=1)


class _ReplyEdit(_Edit):
    """Send other text, or other arguments of some tool calls, for a reply."""

    type: Literal["set_reply"]
    index: int
    text: str | None = None
    # By tool call id; a call not named keeps its arguments.
    arguments: dict[str, JsonObject] = Field(default_factory=dict)


class _ContextToolAnswer(BaseModel):
    # A later Vibe may read more fields; an older one ignores them.
    model_config = ConfigDict(extra="ignore", strict=True)

    edits: list[
        Annotated[
            _ReplaceEdit | _InsertEdit | _AppendEdit | _ToolResultEdit | _ReplyEdit,
            Field(discriminator="type"),
        ]
    ]
    # Shown to the user, not to the model.
    notices: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)


def describe_messages(messages: Sequence[RustMessage]) -> list[JsonValue]:
    """The messages as a context tool reads them; ``index`` is what edits name.

    Reasoning is left out, and a block that is not text is named, not sent: a
    tool that only edits by index needs neither, and images would dominate the
    payload.
    """
    described: list[JsonValue] = []
    for index, message in enumerate(messages):
        view: JsonObject = {"index": index, "role": message.role}
        match message:
            case RustSystemMessage() | RustUserMessage():
                view["text"] = _text(message.content)
                if isinstance(message, RustUserMessage) and message.context:
                    # Injected by Vibe, not typed by the user.
                    view["context"] = True
            case RustToolMessage():
                view["text"] = _text(message.content)
                view["name"] = message.name
                view["tool_call_id"] = message.tool_call_id
                view["outcome"] = message.outcome
            case RustAssistantMessage():
                calls = [
                    part
                    for part in message.content
                    if isinstance(part, RustModelToolCallPart)
                ]
                view["text"] = _text([
                    part
                    for part in message.content
                    if not isinstance(part, RustModelToolCallPart | RustReasoningPart)
                ])
                view["tool_calls"] = [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": call.arguments.value
                        if isinstance(call.arguments, RustJsonToolArguments)
                        else None,
                    }
                    for call in calls
                ]
        described.append(view)
    return described


def _text(content: Sequence[RustContentBlock]) -> str:
    return "\n".join(
        block.text if isinstance(block, RustTextContentBlock) else f"[{block.type}]"
        for block in content
    )


def read_context_answer(answer: object) -> _ContextToolAnswer:
    try:
        return _ContextToolAnswer.model_validate(answer)
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ContextEditError(f"{where or 'answer'}: {first['msg']}") from error


def apply_context_edits(
    messages: Sequence[RustMessage], answer: object
) -> list[RustMessage]:
    """``messages`` with the edits of ``answer``, a context tool's answer.

    All or nothing: one edit that does not fit refuses the answer, since the
    others may only make sense with it. Providers reject a request whose tool
    calls and results do not pair up, so a replaced range must hold a tool call
    together with all its results.
    """
    edits = read_context_answer(answer).edits
    edited = list(messages)
    replaced: dict[int, _ReplaceEdit] = {}
    covered: set[int] = set()
    for edit in edits:
        if not isinstance(edit, _ReplaceEdit):
            continue
        _check_range(messages, edit)
        span = range(edit.start, edit.end)
        if not covered.isdisjoint(span):
            raise ContextEditError(f"replaced ranges overlap at {edit.start}")
        covered.update(span)
        replaced[edit.start] = edit
    inserted: dict[int, list[RustMessage]] = {}
    for edit in edits:
        if isinstance(edit, _ReplaceEdit):
            continue
        if isinstance(edit, _InsertEdit):
            _check_insert(messages, edit, covered, replaced)
            inserted.setdefault(edit.index, []).append(_context_message(edit.text))
            continue
        if not 0 <= edit.index < len(messages):
            raise ContextEditError(f"message {edit.index} does not exist")
        if edit.index in covered:
            raise ContextEditError(f"message {edit.index} is also replaced")
        edited[edit.index] = _edited_message(edited[edit.index], edit)

    result: list[RustMessage] = []
    for index, message in enumerate(edited):
        result.extend(inserted.get(index, ()))
        if (replacement := replaced.get(index)) is not None:
            result.append(_context_message(replacement.text))
        elif index not in covered:
            result.append(message)
    result.extend(inserted.get(len(edited), ()))
    return result


def _context_message(text: str) -> RustUserMessage:
    # A context message, so nothing downstream takes it for a request the user
    # made.
    return RustUserMessage(content=[RustTextContentBlock(text=text)], context=True)


def _check_insert(
    messages: Sequence[RustMessage],
    edit: _InsertEdit,
    covered: set[int],
    replaced: Mapping[int, _ReplaceEdit],
) -> None:
    index = edit.index
    # Not before message 0 either: the system prompt comes first.
    if not 0 < index <= len(messages):
        raise ContextEditError(f"nothing can be inserted at {index}")
    if index in covered and index not in replaced:
        raise ContextEditError(f"message {index} is also replaced")
    if index < len(messages) and isinstance(messages[index], RustToolMessage):
        raise ContextEditError(
            f"an insert at {index} separates a tool call from its results"
        )


def _check_range(messages: Sequence[RustMessage], edit: _ReplaceEdit) -> None:
    if not 0 <= edit.start < edit.end <= len(messages):
        raise ContextEditError(f"range {edit.start}-{edit.end} does not exist")
    if any(
        isinstance(message, RustSystemMessage)
        for message in messages[edit.start : edit.end]
    ):
        raise ContextEditError("the system prompt cannot be replaced")
    # Results follow their call directly, so a range splits a pair exactly when
    # a tool result is the first message in it or the first one after it.
    if any(
        index < len(messages) and isinstance(messages[index], RustToolMessage)
        for index in (edit.start, edit.end)
    ):
        raise ContextEditError(
            f"range {edit.start}-{edit.end} separates a tool call from its results"
        )


def _edited_message(
    message: RustMessage, edit: _AppendEdit | _ToolResultEdit | _ReplyEdit
) -> RustMessage:
    if isinstance(edit, _ReplyEdit):
        if not isinstance(message, RustAssistantMessage):
            raise ContextEditError(f"message {edit.index} is not a reply")
        return _edited_reply(message, edit)
    text = RustTextContentBlock(text=edit.text)
    if isinstance(edit, _ToolResultEdit):
        if not isinstance(message, RustToolMessage):
            raise ContextEditError(f"message {edit.index} is not a tool result")
        return message.model_copy(update={"content": [text]})
    if isinstance(message, RustAssistantMessage):
        raise ContextEditError(f"message {edit.index} is a reply: use set_reply")
    return message.model_copy(update={"content": [*message.content, text]})


def _edited_reply(message: RustAssistantMessage, edit: _ReplyEdit) -> RustMessage:
    """``message`` with other text or arguments; its reasoning stays as it was.

    The text goes where the reply's first text was. A reply that had none gets
    it before its first tool call: providers take a reply that ends with text
    after a call for one the model should go on with.
    """
    unknown = set(edit.arguments) - {
        part.id for part in message.content if isinstance(part, RustModelToolCallPart)
    }
    if unknown:
        raise ContextEditError(
            f"message {edit.index} has no tool call {sorted(unknown)[0]}"
        )
    content: list[RustAssistantPart] = []
    text = edit.text
    has_text = any(isinstance(part, RustTextContentBlock) for part in message.content)
    for part in message.content:
        if isinstance(part, RustModelToolCallPart):
            if text and not has_text:
                content.append(RustTextContentBlock(text=text))
                text = None
            if (value := edit.arguments.get(part.id)) is not None:
                # Sorted: a stored session gives the keys back in another order,
                # and the same edit must give the same bytes after a restart.
                raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
                arguments = RustJsonToolArguments(raw=raw, value=value)
                part = part.model_copy(update={"arguments": arguments})
        elif isinstance(part, RustTextContentBlock) and edit.text is not None:
            if text:
                content.append(part.model_copy(update={"text": text}))
                text = None
            continue
        content.append(part)
    if text and not has_text:
        content.append(RustTextContentBlock(text=text))
    if not content:
        raise ContextEditError(f"message {edit.index} would be empty")
    return message.model_copy(update={"content": content})


@dataclass(frozen=True, slots=True)
class ContextToolRequest:
    """What a context tool is told about the request besides its messages."""

    session_id: str
    turn_id: str | None
    model: str
    context_window: int | None
    # What the provider reported for the last agent call, reply included.
    context_tokens: int | None = None
    provider: str | None = None
    cwd: str | None = None


@dataclass(frozen=True, slots=True)
class ContextToolNotice:
    """What the user is shown about a context tool."""

    server_name: str
    text: str
    status: Literal["ok", "warning"]


class ContextToolProjector:
    """Runs a Session's context tools on each agent request.

    ``tools`` is read per request, so a reload that adds, removes or disables a
    server applies to the next model call.
    """

    def __init__(self, tools: Callable[[], Sequence[tuple[str, ContextToolCall]]]):
        self._tools = tools
        self._turn_id: str | None = None
        self._failures: dict[str, int] = {}

    async def project(
        self, request: ContextToolRequest, messages: list[RustMessage]
    ) -> tuple[list[RustMessage], list[ContextToolNotice]]:
        """The messages to send, and what to tell the user.

        A server's failure is told once a Turn: the rest of the Turn's model
        calls would only repeat it.
        """
        if request.turn_id != self._turn_id:
            self._turn_id = request.turn_id
            self._failures.clear()
        told: list[ContextToolNotice] = []
        for server_name, call in self._tools():
            failures = self._failures.get(server_name, 0)
            if failures >= _MAX_FAILURES_PER_TURN:
                continue
            try:
                messages, notices = await self._run(call, request, messages)
            except (
                ContextEditError,
                MCPRuntimeFailure,
            ) as error:
                reason = str(error) or type(error).__name__
                logger.warning("Context tool of %s failed: %s", server_name, reason)
                self._failures[server_name] = failures + 1
                if failures == 0:
                    told.append(
                        ContextToolNotice(
                            server_name,
                            "The context tool failed, so the request was sent "
                            f"without its edits: {reason}",
                            "warning",
                        )
                    )
            else:
                told.extend(
                    ContextToolNotice(server_name, notice, "ok") for notice in notices
                )
                self._failures.pop(server_name, None)
        return messages, told

    @staticmethod
    async def _run(
        call: ContextToolCall, request: ContextToolRequest, messages: list[RustMessage]
    ) -> tuple[list[RustMessage], list[str]]:
        result = await call({
            "session_id": request.session_id,
            "turn_id": request.turn_id,
            "model": request.model,
            "context_window": request.context_window,
            "context_tokens": request.context_tokens,
            "provider": request.provider,
            "cwd": request.cwd,
            "messages": describe_messages(messages),
        })
        if result.is_error:
            detail = " ".join(str(block.get("text", "")) for block in result.content)
            raise ContextEditError(detail.strip() or "the tool returned an error")
        answer = result.structured_content
        return (
            apply_context_edits(messages, answer),
            read_context_answer(answer).notices,
        )


__all__ = [
    "CONTEXT_TOOL_TIMEOUT_S",
    "ContextEditError",
    "ContextToolCall",
    "ContextToolNotice",
    "ContextToolProjector",
    "ContextToolRequest",
    "apply_context_edits",
    "describe_messages",
    "read_context_answer",
]
