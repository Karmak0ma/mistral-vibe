"""What an extension shows the user in the terminal."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Generator, Iterable, Iterator, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Protocol, Self


@dataclass(frozen=True, slots=True)
class Span:
    """Text in one style.

    ``style`` has any of the words ``bold``, ``italic`` and ``underline``, and a
    color: ``text``, ``muted``, ``accent``, ``success``, ``warning`` or ``error`` of the
    user's theme, or one such as ``#ffcc00``. ``on`` and a color give the background.
    Two colors are there for backgrounds: ``surface``, a little apart from the
    terminal's, and ``track``, that of the empty part of a bar. For example
    ``"bold warning"`` or ``"text on error"``.
    """

    text: str
    style: str = ""


type Text = str | Span | Sequence[str | Span]


@dataclass(frozen=True, slots=True)
class Line:
    """One row with more than plain text."""

    text: Text = ""
    # At the right edge, and still whole when ``text`` has to be cut.
    right: Text = ""
    # Marks the row as Vibe marks the chosen one of a list.
    selected: bool = False
    # In a panel: a slash command that a click on the row runs, with its arguments
    # and without the slash. Does nothing in a screen, which gets a ``Click``.
    command: str | None = None


@dataclass(frozen=True, slots=True)
class Meter:
    """A bar over the whole width that is full at ``fraction`` 1."""

    fraction: float
    style: str = "accent"


type Row = str | Line | Meter


@dataclass(frozen=True, slots=True)
class Markdown:
    """In a card: a text as Vibe shows the model's replies, code blocks included."""

    text: str


@dataclass(frozen=True, slots=True)
class Diff:
    """In a card: what changed between two texts, as Vibe shows an edit."""

    old: str
    new: str
    # Its ending gives the language to highlight.
    path: str = ""
    # Where ``old`` begins in the file. None shows no line numbers.
    start_line: int | None = None


type CardRow = Row | Markdown | Diff


@dataclass(frozen=True, slots=True)
class Card:
    """What the transcript shows of a tool call, in place of what Vibe shows.

    Vibe puts its mark before ``title``, which tells whether the call runs, worked or
    failed. The error of a failed call always shows below the card.
    """

    title: Text
    # Always there, below the title. Long lines wrap.
    rows: Sequence[CardRow] = ()
    # In place of ``rows`` after a click on the card or Ctrl+O. None shows the result
    # that the model reads.
    expanded: Sequence[CardRow] | None = None
    # A color behind the whole card, such as ``surface``. Empty for none.
    background: str = ""


def bar(parts: Sequence[tuple[float, str]], width: int = 24) -> list[Span]:
    """A bar of ``width`` cells for the text of a row, to put more text beside it.

    Each part is a fraction of the whole bar and its style, from the left. What they do
    not fill is empty track. A part that is not 0 has at least one cell.
    """
    if width <= 0:
        return []
    exact = [max(0.0, min(1.0, fraction)) * width for fraction, _ in parts]
    # Round the edges and not the parts: rounding errors must not add up.
    edges = [round(min(width, sum(exact[: n + 1]))) for n in range(len(exact))]
    cells = [end - start for start, end in zip([0, *edges], edges, strict=False)]
    for index, size in enumerate(exact):
        if size > 0 and cells[index] == 0:
            cells[index] = 1
            if sum(cells) > width:
                cells[cells.index(max(cells))] -= 1
    spans = [
        Span("█" * count, style)
        for count, (_, style) in zip(cells, parts, strict=True)
        if count
    ]
    if empty := width - sum(cells):
        spans.append(Span("█" * empty, "track"))
    return spans


@dataclass(frozen=True, slots=True)
class Key:
    """A key, or a paste.

    ``name`` is the character, or one of ``enter``, ``escape``, ``tab``, ``space``,
    ``backspace``, ``delete``, ``insert``, ``up``, ``down``, ``left``, ``right``,
    ``home``, ``end``, ``pageup``, ``pagedown`` and ``f1`` to ``f12``. Before it stand
    ``ctrl+``, ``alt+`` and ``shift+``, in this order, but no ``shift+`` before a
    character: that is another character. The mouse wheel is ``up`` and ``down``.
    A paste is ``paste``.
    """

    name: str
    # What it types; empty for a key that types nothing.
    text: str = ""


@dataclass(frozen=True, slots=True)
class Click:
    """A click with the left button. Both count from 0, in what ``show`` was given."""

    row: int
    column: int


@dataclass(frozen=True, slots=True)
class Resize:
    """The screen has this room now. The first event of every screen."""

    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Tick:
    """Nothing else happened for the ``tick`` seconds the screen was opened with."""


type ScreenEvent = Key | Click | Resize | Tick


class Screen(Protocol):
    """The terminal in place of the conversation, until it closes.

    Loop over it for what the user does, and call ``show`` with every row anew::

        with session.ui.screen("Files") as screen:
            for event in screen:
                if event == Key("escape"):
                    break
                screen.show(rows(screen.width, screen.height))

    ``async for`` in an async function. The loop ends when the screen closes. The user
    can always do that with Ctrl+C, which is no event. Can be used from any thread.
    """

    @property
    def width(self) -> int:
        """In cells; 0 before the first event."""
        ...

    @property
    def height(self) -> int: ...
    @property
    def closed(self) -> bool: ...
    def show(self, rows: Iterable[Row]) -> None:
        """Show these rows from the top. What does not fit is cut off."""
        ...

    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, *_: object) -> None: ...
    def __iter__(self) -> Iterator[ScreenEvent]: ...
    def __aiter__(self) -> AsyncIterator[ScreenEvent]: ...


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
    ``vibe -p``, each is answered at once as if the user pressed Esc. All this is true
    for a screen as well.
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

    def set_panel(self, rows: Iterable[Row] | None, *, title: str = "") -> None:
        """Show these rows beside the conversation until they change; None takes them
        away.

        Each extension has one panel, with its name as the title when none is given.
        Long lines wrap. A narrow terminal has no room for panels. Does nothing in one
        of Vibe's own subagents.
        """
        ...

    def show_call(self, call_id: str, card: Card | None) -> None:
        """Show ``card`` for a tool call from now on; None goes back to Vibe's own.

        For any tool, also one of Vibe's: ``ToolInvocation``, ``ToolCallEvent`` and
        ``ToolResultEvent`` have the ID. Can be called again while the call runs, and
        later. The last card is saved with the session.
        """
        ...

    def screen(self, title: str, *, tick: float | None = None) -> Screen:
        """Open a :class:`Screen`, on top of others that are open.

        With ``tick``, the loop also wakes up when nothing happened for so many
        seconds.
        """
        ...


__all__ = [
    "Card",
    "CardRow",
    "Click",
    "Dialog",
    "Diff",
    "Key",
    "Line",
    "Markdown",
    "Meter",
    "Resize",
    "Row",
    "Screen",
    "ScreenEvent",
    "SessionUI",
    "Span",
    "Text",
    "Tick",
    "bar",
]
