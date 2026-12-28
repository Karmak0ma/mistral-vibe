"""What a Python extension does to a root session and knows of it: messages,
interruptions, questions to a model, how each turn ended, the tokens and the plan.

``vibe.extensions.SessionContext`` promises an extension that it can call these from
any thread and that a message is delivered once. This module keeps both promises:
everything goes through one queue on the event loop of the session.

A message takes one of three ways, tried again until one of them takes it:

- A turn runs: it joins that turn, as a message from another session does.
- None runs, and it may wake the session: it starts a turn.
- Otherwise it goes into the history at once, where the next turn's model reads it.
  Nothing is kept aside, so a message outlives the process as the history does.

An extension can answer the end of every turn with a message, so without a limit it
could spend the user's money for as long as Vibe is open. The limits work like those
of Vibe's own wake turns: a number of messages since the user last wrote, and none
after the user stopped a turn. A message past them takes the third way.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import uuid4

from pydantic import ValidationError

from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._request_origin import FROM_SESSION_META_KEY
from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._extension_completions import (
    Question,
    ask_model,
    offered_models,
    settle,
)
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_follower import EndedTurn, SessionFollowerConsumer
from vibe.app_server._session_message import SessionMessageInjectParams
from vibe.app_server._unified_subscriptions import logged
from vibe.app_server._untyped_prompts import (
    NOT_TYPED_BY_USER,
    SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
)
from vibe.app_server.models import (
    CompletedEffectState,
    ContentBlock,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicTurnStatus,
    TextContentBlock,
    TodoEffectDetail,
    TodoEffectOutput,
    TodoEffectStatus,
)
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    TurnInterruptParams,
    TurnSteerParams,
)
from vibe.core.trusted_folders import (
    linked_worktree_repository,
    maybe_build_workspace_trust_prompt,
)
from vibe.extensions import (
    Completion,
    FolderTrust,
    Model,
    PlanLimit,
    Reply,
    SessionUsage,
    Todo,
    TodoStatus,
    TurnOutcome,
    TurnSettledEvent,
)
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from vibe.app_server._runtime import UnifiedSessionContext
    from vibe.app_server._session_backend_port import SessionBackendResult
    from vibe.app_server._session_commands import SessionCommands
    from vibe.app_server._utility_call_context import UtilityCallContext
    from vibe.app_server._wake_entry import WakeEntry
    from vibe.app_server.protocol import (
        RuntimeSnapshot,
        TurnInterruptResponse,
        TurnStartParams,
    )

logger = logging.getLogger(__name__)

# Not one of the user's reasons: what an extension stopped, it may start again.
EXTENSION_INTERRUPT: Final = "Stopped by an extension"
# How long until the ways are tried again when the session is busy with something
# that is no turn, such as a compaction. Polled, because its ends are not reported.
_RETRY_S: Final = 0.5
_TODO_STATUS: Final[dict[TodoEffectStatus, TodoStatus]] = {
    TodoEffectStatus.PENDING: "pending",
    TodoEffectStatus.IN_PROGRESS: "in_progress",
    TodoEffectStatus.COMPLETED: "completed",
    TodoEffectStatus.CANCELLED: "cancelled",
}
# Smart approve takes what a user says for permission. This is not the user.
_NOT_THE_USER: Final[JsonObject] = {FROM_SESSION_META_KEY: {"role": "peer"}}


@dataclass(frozen=True, slots=True)
class _Message:
    text: str
    wake: bool
    # What `send` returned. Running from the start, so that nobody can cancel it.
    taken: Future[None] = field(default_factory=Future)

    def __post_init__(self) -> None:
        self.taken.set_running_or_notify_cancel()

    def lose(self, why: Exception) -> None:
        self.taken.set_exception(why)


class ExtendedSession(Protocol):
    """All that extensions get of a root session. Its adapter has it."""

    _closed: bool
    _subscription_tasks: set[asyncio.Task[Any]]

    @property
    def session_id(self) -> str: ...
    @property
    def active_turn_id(self) -> str | None: ...
    @property
    def ephemeral(self) -> bool: ...
    @property
    def _context(self) -> UnifiedSessionContext: ...
    @property
    def _running(self) -> Any: ...
    @property
    def _runtime(self) -> RuntimeSnapshot: ...
    @property
    def _commands(self) -> SessionCommands: ...
    @property
    def _wake_entry(self) -> WakeEntry: ...
    @property
    def _scheduled_loops_enabled(self) -> bool: ...

    def _cwd_path(self) -> Path: ...
    def _utility_call_context(self) -> UtilityCallContext: ...
    def _active_selection_names(self) -> tuple[str | None, str | None]: ...
    def _publish_notice(self, message: str) -> None: ...
    async def _read_history_entries(self) -> list[PublicHistoryEntry]: ...
    async def _prepare_subscription_turn(self) -> None: ...
    async def _start_subscription_turn(
        self, params: TurnStartParams
    ) -> Callable[[], Awaitable[None]] | None: ...
    async def _inject_message_without_turn(
        self, params: SessionMessageInjectParams, content_meta: JsonObject | None = None
    ) -> Any | None: ...
    async def _save_after_injected_message(self, *, was_ephemeral: bool) -> None: ...
    async def interrupt_turn(
        self, params: TurnInterruptParams, *, reason: str | None = None
    ) -> SessionBackendResult[TurnInterruptResponse]: ...


class ExtensionMessages(SessionFollowerConsumer):
    """The ``SessionControl`` of one root session."""

    def __init__(self, adapter: ExtendedSession) -> None:
        self._adapter = adapter
        # None in a session that no event loop runs yet: nothing can call it then.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: list[_Message] = []
        self._delivering: asyncio.Task[None] | None = None
        self._interrupted_turn: str | None = None
        # Messages that joined a turn since the user last wrote. The wake turns are
        # counted from the history; these are in turns that already ran.
        self._joined = 0
        # The last thing the model said in the turn that runs.
        self._reply = ""
        # None until the plan is known from the history or from a new entry.
        self._todos: tuple[Todo, ...] | None = None

    # What an extension calls, from any thread.

    @property
    def interactive(self) -> bool:
        return self._adapter._scheduled_loops_enabled

    @property
    def cwd(self) -> Path:
        return self._adapter._cwd_path()

    @property
    def approval_policy(self) -> str:
        _, policy = self._adapter._active_selection_names()
        return policy or ""

    @property
    def model(self) -> str:
        return (
            self._adapter._context.config_orchestrator.config.get_active_model().alias
        )

    @property
    def thinking(self) -> str:
        # Not from the user's settings, which may leave it to the model.
        return self._adapter._running.adapter_config.active_model.thinking

    @property
    def usage(self) -> SessionUsage:
        stats = self._adapter._runtime.stats
        # The runtime's own "context window" is the threshold for a compaction, which
        # an extension that holds compactions goes past.
        context = self._adapter._running.core_config.settings.context
        return SessionUsage(
            context_tokens=stats.context_tokens,
            context_window=context.model_facts.context_window,
            input_tokens=stats.session_prompt_tokens,
            cached_input_tokens=stats.session_cached_tokens,
            output_tokens=stats.session_completion_tokens,
        )

    @property
    def todos(self) -> Sequence[Todo]:
        return self._todos or ()

    @property
    def plan_limits(self) -> Sequence[PlanLimit]:
        account = self._adapter._context.extensions.account
        if account is None or (budget := account.budget) is None:
            return ()
        # The platform may list the month among the windows as well.
        inner = [window for window in budget.windows if window.name != "month"]
        return (
            PlanLimit("month", budget.usage_percentage, budget.reset_at),
            *(PlanLimit(w.name, w.usage_percentage, w.resets_at) for w in inner),
        )

    @property
    def models(self) -> Sequence[Model]:
        return offered_models(self._adapter._context.config_orchestrator.config)

    def complete(
        self,
        prompt: str,
        *,
        model: str,
        system: str,
        thinking: str | None,
        on_text: Callable[[str], None] | None,
    ) -> Completion:
        question = Question(prompt, model, system, thinking, on_text)
        answered: Future[Reply] = Future()
        self._from_any_thread().call_soon_threadsafe(self._ask, question, answered)
        return Completion(answered)

    def folder_trust(self, folder: Path) -> FolderTrust:
        # The session's own store: it also knows what was trusted for this session.
        store = self._adapter._context.harness_files.trust_store
        decision = store.is_trusted(folder)
        if decision is None and (repository := linked_worktree_repository(folder)):
            # The same project in one more place. Vibe itself asks about each worktree,
            # which would stop an extension that makes one to work in.
            decision = store.is_trusted(repository) or None
        if decision:
            return "trusted"
        asks = maybe_build_workspace_trust_prompt(folder, manager=store) is not None
        return "undecided" if asks else "untrusted"

    def send(self, text: str, *, wake: bool) -> Future[None]:
        message = _Message(text, wake)
        self._from_any_thread().call_soon_threadsafe(self._post, message)
        return message.taken

    def interrupt(self) -> None:
        self._from_any_thread().call_soon_threadsafe(self._interrupt)

    def on_this_loop(self) -> ExtensionMessages:
        """Ready for an extension; called on the event loop of the session."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
            self._spawn(self._read_todos())
        return self

    def start_extensions(self) -> None:
        """Let every extension begin, without waiting for the first turn."""
        self._spawn(
            self._adapter._context.extensions.start_session(self._adapter.session_id)
        )

    def _from_any_thread(self) -> asyncio.AbstractEventLoop:
        if self._loop is None or self._adapter._closed:
            raise RuntimeError("the session is closed")
        return self._loop

    # What the session reports.

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        if (todos := _todos(entry)) is not None:
            self._todos = todos
        if not isinstance(entry, PublicMessageEntry):
            return
        if entry.role == "user":
            if _typed_by_user(entry):
                self._joined = 0
        elif (
            entry.role == "assistant"
            and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
        ):
            self._reply = _text(entry)

    def history_reset(self) -> None:
        if self._loop is not None:
            self._spawn(self._read_todos())

    def turn_ended(self, ended: EndedTurn) -> None:
        reply, self._reply = self._reply, ""
        self._adapter._context.extensions.turn_settled(
            self._adapter.session_id, _settled(ended, reply)
        )

    # On the event loop.

    async def _read_todos(self) -> None:
        self._todos = None
        entries = await self._adapter._read_history_entries()
        # What was reported in the meantime is newer.
        if self._todos is None:
            found = (_todos(entry) for entry in reversed(entries))
            self._todos = next((todos for todos in found if todos is not None), ())

    def _ask(self, question: Question, answered: Future[Reply]) -> None:
        loop = asyncio.get_running_loop()
        context = self._adapter._context
        task = asyncio.create_task(
            ask_model(
                question,
                self._adapter._utility_call_context(),
                context.completion_budget.budget,
            )
        )
        # As in ``_spawn``: the session's close cancels it.
        self._adapter._subscription_tasks.add(task)
        task.add_done_callback(self._adapter._subscription_tasks.discard)
        task.add_done_callback(lambda ended: settle(answered, ended))

        def taken_back(future: Future[Reply]) -> None:
            if future.cancelled():
                loop.call_soon_threadsafe(task.cancel)

        answered.add_done_callback(taken_back)

    def _post(self, message: _Message) -> None:
        self._pending.append(message)
        if self._delivering is None:
            self._start_delivery()

    def _start_delivery(self) -> None:
        if self._adapter._closed:
            self._lose_all()
            return
        self._delivering = self._spawn(self._deliver_all())
        self._delivering.add_done_callback(self._delivery_ended)

    def _delivery_ended(self, task: asyncio.Task[None]) -> None:
        self._delivering = None
        if task.cancelled():
            self._lose_all()
        elif self._pending:
            # One batch could not be delivered. Those after it may be.
            self._start_delivery()

    def _lose_all(self) -> None:
        lost, self._pending = self._pending, []
        for message in lost:
            message.lose(RuntimeError("the session closed before it took the message"))

    def _spawn(self, work: Coroutine[object, object, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(logged(work, self._adapter.session_id))
        # Counts as work of the session, whose close cancels it.
        self._adapter._subscription_tasks.add(task)
        task.add_done_callback(self._adapter._subscription_tasks.discard)
        return task

    async def _deliver_all(self) -> None:
        while self._pending:
            # Together: what waited while a turn ended needs one turn, not several.
            batch = list(self._pending)
            try:
                delivered = await self._deliver(batch)
            except Exception as error:
                # None of the ways will take it later either.
                del self._pending[: len(batch)]
                for message in batch:
                    message.lose(error)
                self._adapter._publish_notice(
                    f"An extension's message for the agent was lost: {error}"
                )
                raise
            if delivered:
                del self._pending[: len(batch)]
                for message in batch:
                    message.taken.set_result(None)
            else:
                await asyncio.sleep(_RETRY_S)

    async def _deliver(self, batch: list[_Message]) -> bool:
        """Whether one of the ways took ``batch``."""
        content: list[ContentBlock] = [
            TextContentBlock(text=message.text) for message in batch
        ]
        turn_id = self._adapter.active_turn_id
        if turn_id is not None:
            # A turn that is being interrupted would take the message and end.
            # Past the limit, it has to end before the message can be left.
            if turn_id == self._interrupted_turn or await self._joined_enough():
                return False
            joined = await self._join(turn_id, content)
            self._joined += joined
            return joined
        held = None
        if self.interactive and any(message.wake for message in batch):
            held = await self._held_because()
            if held is None:
                return await self._wake(content)
        left = await self._leave(content)
        if left and held is not None:
            self._adapter._publish_notice(
                f"An extension has a message for the agent, which was not woken: {held}."
                " Send a message to continue."
            )
        return left

    async def _join(self, turn_id: str, content: list[ContentBlock]) -> bool:
        steer = TurnSteerParams(
            session_id=self._adapter.session_id,
            expected_turn_id=turn_id,
            message=content,
            client_user_message_id=str(uuid4()),
            user_display_content=_display(),
        )
        try:
            result = await harness_call(
                self._adapter._commands.steer_turn(steer, content_meta=_NOT_THE_USER)
            )
        except SessionBackendError as error:
            if error.code in {ProtocolErrorCode.STALE_TURN, ProtocolErrorCode.CONFLICT}:
                return False
            raise
        if result.after_response is not None:
            result.after_response()
        return True

    async def _wake(self, content: list[ContentBlock]) -> bool:
        await self._adapter._prepare_subscription_turn()
        run = await self._adapter._start_subscription_turn(
            ContextTurnStartParams(
                session_id=self._adapter.session_id,
                message=content,
                user_display_content=_display(),
            )
        )
        if run is None:
            return False
        await run()
        return True

    async def _leave(self, content: list[ContentBlock]) -> bool:
        was_ephemeral = self._adapter.ephemeral
        result = await self._adapter._inject_message_without_turn(
            SessionMessageInjectParams(
                session_id=self._adapter.session_id,
                input=content,
                as_message=True,
                client_user_message_id=str(uuid4()),
                user_display_content=_display(),
            ),
            _NOT_THE_USER,
        )
        if result is None:
            return False
        await self._adapter._save_after_injected_message(was_ephemeral=was_ephemeral)
        if result.after_response is not None:
            result.after_response()
        return True

    async def _held_because(self) -> str | None:
        wakes = self._adapter._wake_entry
        if await wakes.stopped_since_user():
            return "you stopped a turn since your last message"
        if not self._limit:
            return None
        turns = await wakes.wake_turns()
        if turns is None:
            return "Vibe could not find your last message to count its wake-ups"
        if self._spent(turns + self._joined):
            return f"extensions sent it {self._limit} since your last message"
        return None

    async def _joined_enough(self) -> bool:
        if not self._limit:
            return False
        # Without a message of the user's in reach, what joined is all there is.
        turns = await self._adapter._wake_entry.wake_turns() or 0
        return self._spent(turns + self._joined)

    @property
    def _limit(self) -> int:
        """0 for none."""
        return self._adapter._context.extensions.settings.max_messages

    def _spent(self, messages: int) -> bool:
        return 0 < self._limit <= messages

    def _interrupt(self) -> None:
        turn_id = self._adapter.active_turn_id
        if turn_id is None:
            return
        # At once, so that a message sent next waits for the end of this turn.
        self._interrupted_turn = turn_id
        self._spawn(self._interrupt_turn(turn_id))

    async def _interrupt_turn(self, turn_id: str) -> None:
        params = TurnInterruptParams(
            session_id=self._adapter.session_id, expected_turn_id=turn_id
        )
        try:
            result = await self._adapter.interrupt_turn(
                params, reason=EXTENSION_INTERRUPT
            )
        except SessionBackendError as error:
            # Accept a message for that turn again if it still runs after all.
            self._interrupted_turn = None
            if error.code is not ProtocolErrorCode.STALE_TURN:
                raise
            return
        if result.after_response is not None:
            result.after_response()


def _todos(entry: PublicHistoryEntry) -> tuple[Todo, ...] | None:
    """The plan that ``entry`` wrote or read, if it did."""
    if (
        not isinstance(entry, PublicEffectEntry)
        or not isinstance(entry.detail, TodoEffectDetail)
        or not isinstance(entry.state, CompletedEffectState)
    ):
        return None
    try:
        output = TodoEffectOutput.model_validate(entry.state.output)
    except ValidationError:
        return None
    return tuple(Todo(item.content, _TODO_STATUS[item.status]) for item in output.todos)


def _display() -> UserDisplayContent:
    """Marks a message as not typed by the user, in the history and for the limits."""
    return UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {
                "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
                "externalKey": "extensions",
                "eventKind": "message",
            }
        ],
    )


def _typed_by_user(entry: PublicMessageEntry) -> bool:
    if entry.source not in {"turn_start", "turn_steer"}:
        return False
    display = entry.user_display_content
    blocks = display.content if display is not None else []
    return not any(block.get("type") in NOT_TYPED_BY_USER for block in blocks)


def _text(entry: PublicMessageEntry) -> str:
    return "\n".join(
        block.text for block in entry.content if isinstance(block, TextContentBlock)
    )


def _settled(ended: EndedTurn, reply: str) -> TurnSettledEvent:
    turn = ended.turn
    if turn is None:
        # A queued turn started in the same update, which only happens after a
        # turn that ran to its end: the queue pauses after any other.
        return TurnSettledEvent("completed", reply, None)
    outcome: TurnOutcome
    match turn.status:
        case PublicTurnStatus.FAILED:
            outcome = "failed"
        case PublicTurnStatus.INTERRUPTED:
            outcome = "interrupted"
        case _:
            outcome = "completed"
    error = None if turn.error is None else turn.error.message
    return TurnSettledEvent(outcome, turn.final_answer or reply, error)


__all__ = ["EXTENSION_INTERRUPT", "ExtensionMessages"]
