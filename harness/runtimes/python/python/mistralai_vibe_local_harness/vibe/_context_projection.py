"""Let the embedder rewrite what the model is sent.

Before each model call the Runtime gives its *context projections* a view of the
request's messages, and each answers with edits. The Session's history is never
touched: the edits apply to the outgoing request only, so rewind, fork and export
still see every message.

Two choices keep a projection safe and simple to write:

- It receives a flat view of the messages, not the Harness protocol, so its
  contract does not change when that protocol does.
- It returns edits by message index, not a new message list. A message no edit
  names goes out exactly as it was, with its images and the provider's signed
  reasoning, neither of which a projection could copy.

Any failure sends the request without that projection's edits: a projection can
make a request smaller, never stop one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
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

logger = logging.getLogger(__name__)

_TIMEOUT_S: Final = 15.0
# After this many failures in a row a projection is left alone until the next
# Turn, so a hung one costs a Turn a bounded wait and not one per model call.
_MAX_FAILURES_PER_TURN: Final = 3


@dataclass(frozen=True, slots=True)
class ContextProjectionRequest:
    session_id: str
    turn_id: str | None
    # A compaction summarizes the context, so what it reads can be edited too.
    purpose: Literal["agent", "compaction"]
    model: str
    context_window: int | None
    # What the provider reported for the last agent call, reply included; None
    # until this process has made one.
    context_tokens: int | None
    provider: str | None
    cwd: str
    # Filled per projection: each one sees the edits of those before it.
    messages: Sequence[JsonValue] = ()
    # The messages before any edit, and for each its index in ``messages``: that of
    # what took its place, if it was replaced.
    history: Sequence[JsonValue] = ()
    indexes: Sequence[int] = ()


# Answers ``{"edits": [...], "notices": [...], "hold_compaction": bool}``, and
# ``"failed": True`` for a failure it handled, and told, itself.
type ContextProjection = Callable[
    [ContextProjectionRequest], Awaitable[Mapping[str, object]]
]
# The projections of a Session by name, in order. Read for every request, so a
# change of settings applies to the next model call.
type ContextProjections = Callable[[str], Sequence[tuple[str, ContextProjection]]]


class ContextEditError(ValueError):
    """The edits a projection returned do not fit the request."""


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


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    edits: list[
        Annotated[
            _ReplaceEdit | _InsertEdit | _AppendEdit | _ToolResultEdit | _ReplyEdit,
            Field(discriminator="type"),
        ]
    ]
    # Shown to the user, not to the model.
    notices: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)
    # The projection keeps the context small itself. Core then does not compact at
    # its threshold, only when the provider refuses a request as too long.
    hold_compaction: bool = False
    # Counts as a failure of the projection, without a word to the user.
    failed: bool = False


def describe_messages(messages: Sequence[RustMessage]) -> list[JsonValue]:
    """The messages as a projection reads them; ``index`` is what edits name.

    Reasoning is left out, and a block that is not text is named, not sent: one
    that only edits by index needs neither, and images would dominate the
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


def read_context_answer(answer: object) -> _Answer:
    try:
        return _Answer.model_validate(answer)
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ContextEditError(f"{where or 'answer'}: {first['msg']}") from error


def apply_context_edits(
    messages: Sequence[RustMessage], answer: _Answer
) -> list[RustMessage]:
    """``messages`` with the edits of ``answer``.

    All or nothing: one edit that does not fit refuses the answer, since the
    others may only make sense with it. Providers reject a request whose tool
    calls and results do not pair up, so a replaced range must hold a tool call
    together with all its results.
    """
    return _edit(messages, answer)[0]


def _edit(
    messages: Sequence[RustMessage], answer: _Answer
) -> tuple[list[RustMessage], list[int]]:
    """The edited messages, and where each of ``messages`` is among them."""
    edits = answer.edits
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
    moved: list[int] = []
    for index, message in enumerate(edited):
        result.extend(inserted.get(index, ()))
        if (replacement := replaced.get(index)) is not None:
            result.append(_context_message(replacement.text))
        elif index not in covered:
            result.append(message)
        moved.append(len(result) - 1)
    result.extend(inserted.get(len(edited), ()))
    return result, moved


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
    if all(isinstance(part, RustReasoningPart) for part in content):
        # Providers refuse a reply of reasoning alone too.
        raise ContextEditError(f"message {edit.index} would be empty")
    return message.model_copy(update={"content": content})


@dataclass(frozen=True, slots=True)
class ContextProjectionNotice:
    """What the user is shown about a projection."""

    name: str
    text: str
    status: Literal["ok", "warning"]


@dataclass(frozen=True, slots=True)
class ProjectedRequest:
    messages: list[RustMessage]
    # What to tell the user.
    notices: list[ContextProjectionNotice]
    # Whether a projection asked for no automatic compaction.
    holds_compaction: bool


class ContextProjector:
    """Runs a Session's projections on each of its requests."""

    def __init__(self, projections: ContextProjections) -> None:
        self._projections = projections
        self._turn_id: str | None = None
        self._failures: dict[str, int] = {}

    async def project(
        self, request: ContextProjectionRequest, messages: list[RustMessage]
    ) -> ProjectedRequest:
        """Run every projection, each on what the one before it left.

        A failure is told once a Turn: the rest of the Turn's model calls would
        only repeat it.
        """
        if request.turn_id != self._turn_id:
            self._turn_id = request.turn_id
            self._failures.clear()
        told: list[ContextProjectionNotice] = []
        holds = False
        history = describe_messages(messages)
        indexes = list(range(len(messages)))
        for name, projection in self._projections(request.session_id):
            failures = self._failures.get(name, 0)
            if failures >= _MAX_FAILURES_PER_TURN:
                continue
            try:
                async with asyncio.timeout(_TIMEOUT_S):
                    raw = await projection(
                        replace(
                            request,
                            messages=describe_messages(messages),
                            history=history,
                            indexes=indexes,
                        )
                    )
                answer = read_context_answer(raw)
                messages, moved = _edit(messages, answer)
                indexes = [moved[index] for index in indexes]
            # The embedder's code can raise anything, and none of it may cost
            # the user the model call.
            except Exception as error:
                logger.warning("Context projection %s failed", name, exc_info=True)
                self._failures[name] = failures + 1
                if failures == 0:
                    reason = str(error) or type(error).__name__
                    told.append(
                        ContextProjectionNotice(
                            name,
                            f"The request was sent without its edits: {reason}",
                            "warning",
                        )
                    )
            else:
                told.extend(
                    ContextProjectionNotice(name, notice, "ok")
                    for notice in answer.notices
                )
                if answer.failed:
                    self._failures[name] = failures + 1
                    continue
                self._failures.pop(name, None)
                # Only of one that worked: a failing one keeps nothing small.
                holds = holds or answer.hold_compaction
        return ProjectedRequest(messages, told, holds)


__all__ = [
    "ContextEditError",
    "ContextProjection",
    "ContextProjectionNotice",
    "ContextProjectionRequest",
    "ContextProjections",
    "ContextProjector",
    "apply_context_edits",
    "describe_messages",
    "read_context_answer",
]
