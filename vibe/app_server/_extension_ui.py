"""What Python extensions show in the terminal, for the client to draw.

``vibe.extensions.SessionUI`` is what an extension sees of this. The client gets the
whole state after each change and compares it with what it shows. It reads the state
when it opens a session, too. So nothing has to be sent again after a switch of
sessions or a lost message, and a dialog that closed here closes there.

Vibe's own questions go to the client as callbacks. Those belong to a turn and are kept
in the history, and an extension also asks when no turn runs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import uuid4

from vibe.app_server._extension_cards import SavedCards
from vibe.app_server._extension_screens import (
    OpenScreen,
    card_view,
    clean,
    row_views,
    sound,
)
from vibe.app_server.protocol import (
    ExtensionCardChange,
    ExtensionCardView,
    ExtensionDialogView,
    ExtensionPanelView,
    ExtensionScreenEvent,
    ExtensionUiState,
)
from vibe.extensions import Card, Dialog, Row

_YES: Final = "Yes"
_NO: Final = "No"
# More than anybody scrolls through beside the conversation.
_MAX_PANEL_ROWS: Final = 500


class Run:
    """One call of an extension's function. Its time limit rests while a dialog or a
    screen that it opened waits for the user.

    Without that a handler would have 15 seconds for the user to read and decide.
    """

    def __init__(self, limit: asyncio.Timeout) -> None:
        self._limit = limit
        self._left: float | None = None
        self._open: list[_Open | OpenScreen] = []
        self._over = False

    @property
    def over(self) -> bool:
        return self._over or self._limit.expired()

    def asks(self, dialog: _Open | OpenScreen) -> None:
        if not self._open:
            when = self._limit.when()
            now = asyncio.get_running_loop().time()
            self._left = None if when is None else when - now
            self._limit.reschedule(None)
        self._open.append(dialog)

    def answered(self, dialog: _Open | OpenScreen) -> None:
        self._open.remove(dialog)
        if not self._open and self._left is not None and not self.over:
            now = asyncio.get_running_loop().time()
            self._limit.reschedule(now + self._left)

    def end(self) -> None:
        """Nobody waits for the user any more: take the questions away."""
        self._over = True
        for dialog in list(self._open):
            dialog.end()


RUN: Final[ContextVar[Run | None]] = ContextVar("extension_run", default=None)
"""The call that code runs in. A thread of the call and tasks it starts see it too."""


@dataclass(slots=True, eq=False)
class _Open:
    view: ExtensionDialogView
    answer: Callable[[str | None], None]
    run: Run | None

    def end(self) -> None:
        self.answer(None)


class ExtensionUI:
    """The ``SessionUI`` of one extension in one session."""

    def __init__(
        self, display: ExtensionDisplay, extension: str, *, main: bool
    ) -> None:
        self._display = display
        self.main = main
        self._closed = False
        self.extension = extension
        self.status: str | None = None
        self.panel: ExtensionPanelView | None = None
        self.dialogs: dict[str, _Open] = {}
        self.holds_compaction = False

    # What the extension calls, from any thread.

    @property
    def available(self) -> bool:
        return self._display.shown and not self._closed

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
        status = " ".join(clean(text or "").split()) or None
        self._display.call(self._set_status, status)

    def set_panel(self, rows: Iterable[Row] | None, *, title: str = "") -> None:
        views = [] if rows is None else row_views(rows, _MAX_PANEL_ROWS)
        panel = None
        if views:
            name = clean(title).strip() or self.extension
            panel = ExtensionPanelView(extension=self.extension, title=name, rows=views)
        self._display.call(self._set_panel, panel)

    def show_call(self, call_id: str, card: Card | None) -> None:
        view = None if card is None else card_view(card)
        self._display.call(self._show_call, call_id, view)

    def screen(self, title: str, *, tick: float | None = None) -> OpenScreen:
        if not title.strip():
            raise ValueError("a screen needs a title")
        screen = OpenScreen(self.extension, clean(title), tick, self._display)
        self._display.call(self._open_screen, screen, RUN.get())
        return screen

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
        # What the user sees of each option.
        shown = {sound(option): option for option in options or ()}

        def answer(raw: str | None) -> None:
            if not answered.done():
                answered.set_result(read(raw if raw is None else shown.get(raw, raw)))

        view = ExtensionDialogView(
            id=str(uuid4()),
            extension=self.extension,
            title=sound(title),
            detail=sound(detail),
            options=None if options is None else list(shown),
        )
        self._display.call(self._open, _Open(view, answer, RUN.get()), answered)
        return Dialog(answered)

    # On the event loop.

    def hold_compaction(self, holds: bool) -> None:
        if holds != self.holds_compaction:
            self.holds_compaction = holds
            self._display.changed()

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
        self._display.changed()

    def _gone(self, dialog: _Open) -> None:
        del self.dialogs[dialog.view.id]
        if dialog.run is not None:
            dialog.run.answered(dialog)
        self._display.changed()

    def _set_status(self, status: str | None) -> None:
        if self._closed or not self.main or status == self.status:
            return
        self.status = status
        self._display.changed()

    def _set_panel(self, panel: ExtensionPanelView | None) -> None:
        if self._closed or not self.main or panel == self.panel:
            return
        self.panel = panel
        self._display.changed()

    def _show_call(self, call_id: str, card: ExtensionCardView | None) -> None:
        # Also in a subagent, which has a transcript too. And after the extension
        # closed: a tool that ends with the session still says how it ended.
        self._display.show_call(call_id, card)

    def _open_screen(self, screen: OpenScreen, run: Run | None) -> None:
        if not self.available:
            return screen.end()
        self._display.open(self, screen, run)

    def close(self) -> None:
        """The extension is gone from the session, and what it shows with it."""
        if self._closed:
            return
        self._closed = True
        self.status = None
        self.panel = None
        self.holds_compaction = False
        self._display.end_screens(self)
        for dialog in list(self.dialogs.values()):
            dialog.answer(None)
        self._display.drop(self)


class ExtensionDisplay:
    """What the extensions show in one main session, its subagents included."""

    def __init__(
        self,
        session_id: Callable[[], str],
        notify: Callable[[ExtensionUiState], Awaitable[None]],
        folder: Callable[[], Path | None],
    ) -> None:
        # Not the ID itself: a session can get another one.
        self._session_id = session_id
        self._notify = notify
        self._loop: asyncio.AbstractEventLoop | None = None
        self._uis: list[ExtensionUI] = []
        # The last one is on top.
        self._screens: dict[OpenScreen, ExtensionUI] = {}
        self._cards = SavedCards(folder)
        self._unsent_cards: dict[str, ExtensionCardChange] = {}
        # Whether a client has read the state, which only one that shows it does.
        self.shown = False
        self._unsent = False
        self._sending: asyncio.Task[None] | None = None

    def on_this_loop(self) -> ExtensionDisplay:
        self._loop = asyncio.get_running_loop()
        return self

    def ui(self, extension: str, *, main: bool) -> ExtensionUI:
        ui = ExtensionUI(self, extension, main=main)
        self._uis.append(ui)
        return ui

    def read(self) -> ExtensionUiState:
        self.shown = True
        return self._state(self._cards.all())

    def answer(self, dialog_id: str, answer: str | None) -> None:
        for ui in self._uis:
            if dialog := ui.dialogs.get(dialog_id):
                return dialog.answer(answer)
        # It closed while the answer was on its way, and nobody needs it.

    def input(self, events: Sequence[ExtensionScreenEvent]) -> None:
        """Hand what the user did to the screens it was done on."""
        for event in events:
            # One that is gone closed while the event was on its way.
            for screen in [s for s in self._screens if s.id == event.screen_id]:
                screen.take(event)

    def open(self, ui: ExtensionUI, screen: OpenScreen, run: Run | None) -> None:
        # As for a dialog: a task that outlived its call shows the screen for itself.
        if run is not None and run.over:
            run = None
        if run is not None:
            run.asks(screen)

        def gone() -> None:
            del self._screens[screen]
            if run is not None:
                run.answered(screen)
            self.changed()

        self._screens[screen] = ui
        screen.opened(gone)
        self.changed()

    def show_call(self, call_id: str, card: ExtensionCardView | None) -> None:
        change = self._cards.set(call_id, card)
        if change is not None:
            self._unsent_cards[call_id] = change
            self.changed()
        if not self._uis:
            # What session_end handlers show last. The process may end right after.
            self._cards.save()

    def end_screens(self, ui: ExtensionUI) -> None:
        for screen in [s for s, owner in self._screens.items() if owner is ui]:
            screen.end()

    def call[*Args](self, function: Callable[[*Args], None], *args: *Args) -> None:
        if self._loop is None:
            raise RuntimeError("the session is closed")
        self._loop.call_soon_threadsafe(function, *args)

    def drop(self, ui: ExtensionUI) -> None:
        self._uis.remove(ui)
        # The session may be about to close.
        self._cards.save()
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
                cards, self._unsent_cards = self._unsent_cards, {}
                await self._notify(self._state(cards))
        finally:
            self._sending = None

    def _state(self, cards: dict[str, ExtensionCardChange]) -> ExtensionUiState:
        uis = sorted(self._uis, key=lambda ui: ui.extension)
        return ExtensionUiState(
            session_id=self._session_id(),
            status=[ui.status for ui in uis if ui.status is not None],
            dialogs=[dialog.view for ui in uis for dialog in ui.dialogs.values()],
            panels=[ui.panel for ui in uis if ui.panel is not None],
            screen=next((each.view() for each in reversed(self._screens)), None),
            holds_compaction=any(ui.main and ui.holds_compaction for ui in uis),
            cards=cards,
        )


__all__ = ["RUN", "ExtensionDisplay", "ExtensionUI", "Run"]
