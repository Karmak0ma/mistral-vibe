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
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import shutil
from typing import TYPE_CHECKING, Any, Final, cast
from weakref import WeakMethod

from vibe.app_server._account_commands import NAME as ACCOUNTS, account_commands
from vibe.app_server._extension_calls import (
    FAULTS,
    HANDLER_TIMEOUT_S,
    HandlerError,
    Running,
    check,
    invoke,
    start,
    tell,
)
from vibe.app_server._extension_hooks import ExtensionHooks
from vibe.app_server._extension_loading import installed_extensions, tool_definition
from vibe.app_server._extension_ui import ExtensionDisplay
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
    Command,
    CommandResult,
    ContextEvent,
    EditMessages,
    EntryLog,
    ExtensionAPI,
    Message,
    SessionContext,
    SessionControl,
    SessionEndEvent,
    ToolError,
    ToolInvocation,
    TurnSettledEvent,
)
from vibe.extensions._entry_log import MessageNames
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import RustToolGroupDefinition
    from mistralai_vibe_local_harness.vibe import (
        ContextProjection,
        ContextProjectionRequest,
    )

# The one group with the tools of every extension.
EXTENSION_GROUP: Final = "extensions"
_OFF_VARIABLE: Final = "VIBE_NO_EXTENSIONS"
STATE_DIRNAME: Final = "extensions"
_COMMAND_TIMEOUT_S: Final = 60.0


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


@dataclass(slots=True)
class _Session:
    """One open session or subagent."""

    root_session_id: str
    running: dict[str, Running] = field(default_factory=dict)
    # Apart from ``running``: a reloaded extension goes on with the same log. A
    # session that is not saved has its entries nowhere else.
    entries: dict[str, EntryLog] = field(default_factory=dict)
    # Of all these logs, so that a history is hashed once and not for each extension.
    naming: MessageNames = field(default_factory=MessageNames)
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
        # The root sessions of subagents, as the target runtime named them.
        self._roots: dict[str, str] = {}
        # ``turn_settled`` handlers at work, by root session.
        self._settling: dict[str, set[asyncio.Task[None]]] = {}
        self.settings = ExtensionsConfig()
        # As a terminal last read it. Here, because it does not read it again when it
        # goes to another session.
        self.account: AccountView | None = None
        self.hooks = ExtensionHooks(self)
        # Why some extensions were left out.
        self.issues: list[ConfigIssue] = []

    @classmethod
    def installed(cls, home: Path) -> ExtensionHost:
        """The host of the extensions in ``home``, the user's Vibe folder."""
        if os.environ.get(_OFF_VARIABLE) or not (home / "extensions").is_dir():
            return cls([account_commands()])
        loaded, settings, issues = installed_extensions(home, {})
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
                installed_extensions, home, dict(self._extensions)
            )
            # No await from here until the old ones are out: nothing may start
            # work in a session for an extension that is about to go.
            self._extensions = {api.name: api for api in loaded}
            ended: list[Running] = []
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
        await asyncio.gather(*(self.begin(session_id, api) for api in apis))

    def adopt(self, session_id: str, root_session_id: str) -> None:
        """Know a subagent before its root session lists it."""
        self._roots[session_id] = root_session_id

    async def begin(self, session_id: str, api: ExtensionAPI) -> None:
        try:
            running = self._open(session_id, api)
        except RuntimeError:
            return  # The session closed in the meantime.
        try:
            async with running.lock:
                await start(running)
        except FAULTS as error:
            tell(running, error)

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
        """What the target runtime leaves out: it has no seam to edit a request."""
        return [
            ConfigIssue(
                file=str(self._home / "config.toml") if self._home else "",
                message=f"The extension {api.name} cannot edit the context with"
                " experimental_target_runtime, which runs no context handler",
            )
            for api in self._extensions.values()
            if api.handlers.get("context")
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
            tool_definition(api, tool)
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
            except HandlerError as error:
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
                    raise HandlerError(f"{api.name}: /{name} gave no CommandResult")
            except FAULTS as error:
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
                given = await self.handle(running, handler, event)
                check(api, given, EditMessages)
                answer = given or answer
            failed = False
        except FAULTS as error:
            tell(running, error)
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
        for session_id in ended:
            self._roots.pop(session_id, None)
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
            for running, handler in self.handlers(session_id, "turn_settled"):
                await self.ask(running, handler, event)
        except Exception:
            logger.warning("A turn's end was not reported", exc_info=True)

    async def _end(self, ended: Iterable[Running], event: SessionEndEvent) -> None:
        async def end(running: Running) -> None:
            for handler in running.api.handlers.get("session_end", ()):
                await self.ask(running, handler, event)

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

    def handlers(
        self, session_id: str, event: str
    ) -> Iterator[tuple[Running, Callable[..., Any]]]:
        for name in list(self._extensions):
            # The one that is there now: a reload may come between two handlers.
            api = self._extensions.get(name)
            if api is None or not (handlers := api.handlers.get(event)):
                continue
            running = self._open(session_id, api)
            for handler in list(handlers):
                yield running, handler

    def _open(self, session_id: str, api: ExtensionAPI) -> Running:
        session = self._sessions.get(session_id)
        running = None if session is None else session.running.get(api.name)
        if running is not None and running.api is api:
            return running
        if self._extensions.get(api.name) is not api:
            raise RuntimeError(f"extension {api.name} was replaced")
        lookups = [lookup for method in self._lookups if (lookup := method())]
        names = [session_id, self._roots.get(session_id, session_id)]
        found = (lookup(name) for name in names for lookup in lookups)
        facts = next((facts for facts in found if facts is not None), None)
        if facts is None:
            raise RuntimeError(f"session {session_id} is not open")
        if session is None:
            session = self._sessions[session_id] = _Session(facts.root_session_id)
        entries = session.entries.get(api.name)
        if entries is None:
            folder = unified_session_dir(facts.storage_root, session_id)
            path = folder / STATE_DIRNAME / f"{api.name}.jsonl"
            entries = EntryLog(
                lambda: path if facts.persistent() else None, session.naming
            )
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
        running = session.running[api.name] = Running(api, context, ui, notices)
        return running

    async def ask[T](
        self, running: Running, handler: Callable[..., Any], event: Any, *kinds: type[T]
    ) -> T | None:
        """The handler's answer; None too when it failed, which the user is told."""
        try:
            answer = await self.handle(running, handler, event)
            check(running.api, answer, *kinds)
        except FAULTS as error:
            tell(running, error)
            return None
        return answer

    async def handle(
        self, running: Running, handler: Callable[..., Any], event: Any
    ) -> Any:
        """Run an event handler, never two at once in one session."""
        async with running.lock:
            await start(running)
            return await invoke(
                running.api, handler, event, running.context, HANDLER_TIMEOUT_S
            )

    async def _work(
        self,
        running: Running,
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
            await start(running)
        return await invoke(
            running.api, function, argument, context or running.context, timeout_s
        )


__all__ = [
    "EXTENSION_GROUP",
    "ExtensionHost",
    "ExtensionSessionFacts",
    "ExtensionSessionLookup",
]
