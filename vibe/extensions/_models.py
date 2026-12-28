"""Asking a model outside the conversation: what an extension sees of it."""

from __future__ import annotations

import asyncio
from collections.abc import Generator, Sequence
from concurrent.futures import Future
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Model:
    """A model the user can pick in ``/model``."""

    # What ``SessionContext.complete`` takes and ``SessionContext.model`` is.
    alias: str
    # As ``/model`` shows it.
    name: str
    # Who gets what the model is asked, such as ``mistral`` or ``claude-code``.
    provider: str
    # What it offers, and the one it has when nothing else is asked for.
    thinking_levels: Sequence[str]
    thinking: str


@dataclass(frozen=True, slots=True)
class Reply:
    """What a model answered to ``SessionContext.complete``."""

    # Empty when the model wrote none.
    text: str
    # False when the text stops before its end, as at the model's output limit.
    complete: bool
    # The input includes what came from the provider's cache.
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


class ModelError(Exception):
    """A model could not be asked, or gave no answer. For the user to read."""


class Completion:
    """A question to a model, and its reply to come.

    ``await`` it in an async function, call ``result()`` in a plain one. Either raises
    ``ModelError`` when there is no reply. An async function that is cancelled takes its
    question back.
    """

    def __init__(self, reply: Future[Reply]) -> None:
        self._reply = reply

    def result(self) -> Reply:
        """Wait for the reply. For a plain function, which runs on a thread."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self._reply.result()
        # The reply comes in on this loop: waiting here would stop Vibe for good.
        raise RuntimeError("await the completion in an async function")

    def cancel(self) -> None:
        """Take the question back. Who waits gets a ``CancelledError``."""
        self._reply.cancel()

    def __await__(self) -> Generator[object, None, Reply]:
        return asyncio.wrap_future(self._reply).__await__()
