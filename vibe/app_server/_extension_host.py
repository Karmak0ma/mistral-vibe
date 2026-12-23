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
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import importlib.util
import inspect
from pathlib import Path
import re
import shutil
import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any, Final, cast
from weakref import WeakMethod

from vibe.app_server._tool_calls import (
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolRunner,
    ToolSucceeded,
)
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server.models import ConfigIssue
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
    SessionEndEvent,
    SessionStartEvent,
    ToolCallEvent,
    ToolError,
    ToolInvocation,
    ToolResultEvent,
    TurnEndEvent,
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
        RustToolGroupDefinition,
    )
    from mistralai_vibe_local_harness.vibe import (
        ContextProjection,
        ContextProjectionRequest,
        HookContext,
        HookHandlers,
    )

EXTENSION_GROUP_PREFIX: Final = "extension_"
_STATE_DIRNAME: Final = "extensions"
_MODULE_PREFIX: Final = "vibe_extension_"
_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
_COMMAND_NAME: Final = re.compile(r"[a-z][a-z0-9_-]*")

_HANDLER_TIMEOUT_S: Final = 15.0
_COMMAND_TIMEOUT_S: Final = 60.0
_TOOL_TIMEOUT_S: Final = 600.0


@dataclass(frozen=True, slots=True)
class ExtensionSessionFacts:
    """What the host asks of a session it runs extensions for."""

    storage_root: str
    persistent: bool
    cwd: Path
    # The session's own ID, or for a subagent the one it runs under.
    root_session_id: str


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
    root_session_id: str
    # What the user is told at the next model call.
    notices: list[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: bool = False
    fault_told: bool = False


class ExtensionHost:
    def __init__(self, extensions: Sequence[ExtensionAPI] = ()) -> None:
        self._extensions = {api.name: api for api in extensions}
        self._running: dict[str, dict[str, _Running]] = {}
        self._lookups: list[WeakMethod[ExtensionSessionLookup]] = []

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
        return any("context" in api.handlers for api in self._extensions.values())

    @property
    def commands(self) -> list[Command]:
        return [
            command
            for api in self._extensions.values()
            for command in api.commands.values()
        ]

    @property
    def group_names(self) -> list[str]:
        """The tool groups of :meth:`tool_groups`."""
        return [
            f"{EXTENSION_GROUP_PREFIX}{api.name}"
            for api in self._extensions.values()
            if api.tools
        ]

    def tool_groups(self) -> list[RustToolGroupDefinition]:
        from mistralai_vibe_local_harness.protocol import (
            RustProvidedToolDefinition,
            RustToolGroupDefinition,
        )

        return [
            RustToolGroupDefinition(
                name=f"{EXTENSION_GROUP_PREFIX}{api.name}",
                description=f"Tools of the user's extension {api.name}.",
                tools=[
                    RustProvidedToolDefinition(
                        # Core refuses the whole configuration over a tool named
                        # like a built-in, and an author cannot know them all.
                        name=f"{api.name}__{tool.name}",
                        description=tool.description,
                        input_schema=dict(tool.input_schema),
                        exposure="direct",
                    )
                    for tool in api.tools.values()
                ],
            )
            for api in self._extensions.values()
            if api.tools
        ]

    def tool_runner(self, session_id: str) -> ToolRunner:
        async def run(call: ToolCall) -> ToolOutcome:
            api = self._extensions[call.group.removeprefix(EXTENSION_GROUP_PREFIX)]
            tool = api.tools[call.tool.removeprefix(f"{api.name}__")]
            running = self._open(session_id, api)
            invocation = ToolInvocation(call.tool_call_id, dict(call.arguments))
            try:
                text = await self._call(
                    running, tool.run, invocation, timeout_s=_TOOL_TIMEOUT_S
                )
            except ToolError as error:
                return ToolFailed(code="refused", message=str(error))
            except _HandlerError as error:
                return ToolFailed(code="extension_failed", message=str(error))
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
            before, running.notices[:] = list(running.notices), []
            try:
                result = await self._call(
                    running, command.run, args, timeout_s=_COMMAND_TIMEOUT_S
                )
                if not isinstance(result, CommandResult):
                    raise _HandlerError(f"{api.name}: /{name} gave no CommandResult")
            except _FAULTS as error:
                result = CommandResult(text=str(error))
            # The user is waiting for this answer, so what the command notified
            # belongs to it and not to the next model call.
            text = "\n".join(filter(None, [*running.notices, result.text]))
            running.notices[:] = before
            return CommandResult(text=text, prompt=result.prompt)
        return None

    def projections(self, session_id: str) -> list[tuple[str, ContextProjection]]:
        """One for each extension: they also carry its notices to the user."""

        def of(api: ExtensionAPI) -> ContextProjection:
            async def project(request: ContextProjectionRequest) -> dict[str, object]:
                return await self._project(api, request)

            return project

        return [(name, of(api)) for name, api in self._extensions.items()]

    async def _project(
        self, api: ExtensionAPI, request: ContextProjectionRequest
    ) -> dict[str, object]:
        running = self._open(request.session_id, api)
        messages = cast("list[Message]", request.messages)
        running.context.entries.show(messages)
        event = ContextEvent(
            messages=messages,
            purpose=request.purpose,
            turn_id=request.turn_id,
            model=request.model,
            provider=request.provider,
            context_window=request.context_window,
            context_tokens=request.context_tokens,
        )
        edits: list[Mapping[str, Any]] = []
        for handler in api.handlers.get("context", ()):
            answer = await self._ask(running, handler, event, EditMessages)
            if answer is not None:
                edits.extend(answer.edits)
        notices, running.notices[:] = list(running.notices), []
        return {"edits": edits, "notices": notices}

    async def end_session(self, root_session_id: str) -> None:
        """End a session and the subagents that ran under it."""
        ended = [
            running
            for of_session in self._running.values()
            for running in of_session.values()
            if running.root_session_id == root_session_id
        ]
        for running in ended:
            self._running.pop(running.context.session_id, None)
        for running in ended:
            for handler in running.api.handlers.get("session_end", ()):
                await self._ask(running, handler, SessionEndEvent())

    def copy_state(self, storage_root: str, source_id: str, fork_id: str) -> None:
        """Give a fork the saved entries of its source.

        The fork shows only those pinned to history it kept.
        """
        source = unified_session_dir(storage_root, source_id) / _STATE_DIRNAME
        target = unified_session_dir(storage_root, fork_id) / _STATE_DIRNAME
        try:
            shutil.copytree(source, target, dirs_exist_ok=True)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not copy extension state to a fork", exc_info=True)
        self._running.pop(fork_id, None)

    def hook_handlers(self) -> HookHandlers:
        """The Runtime's hook bodies, by the binding IDs of :meth:`hook_bindings`."""
        from mistralai_vibe_local_harness.vibe import (
            AcceptOrRetryPostAgentHandler,
            HookHandlers,
        )

        def bodies(event: str, build: Callable[[ExtensionAPI], Any]) -> dict[str, Any]:
            return {
                _binding_id(api.name, event): build(api)
                for api in self._extensions.values()
                if event in api.handlers
            }

        return HookHandlers(
            pre_agent_turn=bodies("input", self._input_handler),
            pre_tool_call=bodies("tool_call", self._tool_call_handler),
            post_tool_call=bodies("tool_result", self._tool_result_handler),
            # It never replaces the reply, which may therefore stream.
            post_agent_turn=bodies(
                "turn_end",
                lambda api: AcceptOrRetryPostAgentHandler(self._turn_end_handler(api)),
            ),
        )

    def hook_bindings(self, order: int) -> list[RustHarnessHookBinding]:
        from mistralai_vibe_local_harness.protocol import (
            RustAlwaysHookSelector,
            RustHarnessHookBinding,
        )

        points = {
            "input": "pre_agent_turn",
            "tool_call": "pre_tool_call",
            "tool_result": "post_tool_call",
            "turn_end": "post_agent_turn",
        }
        bound = [
            (api.name, event, point)
            for api in self._extensions.values()
            for event, point in points.items()
            if event in api.handlers
        ]
        return [
            RustHarnessHookBinding.model_validate({
                "id": _binding_id(name, event),
                "point": point,
                "order": order + index,
                "selector": RustAlwaysHookSelector(),
            })
            for index, (name, event, point) in enumerate(bound)
        ]

    def _input_handler(self, api: ExtensionAPI) -> Any:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreAgentTurnContinue,
            RustPreAgentTurnHookResult,
            RustTextContentBlock,
        )

        async def handle(
            hook_input: RustPreAgentTurnHookInput, hook: HookContext
        ) -> RustPreAgentTurnHookResult:
            content = list(hook_input.user_content)
            # A Turn that starts on context has no message of the user's.
            if hook_input.input_kind == "user":
                running = self._open(hook.session_id, api)
                for handler in api.handlers["input"]:
                    event = InputEvent(_text(content))
                    answer = await self._ask(
                        running, handler, event, ReplaceText, Block
                    )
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

        return handle

    def _tool_call_handler(self, api: ExtensionAPI) -> Any:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreToolCallContinue,
            RustPreToolCallHookResult,
            RustTextContentBlock,
        )

        def refused(reason: str) -> RustPreToolCallHookResult:
            block = RustTextContentBlock(text=reason)
            return RustPreToolCallHookResult(output=RustHookSkip(reason=[block]))

        async def handle(
            hook_input: RustPreToolCallHookInput, hook: HookContext
        ) -> RustPreToolCallHookResult:
            call = hook_input.tool_call
            arguments = dict(call.call.arguments)
            running = self._open(hook.session_id, api)
            for handler in api.handlers["tool_call"]:
                event = ToolCallEvent(_tool_name(call.call), call.call_id, arguments)
                try:
                    answer = await self._call(running, handler, event)
                    _check(api, answer, ReplaceArguments, Block)
                except _FAULTS as error:
                    return refused(f"Refused, because its check failed. {error}")
                if isinstance(answer, Block):
                    return refused(answer.reason)
                if isinstance(answer, ReplaceArguments):
                    arguments = dict(answer.arguments)
            return RustPreToolCallHookResult(
                output=RustPreToolCallContinue(effective_arguments=arguments)
            )

        return handle

    def _tool_result_handler(self, api: ExtensionAPI) -> Any:
        from mistralai.vibe.harness._tool_result_text import structured_content_text

        from mistralai_vibe_local_harness.protocol import (
            RustPostToolCallHookResult,
            RustPostToolCallOutput,
            RustToolFailureResult,
        )

        async def handle(
            hook_input: RustPostToolCallHookInput, hook: HookContext
        ) -> RustPostToolCallHookResult:
            call, result = hook_input.tool_call, hook_input.tool_result
            running = self._open(hook.session_id, api)
            for handler in api.handlers["tool_result"]:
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
                content = _with_text(result.content, answer.text)
                result = result.model_copy(update={"content": content})
            return RustPostToolCallHookResult(
                output=RustPostToolCallOutput(tool_result=result)
            )

        return handle

    def _turn_end_handler(self, api: ExtensionAPI) -> Any:
        from mistralai_vibe_local_harness.protocol import (
            RustAcceptCandidate,
            RustCompletionHookAccept,
            RustPostAgentTurnHookResult,
        )

        async def handle(
            hook_input: RustCompletionHookInput, hook: HookContext
        ) -> RustPostAgentTurnHookResult:
            running = self._open(hook.session_id, api)
            event = TurnEndEvent(_text(hook_input.candidate.message.content))
            for handler in api.handlers["turn_end"]:
                await self._ask(running, handler, event)
            return RustPostAgentTurnHookResult(
                output=RustCompletionHookAccept(acceptance=RustAcceptCandidate())
            )

        return handle

    def _open(self, session_id: str, api: ExtensionAPI) -> _Running:
        of_session = self._running.setdefault(session_id, {})
        running = of_session.get(api.name)
        if running is None:
            lookups = [lookup for method in self._lookups if (lookup := method())]
            found = (lookup(session_id) for lookup in lookups)
            facts = next((facts for facts in found if facts is not None), None)
            if facts is None:
                raise RuntimeError(f"session {session_id} is not open")
            folder = unified_session_dir(facts.storage_root, session_id)
            path = folder / _STATE_DIRNAME / f"{api.name}.jsonl"
            notices: list[str] = []
            running = of_session[api.name] = _Running(
                api,
                SessionContext(
                    session_id=session_id,
                    cwd=facts.cwd,
                    is_subagent=facts.root_session_id != session_id,
                    state={},
                    entries=EntryLog(path if facts.persistent else None),
                    notify=notices.append,
                ),
                facts.root_session_id,
                notices,
            )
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
            answer = await self._call(running, handler, event)
            _check(running.api, answer, *kinds)
        except _FAULTS as error:
            if not running.fault_told:
                running.fault_told = True
                running.notices.append(str(error))
            return None
        return answer

    async def _call(
        self,
        running: _Running,
        handler: Callable[..., Any],
        event: Any,
        *,
        timeout_s: float = _HANDLER_TIMEOUT_S,
    ) -> Any:
        async with running.lock:
            if not running.started:
                running.started = True
                for start in running.api.handlers.get("session_start", ()):
                    await _invoke(running, start, SessionStartEvent(), timeout_s)
            return await _invoke(running, handler, event, timeout_s)


async def _invoke(
    running: _Running, handler: Callable[..., Any], event: Any, timeout_s: float
) -> Any:
    try:
        async with asyncio.timeout(timeout_s):
            # A thread cannot be stopped: past its time a plain function goes on
            # alone, and its answer is dropped.
            answer = (
                handler(event, running.context)
                if inspect.iscoroutinefunction(handler)
                else await asyncio.to_thread(handler, event, running.context)
            )
            return await cast("Awaitable[Any]", answer) if _waits(answer) else answer
    except ToolError:
        raise
    except TimeoutError as error:
        raise _HandlerError(
            f"{running.api.name}: no answer within {timeout_s:.0f} s"
        ) from error
    except Exception as error:
        logger.warning("Extension %s failed", running.api.name, exc_info=True)
        raise _HandlerError(
            f"{running.api.name}: {type(error).__name__}: {error}"
        ) from error


def _waits(answer: object) -> bool:
    return inspect.isawaitable(answer)


def _check(api: ExtensionAPI, answer: object, *kinds: type) -> None:
    if answer is not None and not isinstance(answer, kinds):
        raise _HandlerError(f"{api.name}: a handler answered {type(answer).__name__}")


def _binding_id(name: str, event: str) -> str:
    return f"extension:{name}:{event}"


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


def load_extensions(
    folder: Path, data_root: Path
) -> tuple[list[ExtensionAPI], list[ConfigIssue]]:
    """The extensions in ``folder``, and why others were left out."""
    if not folder.is_dir():
        return [], []
    loaded: list[ExtensionAPI] = []
    problems: list[ConfigIssue] = []
    commands: set[str] = set()
    for path in sorted(folder.iterdir()):
        if path.name.startswith(("_", ".")):
            continue
        source = path / "__init__.py" if path.is_dir() else path
        if source.suffix != ".py" or not source.is_file():
            continue
        name = path.stem
        try:
            api = _load(name, source, data_root / name)
            taken = commands & api.commands.keys()
            if taken:
                raise ExtensionLoadError(f"/{min(taken)} is another extension's")
        # The module is the user's code and can raise anything, SystemExit too.
        except (Exception, SystemExit) as error:
            logger.warning("Extension %s did not load", source, exc_info=True)
            detail = (
                str(error)
                if isinstance(error, ExtensionLoadError)
                else f"{type(error).__name__}: {error}"
            )
            message = f"The extension {name} did not load: {detail}"
            problems.append(ConfigIssue(file=str(source), message=message))
            continue
        commands |= api.commands.keys()
        loaded.append(api)
    return loaded, problems


def _load(name: str, source: Path, data_dir: Path) -> ExtensionAPI:
    if not _NAME.fullmatch(name) or "__" in name:
        raise ExtensionLoadError(
            "its name must be lowercase letters, digits and single underscores"
        )
    module = _import(f"{_MODULE_PREFIX}{name}", source)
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
    for command in api.commands.values():
        if not _COMMAND_NAME.fullmatch(command.name):
            raise ExtensionLoadError(f"{command.name!r} is not a command name")
    return api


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
    "EXTENSION_GROUP_PREFIX",
    "ExtensionHost",
    "ExtensionSessionFacts",
    "ExtensionSessionLookup",
    "load_extensions",
]
