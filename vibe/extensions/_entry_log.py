"""State that belongs to places in a conversation.

A session's history is Vibe's, and a rewind or a fork changes it without asking
anyone else. State kept next to it must follow. Each entry here is therefore
pinned to a place in the history, not to a session or a time:

- to the tool call that made it, while a tool runs;
- otherwise to the message that was last when it was written.

A message is named by a hash of itself and of every message before it. The name
is the same in every request, in another process and in a fork, and it changes
when anything before it does. An entry whose place is not in the conversation is
not shown. So a rewind hides what was decided after it, a copy of the file is
right for a fork, and neither has to be reported here.

A compaction rebuilds the history, so it hides every entry written before it.

The history counts, not what is sent of it: the edits of another extension change
neither the names nor which entries are shown.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

type Message = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Entry:
    data: Mapping[str, Any]
    # Seconds since the epoch.
    at: float
    # The message it follows. For an entry of a tool call, the reply that made
    # the call. While that call still runs the reply is not in the messages yet:
    # the index is then the last message.
    index: int


def message_names(messages: Sequence[Message]) -> list[str]:
    """The names of the messages, in order.

    A system prompt at the start is named by its position: Vibe may change it
    between two requests, and that must not rename the whole conversation.
    """
    return MessageNames().of(messages)


class MessageNames:
    """Names messages, and remembers the last conversation it named.

    A request repeats all of the one before it, so only its new messages have to
    be hashed. A message counts as known when it equals the one at its place, and
    the names are those that :func:`message_names` gives.

    Equal is not quite the same: ``1 == True`` in Python. Only the arguments of a
    call can differ in that way, and two calls also differ in their ID.
    """

    def __init__(self) -> None:
        # One value, replaced as a whole: threads may share this object.
        self._last: tuple[Sequence[Message], list[str]] = ((), [])

    def of(self, messages: Sequence[Message]) -> list[str]:
        known, known_names = self._last
        names: list[str] = []
        previous = ""
        # Whether all messages so far have the names they had.
        same = True
        for position, message in enumerate(messages):
            same = same and position < len(known)
            if message["role"] == "system" and not previous:
                same = same and known[position]["role"] == "system"
                names.append(f"system-{position}")
                continue
            same = same and message == known[position]
            previous = known_names[position] if same else _name(previous, message)
            names.append(previous)
        # The start of the known conversation leaves the rest of it known.
        if not same:
            self._last = (list(messages), names)
        return list(names)


def _name(previous: str, message: Message) -> str:
    content = {key: value for key, value in message.items() if key != "index"}
    text = previous + json.dumps(content, sort_keys=True, ensure_ascii=False)
    # A lone surrogate is valid in a message and not in UTF-8.
    raw = text.encode("utf-8", "surrogatepass")
    return hashlib.sha256(raw).hexdigest()[:32]


def _callers(messages: Sequence[Message]) -> dict[str, int]:
    """Tool call id -> the index of the reply that made it."""
    return {
        call["id"]: index
        for index, message in enumerate(messages)
        for call in message.get("tool_calls") or ()
    }


def append_private(path: Path, lines: str) -> None:
    """Add ``lines`` in one write. They hold what the conversation held, so only the
    user may read them.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, lines.encode("utf-8", "replace"))
    finally:
        os.close(handle)


class EntryLog:
    """The entries of one session, in a JSON Lines file that is only appended to."""

    def __init__(
        self,
        path: Path | Callable[[], Path | None] | None,
        naming: MessageNames | None = None,
    ) -> None:
        """Read ``path``; None keeps the entries in memory.

        Asked for at each write if it is a function: a new session has no folder
        until its first turn, and then the log is written from its beginning.
        The logs of one session share ``naming``: they are shown the same history.
        """
        self._path: Callable[[], Path | None] = path if callable(path) else lambda: path
        self._naming = naming or MessageNames()
        # Tools and commands of one session run at the same time.
        self._lock = threading.RLock()
        self._stored: list[dict[str, Any]] = []
        self._seen: dict[str, float] = {}
        self._names: list[str] = []
        # The messages shown last by the host, as they are sent, and as they are in
        # the history with the index each one has among those sent.
        self._sent: Sequence[Message] = ()
        self._history: Sequence[Message] = ()
        self._indexes: Sequence[int] = ()
        # The entries that can be pinned to each message sent, and where they are.
        self._pins: list[str | None] = []
        self._places: dict[str, int] = {}
        self._callers: dict[str, int] = {}
        self._running: set[str] = set()
        # Set when a process died in the middle of a line: the next line must
        # not be glued to it.
        self._torn = False
        # What no file has yet.
        self._unsaved: list[Mapping[str, Any]] = []
        if (file := self._path()) is None:
            return
        try:
            text = file.read_text("utf-8", "replace")
        except FileNotFoundError:
            return
        self._torn = bool(text) and not text.endswith("\n")
        for line in text.split("\n"):
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if "seen" in item:
                self._seen.setdefault(item["seen"], item["at"])
            elif "data" in item:
                self._stored.append(item)

    def show(
        self,
        messages: Sequence[Message],
        history: Sequence[Message] | None = None,
        indexes: Sequence[int] = (),
    ) -> None:
        """Take ``messages`` as the conversation from now on.

        When others edited them, ``history`` has them as they were, and ``indexes``
        which of ``messages`` holds each one now.
        """
        with self._lock:
            if history is not None:
                self._sent, self._history, self._indexes = messages, history, indexes
            elif messages == self._sent[: len(messages)]:
                # The first of those shown last: they are still the edited ones.
                kept = sum(index < len(messages) for index in self._indexes)
                history = self._history[:kept]
                indexes = self._indexes[:kept]
            else:
                history, indexes = messages, range(len(messages))
            self._name(messages, history, indexes)
            # A request is only made once every tool call has ended. A call that
            # these messages do not have was rewound: its entries must not stay.
            self._running.clear()
            now = time.time()
            named = dict.fromkeys([*self._places, *self._names])
            unseen = [name for name in named if name not in self._seen]
            self._seen.update(dict.fromkeys(unseen, now))
            self._write([{"seen": name, "at": now} for name in unseen])

    def _name(
        self,
        messages: Sequence[Message],
        history: Sequence[Message],
        indexes: Sequence[int],
    ) -> None:
        names = self._naming.of(history)
        self._places = dict(zip(names, indexes, strict=True))
        self._callers = {
            call: indexes[index] for call, index in _callers(history).items()
        }
        held = {index: name for name, index in self._places.items()}
        self._names, self._pins = [], []
        pin: str | None = None
        for index, message in enumerate(messages):
            pin = held.get(index, pin)
            self._pins.append(pin)
            if (name := held.get(index)) is None:
                # One that an extension inserted is in no history. It is named only
                # to be told from the others.
                text = json.dumps([pin, index, message], sort_keys=True)
                name = f"added-{hashlib.sha256(text.encode()).hexdigest()[:32]}"
            self._names.append(name)

    @property
    def names(self) -> Sequence[str]:
        """The names of the messages shown last."""
        return self._names

    def entries(self) -> list[Entry]:
        """The entries that belong to the conversation, in its order."""
        with self._lock:
            return self._belonging(
                self._places, self._callers, self._running, len(self._names) - 1
            )

    def view(self, messages: Sequence[Message]) -> list[Entry]:
        """The entries that belong to ``messages``. Changes and stores nothing."""
        with self._lock:
            places = {name: i for i, name in enumerate(self._naming.of(messages))}
            return self._belonging(places, _callers(messages), set(), 0)

    def _belonging(
        self,
        places: Mapping[str, int],
        callers: Mapping[str, int],
        running: set[str],
        last: int,
    ) -> list[Entry]:
        shown: list[Entry] = []
        for item in self._stored:
            call = item.get("call")
            if call is None:
                index = places.get(item["after"])
            elif call in running:
                index = last
            else:
                index = callers.get(call)
            if index is not None:
                shown.append(Entry(item["data"], item["at"], index))
        # Stable: entries of one place stay in the order they were written.
        return sorted(shown, key=lambda entry: entry.index)

    def append(
        self,
        data: Mapping[str, Any],
        *,
        after: int | None = None,
        call_id: str | None = None,
    ) -> None:
        """Store ``data`` after message ``after`` (the last), or for a running call."""
        with self._lock:
            item: dict[str, Any] = {"data": data, "at": time.time()}
            if call_id is not None:
                item["call"] = call_id
                if call_id not in self._callers:
                    self._running.add(call_id)
            elif self._pins and (pin := self._pins[-1 if after is None else after]):
                item["after"] = pin
            else:
                raise ValueError("an entry needs a conversation to belong to")
            self._stored.append(item)
            self._write([item])

    def seen_at(self, index: int) -> float:
        """When message ``index`` was first shown. Vibe's messages carry no date."""
        return self._seen[self._names[index]]

    def _write(self, items: Sequence[Mapping[str, Any]]) -> None:
        self._unsaved.extend(items)
        path = self._path()
        if path is None or not self._unsaved:
            return
        lines = "".join(json.dumps(item) + "\n" for item in self._unsaved)
        if self._torn:
            lines = "\n" + lines
        append_private(path, lines)
        self._torn = False
        self._unsaved.clear()
