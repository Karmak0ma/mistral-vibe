"""The tokens that Vibe keeps of an account, and renews."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any

from vibe.core.accounts import Account, accounts_locked, save_account


@dataclass(frozen=True, slots=True)
class Tokens:
    """How the tokens of one account are read and renewed."""

    name: str
    read: Callable[[], Account]
    renew: Callable[[Account], dict[str, Any]]
    # So that a long request does not start with a token that is about to end.
    early_s: float

    def fresh(self, refused: str | None = None) -> str | None:
        """The stored token, if it still works. ``refused`` is one that does not."""
        return self._good(self.read(), refused)

    def working(self, refused: str | None = None) -> str:
        """A token that works now, a new one if need be."""
        if token := self.fresh(refused):
            return token
        with accounts_locked():
            # Another Vibe may have done it while this one waited.
            account = self.read()
            if token := self._good(account, refused):
                return token
            account |= self.renew(account)
            save_account(self.name, account)
            return account["access"]

    def _good(self, account: Account, refused: str | None) -> str | None:
        token = account["access"]
        ends = account.get("expires", 0) - self.early_s
        return token if token != refused and time.time() < ends else None


__all__ = ["Tokens"]
