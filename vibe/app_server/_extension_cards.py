"""What tool calls look like where an extension draws them, saved with the session.

In a JSON Lines file beside the extensions' own state, so that a fork, which copies that
folder, has the cards of the calls it kept. A call that a rewind took out of the
history leaves its card behind: nothing shows it, as call IDs are not used again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import os
from pathlib import Path
import time
from typing import Final

from pydantic import ValidationError

from vibe.app_server.protocol import ExtensionCardChange, ExtensionCardView
from vibe.observability.logging import logger

# No extension has a name that begins with an underscore, so none has this file.
FILENAME: Final = "_cards.jsonl"
# A card that shows progress changes every second. It is written when it has come to
# rest, or when the session closes.
_REST_S: Final = 2.0


class SavedCards:
    def __init__(self, folder: Callable[[], Path | None]) -> None:
        """Keep the cards in ``folder()``; None keeps them in memory.

        Asked for each time: a compaction moves the session to another one.
        """
        self._folder = folder
        self._cards: dict[str, ExtensionCardChange] | None = None
        self._revision = 0
        self._unsaved: set[str] = set()
        self._saving: asyncio.TimerHandle | None = None

    def all(self) -> dict[str, ExtensionCardChange]:
        return dict(self._loaded())

    def set(
        self, call_id: str, card: ExtensionCardView | None
    ) -> ExtensionCardChange | None:
        """The change to tell the client, if it is one."""
        cards = self._loaded()
        known = cards.get(call_id)
        if (known and known.card) == card:
            return None
        # The time, so that it also grows over a restart and in a fork.
        self._revision = max(self._revision + 1, time.time_ns() // 1_000)
        change = ExtensionCardChange(revision=self._revision, card=card)
        cards[call_id] = change
        self._unsaved.add(call_id)
        if self._saving is not None:
            self._saving.cancel()
        self._saving = asyncio.get_running_loop().call_later(_REST_S, self.save)
        return change

    def save(self) -> None:
        if self._saving is not None:
            self._saving.cancel()
            self._saving = None
        unsaved, self._unsaved = self._unsaved, set()
        folder = self._folder()
        if not unsaved or folder is None:
            return
        cards = self._loaded()
        lines = "".join(
            json.dumps({
                "call": call,
                **cards[call].model_dump(mode="json", by_alias=True),
            })
            + "\n"
            for call in sorted(unsaved)
        )
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Only for the user, like the conversation itself.
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
            handle = os.open(folder / FILENAME, flags, 0o600)
            try:
                os.write(handle, lines.encode("utf-8", "replace"))
            finally:
                os.close(handle)
        except OSError:
            logger.warning("Could not save how tool calls look", exc_info=True)

    def _loaded(self) -> dict[str, ExtensionCardChange]:
        if self._cards is not None:
            return self._cards
        self._cards = {}
        folder = self._folder()
        if folder is None:
            return self._cards
        try:
            text = (folder / FILENAME).read_text("utf-8", "replace")
        except OSError:
            return self._cards
        for line in text.splitlines():
            try:
                item = json.loads(line)
                # The last one of a call counts.
                call_id = item.pop("call")
                self._cards[call_id] = ExtensionCardChange.model_validate(item)
            except (ValueError, KeyError, TypeError, AttributeError, ValidationError):
                # Half a line, from a process that died, or of a newer Vibe.
                continue
        return self._cards


__all__ = ["FILENAME", "SavedCards"]
