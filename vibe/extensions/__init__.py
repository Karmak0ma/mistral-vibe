"""The Python extension API of Vibe.

An extension is a Python module in ``~/.vibe/extensions`` with a function named
``extension``. Vibe calls it when it starts and at ``/reload``, and gives it an
:class:`ExtensionAPI` to register event handlers, tools and slash commands on::

    from vibe.extensions import ExtensionAPI, InputEvent, SessionContext


    def extension(vibe: ExtensionAPI) -> None:
        @vibe.on("input")
        def shout(event: InputEvent, session: SessionContext) -> None:
            session.notify(event.text.upper())

One process serves many sessions, subagents included, and so does one extension.
What belongs to one session goes in ``session.state`` (memory) or
``session.entries`` (disk), never in a module variable.

A handler may be a plain function or an async one. A plain function runs on a
thread, so it may block; an async one runs on Vibe's event loop, so it must not.
Event handlers of one extension never run at the same time for the same session.
Tools and commands do, beside each other and beside the handlers: what they share in
``session.state`` needs a lock.

``docs/extensions.md`` has the full contract.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any, Literal, Protocol, overload

from vibe.extensions._entry_log import Entry, EntryLog, Message
from vibe.extensions._models import Completion, Model, ModelError, Reply
from vibe.extensions._ui import (
    Card,
    CardRow,
    Click,
    Dialog,
    Diff,
    Key,
    Line,
    Markdown,
    Meter,
    Resize,
    Row,
    Screen,
    ScreenEvent,
    SessionUI,
    Span,
    Text,
    Tick,
    bar,
)

type JsonObject = Mapping[str, Any]
type EventName = Literal[
    "session_start",
    "input",
    "context",
    "tool_call",
    "tool_result",
    "turn_end",
    "turn_settled",
    "session_end",
]
type TurnOutcome = Literal["completed", "interrupted", "failed"]
type TodoStatus = Literal["pending", "in_progress", "completed", "cancelled"]
type FolderTrust = Literal["trusted", "untrusted", "undecided"]


@dataclass(frozen=True, slots=True)
class SessionStartEvent:
    """The terminal opened this session, or its first turn begins, if that is earlier.

    Also after a restart of Vibe, and right after a ``/reload``. ``session.entries``
    is still empty then: which entries belong to the conversation is known from the
    first ``context`` event.
    """


@dataclass(frozen=True, slots=True)
class SessionEndEvent:
    """The extension is done with this session, whose ``state`` is dropped.

    Stop here what the extension started on its own, such as tasks and threads.
    After a ``"reload"`` the new version gets a ``session_start``.
    """

    reason: Literal["closed", "reload"]


@dataclass(frozen=True, slots=True)
class InputEvent:
    """The user sent a message, and no model call was made for it yet."""

    text: str
    # Whether it goes to the turn that runs, and does not start one.
    joins_turn: bool = False


@dataclass(frozen=True, slots=True)
class ContextEvent:
    """The model is about to be called with ``messages``."""

    messages: Sequence[Message]
    # A "compaction" call asks for a summary of the messages.
    purpose: Literal["agent", "compaction"]
    turn_id: str | None
    model: str
    provider: str | None
    context_window: int | None
    # What the provider counted for the last agent call, its reply included.
    context_tokens: int | None


@dataclass(frozen=True, slots=True)
class ToolCallEvent:
    """A tool is about to run."""

    name: str
    call_id: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class ToolResultEvent:
    """A tool has run, and the model has not read its result yet."""

    name: str
    call_id: str
    arguments: JsonObject
    text: str
    failed: bool


@dataclass(frozen=True, slots=True)
class TurnEndEvent:
    """The model gave its last reply of a turn, which is about to end."""

    text: str


@dataclass(frozen=True, slots=True)
class TurnSettledEvent:
    """A turn is over, whatever ended it. Not reported for a subagent."""

    outcome: TurnOutcome
    # The last thing the model said in the turn; empty when it said nothing.
    text: str
    # Why it failed.
    error: str | None


@dataclass(frozen=True, slots=True)
class ReplaceText:
    """Answers ``input`` or ``tool_result``: go on with this text instead."""

    text: str


@dataclass(frozen=True, slots=True)
class ReplaceArguments:
    """Answers ``tool_call``: run the tool with these arguments instead."""

    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class Block:
    """Answers ``input`` or ``tool_call``: stop it, and say why."""

    reason: str


@dataclass(frozen=True, slots=True)
class EditMessages:
    """Answers ``context``: send the messages with these edits.

    The edits are described in ``docs/extensions.md``. They change this request
    only: the session's history stays as it is.
    """

    edits: Sequence[JsonObject]
    # "This extension keeps the context small." Vibe then does not summarize the
    # history by itself at its threshold, which would take away the messages the
    # extension works with. It still does when the provider refuses a request as
    # too long, and on /compact. Say it with every answer it is true for.
    hold_compaction: bool = False


class ToolError(Exception):
    """Raised by a tool to refuse a call; the model reads the message."""


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    call_id: str
    arguments: JsonObject
    # Set once nobody waits for the answer any more: the user interrupted the turn,
    # or the time was up. An async tool gets ``asyncio.CancelledError`` as well. A
    # plain one runs on a thread, which cannot be stopped, and has to look.
    cancelled: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What a slash command answers."""

    # Shown to the user.
    text: str = ""
    # Sent to the model as the user's next message.
    prompt: str | None = None
    # What the terminal does next, for Vibe's own commands: ``reload``, ``login``,
    # ``logout``, or ``key:<provider>`` to ask for that provider's key.
    then: str | None = None


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """The tokens of a session, as the provider counted them."""

    # In the last model call, its reply included. 0 before the first one.
    context_tokens: int
    # What the model can take. Vibe may summarize the history before that.
    context_window: int
    # In all calls so far. The input includes what came from the provider's cache.
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class Todo:
    """One item of the plan that the model keeps with Vibe's ``todo`` tool."""

    text: str
    status: TodoStatus


@dataclass(frozen=True, slots=True)
class PlanLimit:
    """How much of a Vibe plan's included usage is spent."""

    # ``month``, ``week``, or another that the platform names.
    window: str
    # Past 100 when the plan goes on with pay-as-you-go.
    percent: float
    # As ISO 8601. None when the platform does not say.
    resets_at: str | None


class SessionControl(Protocol):
    """Vibe's side of what a :class:`SessionContext` can do."""

    @property
    def interactive(self) -> bool: ...
    @property
    def cwd(self) -> Path: ...
    @property
    def approval_policy(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def thinking(self) -> str: ...
    @property
    def usage(self) -> SessionUsage: ...
    @property
    def todos(self) -> Sequence[Todo]: ...
    @property
    def plan_limits(self) -> Sequence[PlanLimit]: ...
    @property
    def models(self) -> Sequence[Model]: ...
    def complete(
        self,
        prompt: str,
        *,
        model: str,
        system: str,
        thinking: str | None,
        on_text: Callable[[str], None] | None,
    ) -> Completion: ...
    def folder_trust(self, folder: Path) -> FolderTrust: ...
    def send(self, text: str, *, wake: bool) -> Future[None]: ...
    def interrupt(self) -> None: ...


@dataclass(frozen=True, slots=True)
class SessionContext:
    """The session a handler runs for."""

    session_id: str
    is_subagent: bool
    # Free for the extension to use; dropped when the session closes.
    state: dict[str, Any]
    # State that is saved, and follows a rewind and a fork by itself. Empty
    # until this process has made a model call for the session.
    entries: EntryLog
    # Shows the user a line in the transcript, at the next model call.
    notify: Callable[[str], None]
    # Of the main session, for a subagent too. Use what is below instead.
    control: SessionControl
    # Dialogs, the status line, a panel, screens and the looks of tool calls.
    ui: SessionUI
    # For the extensions to tell each other something: all of them have the same
    # dictionary in a session. Kept in memory until the session closes.
    shared: dict[str, Any] = field(default_factory=dict)

    @property
    def interactive(self) -> bool:
        """False in ``vibe -p``, which ends with its turn and where nobody answers."""
        return self.control.interactive

    @property
    def cwd(self) -> Path:
        """The folder the session works in now: it can move to a worktree."""
        return self.control.cwd

    @property
    def approval_policy(self) -> str:
        """The name of the policy that is in force now, such as ``accept-edits``."""
        return self.control.approval_policy

    @property
    def model(self) -> str:
        """The alias of the model the session is set to now."""
        return self.control.model

    @property
    def thinking(self) -> str:
        """The thinking level the model works with now, such as ``high`` or ``off``."""
        return self.control.thinking

    @property
    def usage(self) -> SessionUsage:
        """The tokens of the main session, without those of its subagents."""
        return self.control.usage

    @property
    def todos(self) -> Sequence[Todo]:
        """The plan of the main session, as the model last wrote it."""
        return self.control.todos

    @property
    def plan_limits(self) -> Sequence[PlanLimit]:
        """The limits of the user's Vibe plan, as the terminal last read them.

        It reads them at its start and after turns, once a minute at most. Empty until
        then, and without such a plan or a Mistral model.
        """
        return self.control.plan_limits

    @property
    def models(self) -> Sequence[Model]:
        """The models the user can pick, of every provider they have an account for."""
        return self.control.models

    def complete(
        self,
        prompt: str,
        *,
        model: str,
        system: str = "",
        thinking: str | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Completion:
        """Ask ``model``, the alias of one of ``models``, outside the conversation.

        It gets ``system`` and ``prompt`` and nothing else: no history and no tools.
        Returns at once. Can be called from any thread, until the session closes. The
        provider of the model gets the text, and the user pays for it.

        ``on_text`` gets the whole text written so far each time it grows, and from its
        start again when Vibe had to ask anew. It runs on Vibe's event loop, so it must
        not block.
        """
        if not prompt.strip():
            raise ValueError("a question needs text")
        return self.control.complete(
            prompt, model=model, system=system, thinking=thinking, on_text=on_text
        )

    def folder_trust(self, folder: Path) -> FolderTrust:
        """Whether the user lets ``folder`` configure Vibe.

        ``"undecided"`` when it holds something to trust, such as an ``AGENTS.md``,
        and Vibe would ask about it at its start there. ``"untrusted"`` when the user
        said no, and when there is nothing to ask about. A git worktree without a
        decision of its own has that of its repository, if that is trusted.
        """
        return self.control.folder_trust(folder)

    def send(self, text: str, *, wake: bool = True) -> Future[None]:
        """Give the model a message that the user did not type.

        It joins the turn that runs. When none runs it starts one, or with
        ``wake=False`` waits for the user's next message. Returns at once. Can be
        called from any thread, also after the handler or tool ended, until the
        session closes. ``docs/extensions.md`` has the limits.

        The answer is done once a turn or the history has the message, which can take
        until a turn or a compaction ends. It fails when the message was lost, as when
        the session closed first. Never wait for it on Vibe's event loop: use
        ``add_done_callback``, which runs there, or ``asyncio.wrap_future``.
        """
        self._require_main_session()
        if not text.strip():
            raise ValueError("a message needs text")
        return self.control.send(text, wake=wake)

    def interrupt(self) -> None:
        """Stop the turn that runs, if any, as Esc does. Returns at once."""
        self._require_main_session()
        self.control.interrupt()

    def _require_main_session(self) -> None:
        # Vibe's own subagents belong to the model that started them.
        if self.is_subagent:
            raise RuntimeError("a subagent's session cannot be controlled")


type Answer[T] = T | None | Awaitable[T | None]
type InputHandler = Callable[[InputEvent, SessionContext], Answer[ReplaceText | Block]]
type ContextHandler = Callable[[ContextEvent, SessionContext], Answer[EditMessages]]
type ToolCallHandler = Callable[
    [ToolCallEvent, SessionContext], Answer[ReplaceArguments | Block]
]
type ToolResultHandler = Callable[
    [ToolResultEvent, SessionContext], Answer[ReplaceText]
]
type TurnEndHandler = Callable[[TurnEndEvent, SessionContext], Answer[None]]
type TurnSettledHandler = Callable[[TurnSettledEvent, SessionContext], Answer[None]]
type SessionStartHandler = Callable[[SessionStartEvent, SessionContext], Answer[None]]
type SessionEndHandler = Callable[[SessionEndEvent, SessionContext], Answer[None]]
type ToolHandler = Callable[[ToolInvocation, SessionContext], str | Awaitable[str]]
type CommandHandler = Callable[
    [str, SessionContext], CommandResult | Awaitable[CommandResult]
]


@dataclass(frozen=True, slots=True)
class Tool:
    """A tool for the model, which knows it as ``<extension>__<name>``."""

    name: str
    description: str
    input_schema: JsonObject
    run: ToolHandler
    # None for a tool that waits for something with no limit of its own.
    timeout_s: float | None = 600.0


@dataclass(frozen=True, slots=True)
class Command:
    """A slash command. It runs at once, also while the agent works."""

    name: str
    description: str
    run: CommandHandler
    argument_hint: str = ""
    # A key that runs it from the prompt, without arguments: ``f2``, or ``ctrl+``,
    # ``alt+`` or ``ctrl+alt+`` with a letter, a digit or an arrow such as ``up``.
    shortcut: str | None = None


@dataclass(slots=True)
class ExtensionAPI:
    """What an extension registers its parts on."""

    name: str
    # For the extension's own files, such as its settings. Not created.
    data_dir: Path
    handlers: dict[str, list[Callable[..., Any]]] = field(default_factory=dict)
    tools: dict[str, Tool] = field(default_factory=dict)
    commands: dict[str, Command] = field(default_factory=dict)
    # Turns off Vibe's own subagents while this extension is loaded. For one that
    # brings its own: the model must not see two ways to do the same.
    replaces_subagents: bool = False

    @overload
    def on(
        self, event: Literal["session_start"]
    ) -> Callable[[SessionStartHandler], SessionStartHandler]: ...
    @overload
    def on(self, event: Literal["input"]) -> Callable[[InputHandler], InputHandler]: ...
    @overload
    def on(
        self, event: Literal["context"]
    ) -> Callable[[ContextHandler], ContextHandler]: ...
    @overload
    def on(
        self, event: Literal["tool_call"]
    ) -> Callable[[ToolCallHandler], ToolCallHandler]: ...
    @overload
    def on(
        self, event: Literal["tool_result"]
    ) -> Callable[[ToolResultHandler], ToolResultHandler]: ...
    @overload
    def on(
        self, event: Literal["turn_end"]
    ) -> Callable[[TurnEndHandler], TurnEndHandler]: ...
    @overload
    def on(
        self, event: Literal["turn_settled"]
    ) -> Callable[[TurnSettledHandler], TurnSettledHandler]: ...
    @overload
    def on(
        self, event: Literal["session_end"]
    ) -> Callable[[SessionEndHandler], SessionEndHandler]: ...
    def on(self, event: str) -> Callable[[Any], Any]:
        """Call the decorated function for every ``event``."""
        if event not in EventName.__value__.__args__:
            raise ValueError(f"there is no event {event!r}")

        def register(handler: Any) -> Any:
            self.handlers.setdefault(event, []).append(handler)
            return handler

        return register

    def register_tool(self, tool: Tool) -> None:
        if tool.name in self.tools:
            raise ValueError(f"tool {tool.name!r} is registered twice")
        self.tools[tool.name] = tool

    def register_command(self, command: Command) -> None:
        if command.name in self.commands:
            raise ValueError(f"command {command.name!r} is registered twice")
        self.commands[command.name] = command


__all__ = [
    "Block",
    "Card",
    "CardRow",
    "Click",
    "Command",
    "CommandResult",
    "Completion",
    "ContextEvent",
    "Dialog",
    "Diff",
    "EditMessages",
    "Entry",
    "EntryLog",
    "ExtensionAPI",
    "FolderTrust",
    "InputEvent",
    "Key",
    "Line",
    "Markdown",
    "Message",
    "Meter",
    "Model",
    "ModelError",
    "PlanLimit",
    "ReplaceArguments",
    "ReplaceText",
    "Reply",
    "Resize",
    "Row",
    "Screen",
    "ScreenEvent",
    "SessionContext",
    "SessionControl",
    "SessionEndEvent",
    "SessionStartEvent",
    "SessionUI",
    "SessionUsage",
    "Span",
    "Text",
    "Tick",
    "Todo",
    "TodoStatus",
    "Tool",
    "ToolCallEvent",
    "ToolError",
    "ToolInvocation",
    "ToolResultEvent",
    "TurnEndEvent",
    "TurnOutcome",
    "TurnSettledEvent",
    "bar",
]
