"""New models of the user's plans, without a new sign-in."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from vibe.core.accounts import (
    CHATGPT,
    CLAUDE_CODE,
    COPILOT,
    Account,
    add_models,
    read_accounts,
)
from vibe.observability.logging import logger


async def refresh_models(environ: Mapping[str, str]) -> bool:
    """Ask each plan which models it has now. Returns whether there are new ones."""
    accounts = await asyncio.to_thread(read_accounts)
    changed = await asyncio.gather(
        *(
            _refresh(name, accounts[name], environ)
            for name in (CLAUDE_CODE, CHATGPT, COPILOT)
            if name in accounts
        )
    )
    return any(changed)


async def _refresh(name: str, account: Account, environ: Mapping[str, str]) -> bool:
    try:
        offered = await _offered(name, environ)
        if offered is None:
            return False
        return await asyncio.to_thread(add_models, name, account, offered)
    except Exception as error:
        # The known models stay. A sign-in that has ended is reported when the user
        # asks one of them, and being offline is no news.
        logger.info("Could not read the models of %s: %s", name, error)
        return False


async def _offered(
    name: str, environ: Mapping[str, str]
) -> list[dict[str, Any]] | None:
    # Imported here: most sessions have none of these accounts.
    if name == CLAUDE_CODE:
        from vibe.core.accounts.claude_code import claude_code_account

        return (await claude_code_account(environ))["models"]
    if name == CHATGPT:
        from vibe.core.accounts import chatgpt

        # Not renewed here: Vibe may end before the answer is saved, and with it the
        # sign-in. The next request to a model does it, and the next start asks then.
        token = await asyncio.to_thread(chatgpt.fresh_token)
        if token is None:
            return None
        return await asyncio.to_thread(chatgpt.offered_models, token)
    from vibe.core.accounts import copilot

    token = await asyncio.to_thread(copilot.access_token)
    # Read again: the token names the address to ask, and it may be a new one.
    account = {**read_accounts()[COPILOT], "access": token}
    return await asyncio.to_thread(copilot.offered_models, account, switch_on=False)


__all__ = ["refresh_models"]
