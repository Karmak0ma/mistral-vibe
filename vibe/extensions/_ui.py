"""What an extension shows the user in the terminal: questions and a status."""

from __future__ import annotations

import asyncio
from collections.abc import Generator, Sequence
from concurrent.futures import Future
from typing import Protocol


class Dialog[T]:
    """A question on the user's screen, and its answer to come.

    ``await dialog`` in an async function, ``dialog.result()`` in a plain one.
    """

    def __init__(self, answer: Future[T]) -> None:
        self._answer = answer

    def result(self) -> T:
        """Wait for the answer. For a plain function, which runs on a thread."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self._answer.result()
        # The answer comes in on this loop: waiting here would stop Vibe for good.
        raise RuntimeError("await the dialog in an async function")

    def __await__(self) -> Generator[object, None, T]:
        return asyncio.wrap_future(self._answer).__await__()


class SessionUI(Protocol):
    """The terminal of a session. Can be called from any thread.

    A dialog takes the place of the prompt until the user answers it, and waits its
    turn when another one is open. One whose function ends before the answer closes.
    So does every open dialog when the session closes. Without a terminal, as in
    ``vibe -p``, each is answered at once as if the user pressed Esc.
    """

    @property
    def available(self) -> bool:
        """Whether a terminal shows this session's dialogs."""
        ...

    def select(
        self, title: str, options: Sequence[str], *, detail: str = ""
    ) -> Dialog[str | None]:
        """Let the user choose one of ``options``. None after Esc."""
        ...

    def confirm(self, title: str, *, detail: str = "") -> Dialog[bool]:
        """Ask a yes-or-no question. False after Esc."""
        ...

    def input(self, title: str, *, detail: str = "") -> Dialog[str | None]:
        """Let the user type a text, which is never empty. None after Esc."""
        ...

    def set_status(self, text: str | None) -> None:
        """Show a few words in the bottom line until they change; None takes them away.

        Each extension has one place there. Does nothing in one of Vibe's own
        subagents: the line belongs to the main session.
        """
        ...


__all__ = ["Dialog", "SessionUI"]
