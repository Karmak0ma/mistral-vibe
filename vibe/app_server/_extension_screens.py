"""The screens of Python extensions, and the rows of screens and panels.

``vibe.extensions.Screen`` is what an extension sees of :class:`OpenScreen`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from itertools import islice
import re
import threading
from typing import Final, Protocol, assert_never
from uuid import uuid4

from vibe.app_server.protocol import (
    ExtensionCardRowView,
    ExtensionCardView,
    ExtensionDiffView,
    ExtensionLineView,
    ExtensionMarkdownView,
    ExtensionMeterView,
    ExtensionRowView,
    ExtensionScreenClick,
    ExtensionScreenClose,
    ExtensionScreenEvent,
    ExtensionScreenKey,
    ExtensionScreenResize,
    ExtensionScreenView,
    ExtensionSpanView,
)
from vibe.extensions import (
    Card,
    CardRow,
    Click,
    Diff,
    Key,
    Line,
    Markdown,
    Meter,
    Resize,
    Row,
    ScreenEvent,
    Span,
    Text,
    Tick,
)

_WORDS: Final = frozenset({"bold", "italic", "underline"})
_COLORS: Final = frozenset({
    "text",
    "muted",
    "accent",
    "success",
    "warning",
    "error",
    "surface",
    "track",
})
_COLOR: Final = re.compile(r"#[0-9a-fA-F]{6}")
# No terminal is wider or higher. The rest would only be sent to be thrown away.
_MAX_SPAN_CHARS: Final = 1_000
_MAX_SCREEN_ROWS: Final = 1_000
# A card is saved, and sent again whenever the session is opened.
_MAX_CARD_ROWS: Final = 200
_MAX_CARD_TEXT_CHARS: Final = 100_000


def clean(text: str) -> str:
    """``text`` as one line, without what would act on the terminal."""
    line = re.sub(r"\s", " ", text[:_MAX_SPAN_CHARS])
    return "".join(filter(str.isprintable, line))


def sound(text: str) -> str:
    """``text`` without half a character, as in the name of a file that is not
    UTF-8: a client cannot read the JSON of one.
    """
    return text.encode("utf-8", "replace").decode("utf-8")


def _style(style: str) -> str:
    words = style.split()
    for index, word in enumerate(words):
        if word == "on":
            if index + 1 == len(words) or not _is_color(words[index + 1]):
                raise ValueError(f"{style!r} has no color after 'on'")
        elif word not in _WORDS and not _is_color(word):
            raise ValueError(f"there is no style {word!r}")
    return style


def _is_color(word: str) -> bool:
    return word in _COLORS or _COLOR.fullmatch(word) is not None


def _spans(text: Text) -> list[ExtensionSpanView]:
    parts = [text] if isinstance(text, str | Span) else text
    spans = [Span(part) if isinstance(part, str) else part for part in parts]
    return [ExtensionSpanView(text=clean(s.text), style=_style(s.style)) for s in spans]


def row_views(rows: Iterable[Row], limit: int) -> list[ExtensionRowView]:
    views: list[ExtensionRowView] = []
    for row in islice(rows, limit):
        match row:
            case str():
                views.append(ExtensionLineView(left=_spans(row)))
            case Line():
                views.append(
                    ExtensionLineView(
                        left=_spans(row.text),
                        right=_spans(row.right),
                        selected=row.selected,
                        command=None if row.command is None else sound(row.command),
                    )
                )
            case Meter():
                # ``min`` first: it makes a full bar of NaN, which JSON does not know.
                fraction = max(0.0, min(1.0, row.fraction))
                views.append(
                    ExtensionMeterView(fraction=fraction, style=_style(row.style))
                )
            case _:
                raise TypeError(f"a row is a str, Line or Meter, not {row!r}")
    return views


def card_view(card: Card) -> ExtensionCardView:
    if not isinstance(card, Card):
        raise TypeError(f"a tool call is shown as a Card, not {card!r}")
    if card.background and not _is_color(card.background):
        raise ValueError(f"there is no color {card.background!r}")
    return ExtensionCardView(
        title=_spans(card.title),
        rows=_card_rows(card.rows),
        expanded=None if card.expanded is None else _card_rows(card.expanded),
        background=card.background,
    )


def _card_rows(rows: Iterable[CardRow]) -> list[ExtensionCardRowView]:
    views: list[ExtensionCardRowView] = []
    for row in islice(rows, _MAX_CARD_ROWS):
        match row:
            case Markdown():
                views.append(
                    ExtensionMarkdownView(text=sound(row.text[:_MAX_CARD_TEXT_CHARS]))
                )
            case Diff():
                views.append(
                    ExtensionDiffView(
                        old=sound(row.old[:_MAX_CARD_TEXT_CHARS]),
                        new=sound(row.new[:_MAX_CARD_TEXT_CHARS]),
                        path=sound(row.path),
                        start_line=row.start_line,
                    )
                )
            case _:
                views.extend(row_views([row], 1))
    return views


class _Display(Protocol):
    """The part of ``ExtensionDisplay`` a screen needs."""

    def call[*Args](self, function: Callable[[*Args], None], *args: *Args) -> None: ...
    def changed(self) -> None: ...


class OpenScreen:
    """A ``vibe.extensions.Screen``."""

    def __init__(
        self, extension: str, title: str, tick: float | None, display: _Display
    ) -> None:
        self.id = str(uuid4())
        self.extension = extension
        self._title = title
        self._tick = tick
        self._display = display
        self._rows: list[ExtensionRowView] = []
        self._size = (0, 0)
        self._gone: Callable[[], None] | None = None
        # Events come in on the event loop, and the extension may read them on a thread.
        self._lock = threading.Lock()
        self._events: deque[ScreenEvent] = deque()
        self._closed = False
        self._news: Future[None] | None = None

    # What the extension calls, from any thread.

    @property
    def width(self) -> int:
        return self._size[0]

    @property
    def height(self) -> int:
        return self._size[1]

    @property
    def closed(self) -> bool:
        return self._closed

    def show(self, rows: Iterable[Row]) -> None:
        views = row_views(rows, self.height or _MAX_SCREEN_ROWS)
        if not self._closed:
            self._rows = views
            self._display.call(self._display.changed)

    def close(self) -> None:
        if not self._closed:
            self._display.call(self.end)

    def __enter__(self) -> OpenScreen:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __iter__(self) -> OpenScreen:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self
        # The events come in on this loop: waiting here would stop Vibe for good.
        raise RuntimeError("use `async for` in an async function")

    def __next__(self) -> ScreenEvent:
        while (event := self._next()) is not None:
            if not isinstance(event, Future):
                return event
            try:
                event.result(self._tick)
            except TimeoutError:
                return Tick()
        raise StopIteration

    def __aiter__(self) -> OpenScreen:
        return self

    async def __anext__(self) -> ScreenEvent:
        while (event := self._next()) is not None:
            if not isinstance(event, Future):
                return event
            try:
                async with asyncio.timeout(self._tick):
                    await asyncio.wrap_future(event)
            except TimeoutError:
                return Tick()
        raise StopAsyncIteration

    def _next(self) -> ScreenEvent | Future[None] | None:
        """The next event, or what tells that there is one. None when it is closed."""
        with self._lock:
            if self._closed:
                return None
            if self._events:
                return self._events.popleft()
            # A new one for each wait: a wait that timed out cancels its own.
            self._news = Future()
            return self._news

    # On the event loop.

    def opened(self, gone: Callable[[], None]) -> None:
        """It is on the display. ``gone`` is called once, when it closes."""
        self._gone = gone

    def view(self) -> ExtensionScreenView:
        return ExtensionScreenView(
            id=self.id, extension=self.extension, title=self._title, rows=self._rows
        )

    def take(self, event: ExtensionScreenEvent) -> None:
        match event:
            case ExtensionScreenKey():
                self._add(Key(event.name, event.text))
            case ExtensionScreenClick():
                self._add(Click(event.row, event.column))
            case ExtensionScreenResize():
                self._size = (event.width, event.height)
                self._add(Resize(event.width, event.height))
            case ExtensionScreenClose():
                self.end()
            case _:
                assert_never(event)

    def end(self) -> None:
        """Close it. The loop over its events ends, whatever is still unread."""
        if self._closed:
            return
        with self._lock:
            self._closed = True
            self._wake()
        if self._gone is not None:
            self._gone()

    def _add(self, event: ScreenEvent) -> None:
        with self._lock:
            self._events.append(event)
            self._wake()

    def _wake(self) -> None:
        # The lock is held. It is this thread that cancels a wait, so not now.
        if self._news is not None and not self._news.done():
            self._news.set_result(None)


__all__ = ["OpenScreen", "card_view", "clean", "row_views"]
