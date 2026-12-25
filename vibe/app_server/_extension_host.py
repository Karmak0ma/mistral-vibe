"""Loads Python extensions and runs them for the sessions of this process.

``vibe.extensions`` is the API an extension sees. This module stands between it
and the Runtime: it turns the Runtime's hook points, context projections and
provided tools into the API's events, and keeps one rule for all of them, that
an extension's fault stays its own. An extension that does not load is left out;
a handler that raises or takes too long is logged, told to the user once a
session, and passed over.

``tool_call`` is the exception. Its handlers guard what tools may do, and a guard
that broke must not open the gate: the call is refused.

Only the user's own folder is read. An extension runs with all of Vibe's rights,
so a project's folder must not bring one along, trusted or not.

``/reload`` replaces the extensions under sessions that are open. What Vibe holds of
them must therefore never name one: the Runtime takes hook bindings and tool groups
when a session opens and keeps them. So there is one binding for each event and one
tool group, whatever is installed, and each looks the extensions up when it is used.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import suppress
import contextvars
from dataclasses import dataclass, field, replace
import importlib
import importlib.util
import inspect
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import tomllib
from types import ModuleType
from typing import TYPE_CHECKING, Any, Final, cast
from weakref import WeakMethod

from pydantic import ValidationError

from vibe.app_server._account_commands import NAME as ACCOUNTS, account_commands
from vibe.app_server._extension_ui import RUN, ExtensionDisplay, ExtensionUI, Run
from vibe.app_server._tool_calls import (
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolRunner,
    ToolSucceeded,
)
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server.models import AccountView, ConfigIssue
from vibe.core.config.models import ExtensionsConfig
from vibe.extensions import (
    Block,
    Command,
    CommandResult,
    ContextEvent,
    EditMessages,
    EntryLog,
    ExtensionAPI,
    InputEvent,
    Message,
    ReplaceArguments,
    ReplaceText,
    SessionContext,
    SessionControl,
    SessionEndEvent,
    SessionStartEvent,
    Tool,
    ToolCallEvent,
    ToolError,
    ToolInvocation,
    ToolResultEvent,
    TurnEndEvent,
    TurnSettledEvent,
)
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import (
        RustCompletionHookInput,
        RustContentBlock,
        RustHarnessHookBinding,
        RustPostAgentTurnHookResult,
        RustPostToolCallHookInput,
        RustPostToolCallHookResult,
        RustPreAgentTurnHookInput,
        RustPreAgentTurnHookResult,
        RustPreToolCallHookInput,
        RustPreToolCallHookResult,
        RustProvidedToolDefinition,
        RustToolGroupDefinition,
    )
    from mistralai_vibe_local_harness.vibe import (
        ContextProjection,
        ContextProjectionRequest,
        HookContext,
        HookHandlers,
    )

# The one group with the tools of every extension.
EXTENSION_GROUP: Final = "extensions"
EXTENSION_INPUT_BINDING_ID: Final = "extensions:input"
_HOOK_POINTS: Final = {
    "input": "pre_agent_turn",
    "tool_call": "pre_tool_call",
    "tool_result": "post_tool_call",
    "turn_end": "post_agent_turn",
}
_OFF_VARIABLE: Final = "VIBE_NO_EXTENSIONS"
# How deep this process is among subagents that run as a Vibe of their own. Set by
# the extension that starts them, and inherited by what they start.
_SUBAGENT_DEPTH_VARIABLE: Final = "VIBE_SUBAGENT_DEPTH"
STATE_DIRNAME: Final = "extensions"
_MODULE_PREFIX: Final = "vibe_extension_"
_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
_COMMAND_NAME: Final = re.compile(r"[a-z][a-z0-9_-]*")
# Nothing that is typed into the prompt or that terminals do not tell apart, such as a
# capital letter with a modifier.
_SHORTCUT: Final = re.compile(
    r"(ctrl\+alt|ctrl|alt)\+([a-z0-9]|up|down|left|right)|f([1-9]|1[0-2])"
)

_HANDLER_TIMEOUT_S: Final = 15.0
_COMMAND_TIMEOUT_S: Final = 60.0

# A module name for every load. The earlier version of an extension may still run,
# and an import it makes late must find its own modules and not the new ones.
_loads: Final = itertools.count()


@dataclass(frozen=True, slots=True)
class ExtensionSessionFacts:
    """What the host asks of a session it runs extensions for."""

    storage_root: str
    # Whether the session is saved. A new one is from its first turn on.
    persistent: Callable[[], bool]
    # The session's own ID, or for a subagent the one it runs under.
    root_session_id: str
    control: SessionControl
    # Also of the main session.
    display: ExtensionDisplay


type ExtensionSessionLookup = Callable[[str], ExtensionSessionFacts | None]
"""The facts of a session or subagent; None when no open session has the ID."""


class ExtensionLoadError(Exception):
    """An extension that cannot be used, and why."""


class _HandlerError(Exception):
    """A handler raised, took too long or answered with something else."""


# ToolError only means a refusal in a tool. Raised elsewhere it is a fault.
_FAULTS: Final = (_HandlerError, ToolError)


@dataclass(slots=True)
class _Running:
    """One extension at work in one session."""

    api: ExtensionAPI
    context: SessionContext
    ui: ExtensionUI
    # What the user is told at the next model call.
    notices: list[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: bool = False
    fault_told: bool = False


@dataclass(slots=True)
class _Session:
    """One open session or subagent."""

    root_session_id: str
    running: dict[str, _Running] = field(default_factory=dict)
    # Apart from ``running``: a reloaded extension goes on with the same log. A
    # session that is not saved has its entries nowhere else.
    entries: dict[str, EntryLog] = field(default_factory=dict)
    # Not the extensions' own state either: it outlives a reload of one of them.
    shared: dict[str, Any] = field(default_factory=dict)


class ExtensionHost:
    def __init__(
        self, extensions: Sequence[ExtensionAPI] = (), *, home: Path | None = None
    ) -> None:
        """Serve ``extensions``. ``reload`` reads those of ``home``, if given."""
        self._extensions = {api.name: api for api in extensions}
        self._home = home
        self._reloading = asyncio.Lock()
        self._sessions: dict[str, _Session] = {}
        self._lookups: list[WeakMethod[ExtensionSessionLookup]] = []
        # ``turn_settled`` handlers at work, by root session.
        self._settling: dict[str, set[asyncio.Task[None]]] = {}
        self.settings = ExtensionsConfig()
        # As a terminal last read it. Here, because it does not read it again when it
        # goes to another session.
        self.account: AccountView | None = None
        # Why some extensions were left out.
        self.issues: list[ConfigIssue] = []

    @classmethod
    def installed(cls, home: Path) -> ExtensionHost:
        """The host of the extensions in ``home``, the user's Vibe folder."""
        if os.environ.get(_OFF_VARIABLE) or not (home / "extensions").is_dir():
            return cls([account_commands()])
        loaded, settings, issues = _installed(home, {})
        host = cls(loaded, home=home)
        host.settings = settings
        host.issues = issues
        return host

    async def reload(self) -> None:
        """Load the extension files again, for every open session.

        An extension whose new version does not load keeps running as it was.
        """
        home = self._home
        if home is None:
            return
        async with self._reloading:
            loaded, self.settings, self.issues = await asyncio.to_thread(
                _installed, home, dict(self._extensions)
            )
            # No await from here until the old ones are out: nothing may start
            # work in a session for an extension that is about to go.
            self._extensions = {api.name: api for api in loaded}
            ended: list[_Running] = []
            for session in self._sessions.values():
                for name, running in list(session.running.items()):
                    if self._extensions.get(name) is not running.api:
                        ended.append(session.running.pop(name))
            for running in ended:
                # Before the new version shows something in the same place.
                running.ui.close()
            await self._end(ended, SessionEndEvent("reload"))
            # Now and not at the next event: the old version may have stopped work
            # that the new one has to go on with. New extensions begin here too.
            await asyncio.gather(*map(self.start_session, list(self._sessions)))

    async def start_session(self, session_id: str) -> None:
        """Begin now what would begin with the first turn.

        For a session that a terminal shows: a panel or a status line is of use
        before the user has written anything.
        """
        apis = list(self._extensions.values())
        await asyncio.gather(*(self._begin(session_id, api) for api in apis))

    async def _begin(self, session_id: str, api: ExtensionAPI) -> None:
        try:
            running = self._open(session_id, api)
        except RuntimeError:
            return  # The session closed in the meantime.
        try:
            async with running.lock:
                await _start(running)
        except _FAULTS as error:
            _tell(running, error)

    @property
    def active(self) -> bool:
        """Whether the user has extensions, or a reload can bring some."""
        return self._home is not None or bool(self._extensions.keys() - {ACCOUNTS})

    @property
    def uses_terminal(self) -> bool:
        """Whether a terminal has to show dialogs: Vibe's own commands have some."""
        return bool(self._extensions) or self.active

    def serve(self, lookup: ExtensionSessionLookup) -> None:
        """Serve the sessions ``lookup`` knows too.

        A process has one extension host and a session host per connection.
        ``lookup`` is a method of the latter, held weakly: a connection that
        ended must not be kept.
        """
        method = WeakMethod(lookup)
        if method not in self._lookups:
            self._lookups = [*(m for m in self._lookups if m() is not None), method]

    @property
    def edits_context(self) -> bool:
        """Whether the model may be sent less than the session holds."""
        return self._handles("context")

    @property
    def edits_input(self) -> bool:
        """Whether the model may be sent something else than the user typed."""
        return self._handles("input")

    @property
    def replaces_subagents(self) -> bool:
        """Whether an extension brings subagents in place of Vibe's own."""
        return any(api.replaces_subagents for api in self._extensions.values())

    def target_runtime_issues(self) -> list[ConfigIssue]:
        """What the target runtime leaves out: it runs no hook of an extension and
        edits no request.
        """
        missing = {"context", *_HOOK_POINTS}
        return [
            ConfigIssue(
                file=str(self._home / "config.toml") if self._home else "",
                message=f"The extension {api.name} does not work with"
                " experimental_target_runtime, which does not report"
                f" {', '.join(sorted(events))} to extensions",
            )
            for api in self._extensions.values()
            if (events := missing & api.handlers.keys())
        ]

    def _handles(self, event: str) -> bool:
        return any(event in api.handlers for api in self._extensions.values())

    @property
    def commands(self) -> list[Command]:
        return [
            command
            for api in self._extensions.values()
            for command in api.commands.values()
        ]

    def tool_groups(self) -> list[RustToolGroupDefinition]:
        from mistralai_vibe_local_harness.protocol import RustToolGroupDefinition

        tools = [
            _definition(api, tool)
            for api in self._extensions.values()
            for tool in api.tools.values()
        ]
        if not tools:
            return []
        return [
            RustToolGroupDefinition(
                name=EXTENSION_GROUP,
                description="Tools of the user's extensions.",
                tools=tools,
            )
        ]

    def tool_runner(self, session_id: str) -> ToolRunner:
        async def run(call: ToolCall) -> ToolOutcome:
            # Names cannot hold two underscores in a row, so the first pair ends one.
            owner, _, name = call.tool.partition("__")
            api = self._extensions.get(owner)
            tool = None if api is None else api.tools.get(name)
            if api is None or tool is None:
                # Another session's /reload removed it in the middle of this turn.
                return ToolFailed("extension_failed", f"{call.tool} is gone")
            running = self._open(session_id, api)
            invocation = ToolInvocation(call.tool_call_id, dict(call.arguments))
            try:
                text = await self._work(
                    running, tool.run, invocation, timeout_s=tool.timeout_s
                )
            except ToolError as error:
                return ToolFailed(code="refused", message=str(error))
            except _HandlerError as error:
                return ToolFailed(code="extension_failed", message=str(error))
            finally:
                # Whatever ended the call, a thread that still works on it can stop.
                invocation.cancelled.set()
            if not isinstance(text, str):
                message = f"{api.name}: the tool answered with no text"
                return ToolFailed(code="extension_failed", message=message)
            return ToolSucceeded(text=text)

        return run

    async def run_command(
        self, session_id: str, name: str, args: str
    ) -> CommandResult | None:
        """Run a slash command; None when no extension has it."""
        for api in self._extensions.values():
            command = api.commands.get(name)
            if command is None:
                continue
            running = self._open(session_id, api)
            # The user is waiting for this answer, so what the command notifies
            # belongs to it and not to the next model call.
            notices: list[str] = []
            context = replace(running.context, notify=notices.append)
            try:
                result = await self._work(
                    running,
                    command.run,
                    args,
                    timeout_s=_COMMAND_TIMEOUT_S,
                    context=context,
                )
                if not isinstance(result, CommandResult):
                    raise _HandlerError(f"{api.name}: /{name} gave no CommandResult")
            except _FAULTS as error:
                result = CommandResult(text=str(error))
            if api.name != ACCOUNTS:
                # Signing in and out is for Vibe's own commands.
                result = replace(result, then=None)
            text = "\n".join(filter(None, [*notices, result.text]))
            return replace(result, text=text)
        return None

    def projections(self, session_id: str) -> list[tuple[str, ContextProjection]]:
        """One for each extension: they also carry its notices to the user."""

        def of(name: str) -> ContextProjection:
            async def project(request: ContextProjectionRequest) -> dict[str, object]:
                # By name: a reload may come between two of them.
                api = self._extensions.get(name)
                return (
                    {"edits": []} if api is None else await self._project(api, request)
                )

            return project

        return [
            (name, of(name))
            for name in self._extensions
            # It has commands only: nothing to say at a model call.
            if name != ACCOUNTS
        ]

    async def _project(
        self, api: ExtensionAPI, request: ContextProjectionRequest
    ) -> dict[str, object]:
        running = self._open(request.session_id, api)
        messages = cast("list[Message]", request.messages)
        running.context.entries.show(
            messages,
            cast("list[Message]", request.history) or messages,
            request.indexes or range(len(messages)),
        )
        event = ContextEvent(
            messages=messages,
            purpose=request.purpose,
            turn_id=request.turn_id,
            model=request.model,
            provider=request.provider,
            context_window=request.context_window,
            context_tokens=request.context_tokens,
        )
        answer = EditMessages([])
        failed = True
        try:
            # There is one at most, or none.
            for handler in api.handlers.get("context", ()):
                given = await self._handle(running, handler, event)
                _check(api, given, EditMessages)
                answer = given or answer
            failed = False
        except _FAULTS as error:
            _tell(running, error)
        finally:
            # Also when the Runtime stopped waiting: the request goes without it.
            if request.purpose == "agent":
                running.ui.hold_compaction(answer.hold_compaction and not failed)
        notices, running.notices[:] = list(running.notices), []
        return {
            "edits": list(answer.edits),
            "notices": notices,
            "hold_compaction": answer.hold_compaction,
            # The Runtime lets one that keeps failing rest.
            "failed": failed,
        }

    def holds_compaction(self, session_id: str) -> bool:
        """Whether an extension keeps Vibe from compacting this session by itself."""
        session = self._sessions.get(session_id)
        return session is not None and any(
            running.ui.holds_compaction for running in session.running.values()
        )

    async def end_session(self, root_session_id: str) -> None:
        """End a session and the subagents that ran under it."""
        for session in list(self._sessions.values()):
            if session.root_session_id == root_session_id:
                for each in session.running.values():
                    # First: nothing below may wait for an answer.
                    each.ui.close()
        # `vibe -p` closes right after its turn, whose end is news until then.
        if settling := self._settling.get(root_session_id):
            await asyncio.gather(*settling)
        ended = [
            session_id
            for session_id, session in self._sessions.items()
            if session.root_session_id == root_session_id
        ]
        sessions = [self._sessions.pop(session_id) for session_id in ended]
        running = [each for session in sessions for each in session.running.values()]
        await self._end(running, SessionEndEvent("closed"))

    def turn_settled(self, session_id: str, event: TurnSettledEvent) -> None:
        """Report the end of a turn. Called where nothing may wait."""
        if not self._handles("turn_settled"):
            return
        # The ends of two turns stay in order: tasks start in the order they are
        # made, and the lock of an extension lets them in one after the other.
        task = asyncio.create_task(self._report_settled(session_id, event))
        tasks = self._settling.setdefault(session_id, set())
        tasks.add(task)

        def done(task: asyncio.Task[None]) -> None:
            tasks.discard(task)
            if not tasks:
                self._settling.pop(session_id, None)

        task.add_done_callback(done)

    async def _report_settled(self, session_id: str, event: TurnSettledEvent) -> None:
        try:
            for running, handler in self._handlers(session_id, "turn_settled"):
                await self._ask(running, handler, event)
        except Exception:
            logger.warning("A turn's end was not reported", exc_info=True)

    async def _end(self, ended: Iterable[_Running], event: SessionEndEvent) -> None:
        async def end(running: _Running) -> None:
            for handler in running.api.handlers.get("session_end", ()):
                await self._ask(running, handler, event)

        await asyncio.gather(*map(end, ended))

    def copy_state(self, storage_root: str, source_id: str, fork_id: str) -> None:
        """Give a fork the saved entries of its source.

        The fork shows only those pinned to history it kept.
        """
        source = unified_session_dir(storage_root, source_id) / STATE_DIRNAME
        target = unified_session_dir(storage_root, fork_id) / STATE_DIRNAME
        try:
            shutil.copytree(source, target, dirs_exist_ok=True)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not copy extension state to a fork", exc_info=True)
        self._sessions.pop(fork_id, None)

    def hook_handlers(self) -> HookHandlers:
        """The Runtime's hook bodies, by the binding IDs of :meth:`hook_bindings`."""
        from mistralai_vibe_local_harness.vibe import (
            AcceptOrRetryPostAgentHandler,
            HookHandlers,
        )

        if not self.active:
            return HookHandlers()
        return HookHandlers(
            pre_agent_turn={EXTENSION_INPUT_BINDING_ID: self._on_input},
            pre_tool_call={_binding_id("tool_call"): self._on_tool_call},
            post_tool_call={_binding_id("tool_result"): self._on_tool_result},
            # It never replaces the reply, which may therefore stream.
            post_agent_turn={
                _binding_id("turn_end"): AcceptOrRetryPostAgentHandler(
                    self._on_turn_end
                )
            },
        )

    def hook_bindings(self, order: int) -> list[RustHarnessHookBinding]:
        from mistralai_vibe_local_harness.protocol import (
            RustAlwaysHookSelector,
            RustHarnessHookBinding,
        )

        if not self.active:
            return []
        return [
            RustHarnessHookBinding.model_validate({
                "id": _binding_id(event),
                "point": point,
                "order": order + index,
                "selector": RustAlwaysHookSelector(),
            })
            for index, (event, point) in enumerate(_HOOK_POINTS.items())
        ]

    def _handlers(
        self, session_id: str, event: str
    ) -> Iterator[tuple[_Running, Callable[..., Any]]]:
        for name in list(self._extensions):
            # The one that is there now: a reload may come between two handlers.
            api = self._extensions.get(name)
            if api is None or not (handlers := api.handlers.get(event)):
                continue
            running = self._open(session_id, api)
            for handler in list(handlers):
                yield running, handler

    async def _on_input(
        self, hook_input: RustPreAgentTurnHookInput, hook: HookContext
    ) -> RustPreAgentTurnHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreAgentTurnContinue,
            RustPreAgentTurnHookResult,
            RustTextContentBlock,
        )

        # Every extension, also one that listens to nothing else: it may have work of
        # an earlier process to go on with.
        for api in list(self._extensions.values()):
            await self._begin(hook.session_id, api)
        content = list(hook_input.user_content)
        # A Turn that starts on context has no message of the user's.
        if hook_input.input_kind == "user":
            for running, handler in self._handlers(hook.session_id, "input"):
                event = InputEvent(_text(content))
                answer = await self._ask(running, handler, event, ReplaceText, Block)
                if isinstance(answer, Block):
                    reason = RustTextContentBlock(text=answer.reason)
                    return RustPreAgentTurnHookResult(
                        output=RustHookSkip(reason=[reason])
                    )
                if isinstance(answer, ReplaceText):
                    content = _with_text(content, answer.text)
        return RustPreAgentTurnHookResult(
            output=RustPreAgentTurnContinue(user_content=content)
        )

    async def _on_tool_call(
        self, hook_input: RustPreToolCallHookInput, hook: HookContext
    ) -> RustPreToolCallHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreToolCallContinue,
            RustPreToolCallHookResult,
            RustTextContentBlock,
        )

        def refused(reason: str) -> RustPreToolCallHookResult:
            block = RustTextContentBlock(text=reason)
            return RustPreToolCallHookResult(output=RustHookSkip(reason=[block]))

        call = hook_input.tool_call
        arguments = dict(call.call.arguments)
        for running, handler in self._handlers(hook.session_id, "tool_call"):
            event = ToolCallEvent(_tool_name(call.call), call.call_id, arguments)
            try:
                answer = await self._handle(running, handler, event)
                _check(running.api, answer, ReplaceArguments, Block)
            except _FAULTS as error:
                return refused(f"Refused, because its check failed. {error}")
            if isinstance(answer, Block):
                return refused(answer.reason)
            if isinstance(answer, ReplaceArguments):
                arguments = dict(answer.arguments)
        return RustPreToolCallHookResult(
            output=RustPreToolCallContinue(effective_arguments=arguments)
        )

    async def _on_tool_result(
        self, hook_input: RustPostToolCallHookInput, hook: HookContext
    ) -> RustPostToolCallHookResult:
        from mistralai.vibe.harness._tool_result_text import structured_content_text

        from mistralai_vibe_local_harness.protocol import (
            RustPostToolCallHookResult,
            RustPostToolCallOutput,
            RustToolFailureResult,
        )

        call, result = hook_input.tool_call, hook_input.tool_result
        for running, handler in self._handlers(hook.session_id, "tool_result"):
            text = _text(result.content)
            # What the model reads of a result that has no content.
            if not text and result.structured_content is not None:
                text = structured_content_text(result.structured_content)
            failure = result if isinstance(result, RustToolFailureResult) else None
            if failure is not None and not text:
                text = failure.error.message
            event = ToolResultEvent(
                name=_tool_name(call.call),
                call_id=call.call_id,
                arguments=dict(call.call.arguments),
                text=text,
                failed=failure is not None,
            )
            answer = await self._ask(running, handler, event, ReplaceText)
            if answer is None:
                continue
            # Not only the text: a program of the model reads the structured part,
            # and a failure is told by its message.
            update: dict[str, object] = {
                "content": _with_text(result.content, answer.text),
                "structured_content": None,
            }
            if failure is not None:
                update["error"] = failure.error.model_copy(
                    update={"message": answer.text, "details": None}
                )
            result = result.model_copy(update=update)
        return RustPostToolCallHookResult(
            output=RustPostToolCallOutput(tool_result=result)
        )

    async def _on_turn_end(
        self, hook_input: RustCompletionHookInput, hook: HookContext
    ) -> RustPostAgentTurnHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustAcceptCandidate,
            RustCompletionHookAccept,
            RustPostAgentTurnHookResult,
        )

        event = TurnEndEvent(_text(hook_input.candidate.message.content))
        for running, handler in self._handlers(hook.session_id, "turn_end"):
            await self._ask(running, handler, event)
        return RustPostAgentTurnHookResult(
            output=RustCompletionHookAccept(acceptance=RustAcceptCandidate())
        )

    def _open(self, session_id: str, api: ExtensionAPI) -> _Running:
        session = self._sessions.get(session_id)
        running = None if session is None else session.running.get(api.name)
        if running is not None and running.api is api:
            return running
        if self._extensions.get(api.name) is not api:
            raise RuntimeError(f"extension {api.name} was replaced")
        lookups = [lookup for method in self._lookups if (lookup := method())]
        found = (lookup(session_id) for lookup in lookups)
        facts = next((facts for facts in found if facts is not None), None)
        if facts is None:
            raise RuntimeError(f"session {session_id} is not open")
        if session is None:
            session = self._sessions[session_id] = _Session(facts.root_session_id)
        entries = session.entries.get(api.name)
        if entries is None:
            folder = unified_session_dir(facts.storage_root, session_id)
            path = folder / STATE_DIRNAME / f"{api.name}.jsonl"
            entries = EntryLog(lambda: path if facts.persistent() else None)
            session.entries[api.name] = entries
        notices: list[str] = []
        is_subagent = facts.root_session_id != session_id
        ui = facts.display.ui(api.name, main=not is_subagent)
        context = SessionContext(
            session_id=session_id,
            is_subagent=is_subagent,
            state={},
            entries=entries,
            notify=notices.append,
            control=facts.control,
            ui=ui,
            shared=session.shared,
        )
        # Core also takes it that way until the first answer tells.
        ui.hold_compaction(bool(api.handlers.get("context")))
        running = session.running[api.name] = _Running(api, context, ui, notices)
        return running

    async def _ask[T](
        self,
        running: _Running,
        handler: Callable[..., Any],
        event: Any,
        *kinds: type[T],
    ) -> T | None:
        """The handler's answer; None too when it failed, which the user is told."""
        try:
            answer = await self._handle(running, handler, event)
            _check(running.api, answer, *kinds)
        except _FAULTS as error:
            _tell(running, error)
            return None
        return answer

    async def _handle(
        self, running: _Running, handler: Callable[..., Any], event: Any
    ) -> Any:
        """Run an event handler, never two at once in one session."""
        async with running.lock:
            await _start(running)
            return await _invoke(
                running.api, handler, event, running.context, _HANDLER_TIMEOUT_S
            )

    async def _work(
        self,
        running: _Running,
        function: Callable[..., Any],
        argument: Any,
        *,
        timeout_s: float | None,
        context: SessionContext | None = None,
    ) -> Any:
        """Run a tool or a command.

        Beside everything else: one that waits for something must not hold up the
        tool or the command that would end the wait.
        """
        async with running.lock:
            await _start(running)
        return await _invoke(
            running.api, function, argument, context or running.context, timeout_s
        )


def _tell(running: _Running, fault: Exception) -> None:
    """Report a fault to the user, once in a session."""
    if not running.fault_told:
        running.fault_told = True
        running.notices.append(str(fault))


async def _start(running: _Running) -> None:
    if running.started:
        return
    running.started = True
    for handler in running.api.handlers.get("session_start", ()):
        await _invoke(
            running.api,
            handler,
            SessionStartEvent(),
            running.context,
            _HANDLER_TIMEOUT_S,
        )


async def _invoke(
    api: ExtensionAPI,
    function: Callable[..., Any],
    argument: Any,
    context: SessionContext,
    timeout_s: float | None,
) -> Any:
    cap = asyncio.timeout(timeout_s)
    try:
        async with cap:
            run = Run(cap)
            entered = RUN.set(run)
            try:
                answer = (
                    function(argument, context)
                    if inspect.iscoroutinefunction(function)
                    else await _in_thread(function, argument, context)
                )
                return (
                    await cast("Awaitable[Any]", answer) if _waits(answer) else answer
                )
            finally:
                RUN.reset(entered)
                run.end()
    except ToolError:
        raise
    except asyncio.CancelledError as error:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        # Of a task the extension stopped and waited for: nobody stops this one.
        raise _HandlerError(f"{api.name}: it waited for a cancelled task") from error
    # SystemExit too: from a task it would end the whole process.
    except (Exception, SystemExit) as error:
        if cap.expired():
            message = f"{api.name}: no answer within {timeout_s:.0f} s"
            raise _HandlerError(message) from error
        logger.warning("Extension %s failed", api.name, exc_info=True)
        message = f"{api.name}: {type(error).__name__}: {error}"
        raise _HandlerError(message) from error


async def _in_thread(function: Callable[..., Any], *args: Any) -> Any:
    """Run ``function`` on a thread of its own.

    Not ``asyncio.to_thread``: its few threads serve the whole app server, which
    would stop when extension tools that wait had taken them all. And a process
    waits for those threads at its end, while a daemon thread just stops. A thread
    cannot be interrupted: a cancelled call leaves it running and drops its answer.
    """
    loop = asyncio.get_running_loop()
    answered: asyncio.Future[Any] = loop.create_future()
    variables = contextvars.copy_context()

    def settle(answer: Any, error: BaseException | None) -> None:
        if answered.done():
            return
        if error is None:
            answered.set_result(answer)
        else:
            answered.set_exception(error)

    def run() -> None:
        answer, error = None, None
        try:
            answer = variables.run(function, *args)
        except BaseException as raised:
            error = raised
        # The loop is closed when Vibe ended first.
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, answer, error)

    threading.Thread(target=run, name="vibe-extension", daemon=True).start()
    return await answered


def _waits(answer: object) -> bool:
    return inspect.isawaitable(answer)


def _check(api: ExtensionAPI, answer: object, *kinds: type) -> None:
    if answer is not None and not isinstance(answer, kinds):
        raise _HandlerError(f"{api.name}: a handler answered {type(answer).__name__}")


def _binding_id(event: str) -> str:
    return f"extensions:{event}"


def _tool_name(call: Any) -> str:
    from mistralai_vibe_local_harness.vibe._hook_matcher import qualified_tool_name

    return qualified_tool_name(call)


def _text(content: Iterable[object]) -> str:
    from mistralai_vibe_local_harness.protocol import RustTextContentBlock

    return "\n".join(
        block.text for block in content if isinstance(block, RustTextContentBlock)
    )


def _with_text(
    content: Sequence[RustContentBlock], text: str
) -> list[RustContentBlock]:
    """``content`` with ``text`` for all its text; images and files stay."""
    from mistralai_vibe_local_harness.protocol import RustTextContentBlock

    others = [block for block in content if not isinstance(block, RustTextContentBlock)]
    return [RustTextContentBlock(text=text), *others]


def _installed(
    home: Path, earlier: Mapping[str, ExtensionAPI]
) -> tuple[list[ExtensionAPI], ExtensionsConfig, list[ConfigIssue]]:
    settings, problems = _settings(home / "config.toml")
    disabled = settings.disabled
    if os.environ.get(_SUBAGENT_DEPTH_VARIABLE, "0") != "0":
        disabled = [*disabled, *settings.disabled_in_subagents]
    loaded, more = load_extensions(
        home / "extensions", home / "extension-data", disabled=disabled, earlier=earlier
    )
    # Last: ``/login`` of an extension by the user goes before Vibe's.
    return [*loaded, account_commands()], settings, [*problems, *more]


def _settings(config: Path) -> tuple[ExtensionsConfig, list[ConfigIssue]]:
    """``[extensions]`` of the user's own file.

    Not of the merged configuration, to which a project adds: it could turn off an
    extension that guards the user's files, or let one spend more.
    """
    try:
        with config.open("rb") as file:
            document = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        # Vibe reports a file it cannot read.
        return ExtensionsConfig(), []
    try:
        return ExtensionsConfig.model_validate(document.get("extensions", {})), []
    except ValidationError as error:
        first = error.errors()[0]
        name = ".".join(["extensions", *map(str, first["loc"])])
        message = f"{name}: {first['msg']}; [extensions] is ignored"
        return ExtensionsConfig(), [ConfigIssue(file=str(config), message=message)]


def load_extensions(
    folder: Path,
    data_root: Path,
    *,
    disabled: Collection[str] = (),
    earlier: Mapping[str, ExtensionAPI] | None = None,
) -> tuple[list[ExtensionAPI], list[ConfigIssue]]:
    """The extensions in ``folder``, and why others were left out.

    One that does not load goes on as in ``earlier``, if it is there.
    """
    if not folder.is_dir():
        return [], []
    # Python remembers the files of a folder, and one may be new.
    importlib.invalidate_caches()
    loaded: list[ExtensionAPI] = []
    problems: list[ConfigIssue] = []
    commands: set[str] = set()
    shortcuts: set[str] = set()
    for path in sorted(folder.iterdir()):
        name = path.stem
        if name == ACCOUNTS:
            message = f"{name} is the name of a part of Vibe; give it another one"
            problems.append(ConfigIssue(file=str(path), message=message))
            continue
        if path.name.startswith(("_", ".")) or name in disabled:
            continue
        source = path / "__init__.py" if path.is_dir() else path
        if source.suffix != ".py" or not source.is_file():
            continue
        try:
            api = _load(name, source, data_root / name)
            _require_free(api, commands, shortcuts)
        # The module is the user's code and can raise anything, SystemExit too.
        except (Exception, SystemExit) as error:
            logger.warning("Extension %s did not load", source, exc_info=True)
            detail = (
                str(error)
                if isinstance(error, ExtensionLoadError)
                else f"{type(error).__name__}: {error}"
            )
            message = f"The extension {name} did not load: {detail}"
            api = (earlier or {}).get(name)
            if api is not None and _is_free(api, commands, shortcuts):
                message += " (its earlier version goes on)"
            else:
                api = None
            problems.append(ConfigIssue(file=str(source), message=message))
        if api is not None:
            commands |= api.commands.keys()
            shortcuts |= _shortcuts(api)
            loaded.append(api)
    return loaded, problems


def _shortcuts(api: ExtensionAPI) -> set[str]:
    return {each.shortcut for each in api.commands.values() if each.shortcut}


def _require_free(
    api: ExtensionAPI, commands: Collection[str], shortcuts: Collection[str]
) -> None:
    for name in sorted(api.commands):
        if name in commands:
            raise ExtensionLoadError(f"/{name} is another extension's")
    for shortcut in sorted(_shortcuts(api)):
        if shortcut in shortcuts:
            raise ExtensionLoadError(f"{shortcut} is another extension's")


def _is_free(
    api: ExtensionAPI, commands: Collection[str], shortcuts: Collection[str]
) -> bool:
    try:
        _require_free(api, commands, shortcuts)
    except ExtensionLoadError:
        return False
    return True


def _load(name: str, source: Path, data_dir: Path) -> ExtensionAPI:
    if not _NAME.fullmatch(name) or "__" in name:
        raise ExtensionLoadError(
            "its name must be lowercase letters, digits and single underscores"
        )
    module = _import(f"{_MODULE_PREFIX}{next(_loads)}_{name}", source)
    register: Any = getattr(module, "extension", None)
    if not callable(register):
        raise ExtensionLoadError("it has no function named extension")
    api = ExtensionAPI(name=name, data_dir=data_dir)
    register(api)
    if len(api.handlers.get("context", ())) > 1:
        # Edits name messages by index, and those of a second handler would name
        # the messages the first one changed.
        raise ExtensionLoadError("it can have one context handler")
    for tool in api.tools.values():
        if not _NAME.fullmatch(tool.name):
            raise ExtensionLoadError(f"{tool.name!r} is not a tool name")
        try:
            json.dumps(_definition(api, tool).model_dump(mode="json"))
        except (TypeError, ValueError) as error:
            # Later it would keep every session from opening.
            message = f"its tool {tool.name} is not valid: {error}"
            raise ExtensionLoadError(message) from error
    for command in api.commands.values():
        if not _COMMAND_NAME.fullmatch(command.name):
            raise ExtensionLoadError(f"{command.name!r} is not a command name")
        if not all(
            isinstance(text, str)
            for text in (command.description, command.argument_hint)
        ):
            raise ExtensionLoadError(f"/{command.name} needs a text as description")
        if command.shortcut and not _SHORTCUT.fullmatch(command.shortcut):
            raise ExtensionLoadError(f"{command.shortcut!r} cannot be a shortcut")
    keys = [each.shortcut for each in api.commands.values() if each.shortcut]
    if len(keys) != len(set(keys)):
        raise ExtensionLoadError("two of its commands have the same shortcut")
    return api


def _definition(api: ExtensionAPI, tool: Tool) -> RustProvidedToolDefinition:
    from mistralai_vibe_local_harness.protocol import RustProvidedToolDefinition

    return RustProvidedToolDefinition(
        # Core refuses the whole configuration over a tool named like a built-in,
        # and an author cannot know them all.
        name=f"{api.name}__{tool.name}",
        description=tool.description,
        input_schema=dict(tool.input_schema),
        exposure="direct",
    )


def _import(module_name: str, source: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        module_name,
        source,
        submodule_search_locations=(
            [str(source.parent)] if source.name == "__init__.py" else None
        ),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Before it runs: a package imports its own modules through this entry.
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[module_name]
        raise
    return module


__all__ = [
    "EXTENSION_GROUP",
    "EXTENSION_INPUT_BINDING_ID",
    "ExtensionHost",
    "ExtensionSessionFacts",
    "ExtensionSessionLookup",
    "load_extensions",
]
