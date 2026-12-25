"""Calls one function of an extension, so that its fault stays its own.

Whatever the function does, the caller gets its answer or a :data:`FAULTS` error: when
it raises, takes too long or answers with something else. A plain function runs on a
thread of its own, an async one on the event loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import suppress
import contextvars
from dataclasses import dataclass, field
import inspect
import threading
from typing import Any, Final, cast

from vibe.app_server._extension_ui import RUN, ExtensionUI, Run
from vibe.extensions import ExtensionAPI, SessionContext, SessionStartEvent, ToolError
from vibe.observability.logging import logger

HANDLER_TIMEOUT_S: Final = 15.0


class HandlerError(Exception):
    """A handler raised, took too long or answered with something else."""


# ToolError only means a refusal in a tool. Raised elsewhere it is a fault.
FAULTS: Final = (HandlerError, ToolError)


@dataclass(slots=True)
class Running:
    """One extension at work in one session."""

    api: ExtensionAPI
    context: SessionContext
    ui: ExtensionUI
    # What the user is told at the next model call.
    notices: list[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: bool = False
    fault_told: bool = False


def tell(running: Running, fault: Exception) -> None:
    """Report a fault to the user, once in a session."""
    if not running.fault_told:
        running.fault_told = True
        running.notices.append(str(fault))


async def start(running: Running) -> None:
    if running.started:
        return
    running.started = True
    for handler in running.api.handlers.get("session_start", ()):
        await invoke(
            running.api,
            handler,
            SessionStartEvent(),
            running.context,
            HANDLER_TIMEOUT_S,
        )


async def invoke(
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
                if _waits(answer):
                    answer = await cast("Awaitable[Any]", answer)
                # Of a lambda that only sends a message: no answer to an event.
                return None if isinstance(answer, Future) else answer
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
        raise HandlerError(f"{api.name}: it waited for a cancelled task") from error
    # SystemExit too: from a task it would end the whole process.
    except (Exception, SystemExit) as error:
        if cap.expired():
            message = f"{api.name}: no answer within {timeout_s:.0f} s"
            raise HandlerError(message) from error
        logger.warning("Extension %s failed", api.name, exc_info=True)
        message = f"{api.name}: {type(error).__name__}: {error}"
        raise HandlerError(message) from error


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


def check(api: ExtensionAPI, answer: object, *kinds: type) -> None:
    if answer is not None and not isinstance(answer, kinds):
        raise HandlerError(f"{api.name}: a handler answered {type(answer).__name__}")


__all__ = [
    "FAULTS",
    "HANDLER_TIMEOUT_S",
    "HandlerError",
    "Running",
    "check",
    "invoke",
    "start",
    "tell",
]
