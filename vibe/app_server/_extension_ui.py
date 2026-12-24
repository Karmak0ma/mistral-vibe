"""The dialogs and status texts of Python extensions, for the client to show.

``vibe.extensions.SessionUI`` is what an extension sees of this. The client gets the
whole state after each change and compares it with what it shows. It reads the state
when it opens a session, too. So nothing has to be sent again after a switch of
sessions or a lost message, and a dialog that closed here closes there.

Vibe's own questions go to the client as callbacks. Those belong to a turn and are kept
in the history, and an extension also asks when no turn runs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final
from uuid import uuid4

from vibe.app_server.protocol import ExtensionDialogView, ExtensionUiState
from vibe.extensions import Dialog

_YES: Final = "Yes"
_NO: Final = "No"


class Run:
    """One call of an extension's function. Its time limit rests while the user is asked.

    Without that a handler would have 15 seconds for the user to read and decide.
    """

    def __init__(self, limit: asyncio.Timeout) -> None:
        self._limit = limit
        self._left: float | None = None
        self._open: list[_Open] = []
        self._over = False

    @property
    def over(self) -> bool:
        return self._over or self._limit.expired()

    def asks(self, dialog: _Open) -> None:
        if not self._open:
            when = self._limit.when()
            now = asyncio.get_running_loop().time()
            self._left = None if when is None else when - now
            self._limit.reschedule(None)
        self._open.append(dialog)

    def answered(self, dialog: _Open) -> None:
        self._open.remove(dialog)
        if not self._open and self._left is not None and not self.over:
            now = asyncio.get_running_loop().time()
            self._limit.reschedule(now + self._left)

    def end(self) -> None:
        """Nobody waits for the answers any more: take the questions away."""
        self._over = True
        for dialog in list(self._open):
            dialog.answer(None)


RUN: Final[ContextVar[Run | None]] = ContextVar("extension_run", default=None)
"""The call that code runs in. A thread of the call and tasks it starts see it too."""


@dataclass(slots=True, eq=False)
class _Open:
    view: ExtensionDialogView
    answer: Callable[[str | None], None]
    run: Run | None


class ExtensionUI:
    """The ``SessionUI`` of one extension in one session."""

    def __init__(self, screen: ExtensionScreen, extension: str, *, main: bool) -> None:
        self._screen = screen
        self._main = main
        self._closed = False
        self.extension = extension
        self.status: str | None = None
        self.dialogs: dict[str, _Open] = {}

    # What the extension calls, from any thread.

    @property
    def available(self) -> bool:
        return self._screen.shown and not self._closed

    def select(
        self, title: str, options: Sequence[str], *, detail: str = ""
    ) -> Dialog[str | None]:
        if not options:
            raise ValueError("a choice needs options")
        return self._ask(title, detail, list(options), lambda answer: answer)

    def confirm(self, title: str, *, detail: str = "") -> Dialog[bool]:
        return self._ask(title, detail, [_YES, _NO], lambda answer: answer == _YES)

    def input(self, title: str, *, detail: str = "") -> Dialog[str | None]:
        return self._ask(title, detail, None, lambda answer: answer)

    def set_status(self, text: str | None) -> None:
        # One line of plain text: control characters would act on the terminal.
        words = " ".join((text or "").split())
        status = "".join(filter(str.isprintable, words)) or None
        self._screen.call(self._set_status, status)

    def _ask[T](
        self,
        title: str,
        detail: str,
        options: list[str] | None,
        read: Callable[[str | None], T],
    ) -> Dialog[T]:
        if not title.strip():
            raise ValueError("a dialog needs a title")
        answered: Future[T] = Future()

        def answer(raw: str | None) -> None:
            if not answered.done():
                answered.set_result(read(raw))

        view = ExtensionDialogView(
            id=str(uuid4()),
            extension=self.extension,
            title=title,
            detail=detail,
            options=options,
        )
        self._screen.call(self._open, _Open(view, answer, RUN.get()), answered)
        return Dialog(answered)

    # On the event loop.

    def _open[T](self, dialog: _Open, answered: Future[T]) -> None:
        if not self.available:
            return dialog.answer(None)
        if dialog.run is not None and dialog.run.over:
            # A task that outlived the call that started it. It asks for itself.
            dialog.run = None
        self.dialogs[dialog.view.id] = dialog
        if dialog.run is not None:
            dialog.run.asks(dialog)
        # Also when the task that awaits it is cancelled.
        answered.add_done_callback(lambda _: self._gone(dialog))
        self._screen.changed()

    def _gone(self, dialog: _Open) -> None:
        del self.dialogs[dialog.view.id]
        if dialog.run is not None:
            dialog.run.answered(dialog)
        self._screen.changed()

    def _set_status(self, status: str | None) -> None:
        if self._closed or not self._main or status == self.status:
            return
        self.status = status
        self._screen.changed()

    def close(self) -> None:
        """The extension is gone from the session, and what it shows with it."""
        self._closed = True
        self.status = None
        for dialog in list(self.dialogs.values()):
            dialog.answer(None)
        self._screen.drop(self)


class ExtensionScreen:
    """What the extensions show in one main session, its subagents included."""

    def __init__(
        self,
        session_id: Callable[[], str],
        notify: Callable[[ExtensionUiState], Awaitable[None]],
    ) -> None:
        # Not the ID itself: a compaction changes it.
        self._session_id = session_id
        self._notify = notify
        self._loop: asyncio.AbstractEventLoop | None = None
        self._uis: list[ExtensionUI] = []
        # Whether a client has read the state, which only one that shows it does.
        self.shown = False
        self._unsent = False
        self._sending: asyncio.Task[None] | None = None

    def on_this_loop(self) -> ExtensionScreen:
        self._loop = asyncio.get_running_loop()
        return self

    def ui(self, extension: str, *, main: bool) -> ExtensionUI:
        ui = ExtensionUI(self, extension, main=main)
        self._uis.append(ui)
        return ui

    def read(self) -> ExtensionUiState:
        self.shown = True
        return self._state()

    def answer(self, dialog_id: str, answer: str | None) -> None:
        for ui in self._uis:
            if dialog := ui.dialogs.get(dialog_id):
                return dialog.answer(answer)
        # It closed while the answer was on its way, and nobody needs it.

    def call[*Args](self, function: Callable[[*Args], None], *args: *Args) -> None:
        if self._loop is None:
            raise RuntimeError("the session is closed")
        self._loop.call_soon_threadsafe(function, *args)

    def drop(self, ui: ExtensionUI) -> None:
        self._uis.remove(ui)
        self.changed()

    def changed(self) -> None:
        self._unsent = True
        if self.shown and self._sending is None:
            self._sending = asyncio.get_running_loop().create_task(self._send())

    async def _send(self) -> None:
        # One at a time, so that the newest state arrives last. What changes in the
        # meantime goes out together.
        try:
            while self._unsent:
                self._unsent = False
                await self._notify(self._state())
        finally:
            self._sending = None

    def _state(self) -> ExtensionUiState:
        uis = sorted(self._uis, key=lambda ui: ui.extension)
        return ExtensionUiState(
            session_id=self._session_id(),
            status=[ui.status for ui in uis if ui.status is not None],
            dialogs=[dialog.view for ui in uis for dialog in ui.dialogs.values()],
        )


__all__ = ["RUN", "ExtensionScreen", "ExtensionUI", "Run"]
