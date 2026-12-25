"""``/login`` and ``/logout``: accounts of other model providers.

Written as an extension, for its dialogs, and always loaded. The Mistral account has
its own sign-in in the terminal client; choosing it here hands over to that one.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import platform
import subprocess
import sys

import httpx2

from vibe.core.accounts import (
    ANTHROPIC,
    CHATGPT,
    CLAUDE_CODE,
    COPILOT,
    KEY_VARIABLES,
    OPENAI,
    AccountError,
    known_models,
    read_accounts,
    remove_account,
    save_account,
)
from vibe.extensions import Command, CommandResult, ExtensionAPI, SessionContext

NAME = "accounts"

_MISTRAL = "mistral"
_LABELS = {
    _MISTRAL: "Mistral",
    CLAUDE_CODE: "Claude subscription (through Claude Code)",
    CHATGPT: "ChatGPT subscription",
    COPILOT: "GitHub Copilot subscription",
    ANTHROPIC: "Anthropic API key",
    OPENAI: "OpenAI API key",
}
_ALIASES = {"claude": CLAUDE_CODE}
_PASTE = "Paste the key"
_COMMAND = "Run a command that prints the key"
_SIGN_IN_DETAIL = (
    "Sign in on the page that opens in your browser. If it does not open, open this "
    "address:\n\n{url}\n\nIf the browser then cannot reach Vibe, paste the address it "
    "ended on here."
)
_CODE_DETAIL = (
    "Type this code on the page that opens in your browser:\n\n{code}\n\nIf it does "
    "not open, open this address:\n\n{url}\n\nThis closes when you are signed in."
)


def account_commands() -> ExtensionAPI:
    api = ExtensionAPI(name=NAME, data_dir=Path())
    hint = f"[{'|'.join(_typed_names())}]"
    for name, description, run in (
        ("login", "Sign in to a model provider", _login),
        ("logout", "Sign out of a model provider", _logout),
    ):
        api.commands[name] = Command(name, description, run, argument_hint=hint)
    return api


async def _login(args: str, session: SessionContext) -> CommandResult:
    try:
        return await _signing_in(args, session)
    except AccountError as error:
        return CommandResult(text=str(error))


async def _signing_in(args: str, session: SessionContext) -> CommandResult:
    named, _, rest = args.strip().partition(" ")
    provider = await _chosen(named, list(_LABELS), "Sign in to", session)
    if provider is None:
        return CommandResult()
    if provider == _MISTRAL:
        return CommandResult(then="login")
    if provider == CLAUDE_CODE:
        return await _login_claude_code()
    if provider == CHATGPT:
        return await _login_chatgpt(session)
    if provider == COPILOT:
        return await _login_copilot(rest, session)
    return await _login_key(provider, rest.strip(), session)


async def _logout(args: str, session: SessionContext) -> CommandResult:
    try:
        return await _signing_out(args, session)
    except AccountError as error:
        return CommandResult(text=str(error))


async def _signing_out(args: str, session: SessionContext) -> CommandResult:
    accounts = [name for name in _LABELS if name == _MISTRAL or name in read_accounts()]
    provider = await _chosen(args.strip(), accounts, "Sign out of", session)
    if provider is None:
        return CommandResult()
    if provider == _MISTRAL:
        return CommandResult(then="logout")
    account = read_accounts().get(provider, {})
    text = f"Signed out: {_LABELS[provider]}."
    if account.get("type") == "api_key":
        from vibe.setup.auth.api_key_persistence import remove_stored_api_key

        await asyncio.to_thread(remove_stored_api_key, KEY_VARIABLES[provider])
    if not await asyncio.to_thread(remove_account, provider):
        text = f"There is no account for {_LABELS[provider]}."
    if provider == CLAUDE_CODE:
        text += " Claude Code itself stays signed in; `claude auth logout` ends that."
    if os.environ.get(KEY_VARIABLES.get(provider, "")):
        text += f" {KEY_VARIABLES[provider]} is still set where you started Vibe."
    return CommandResult(text=text, then="reload")


async def _chosen(
    named: str, providers: list[str], title: str, session: SessionContext
) -> str | None:
    if named:
        provider = _ALIASES.get(named.lower(), named.lower())
        if provider not in _LABELS:
            session.notify(
                f"{named} is not a provider. Choose one of: {', '.join(_typed_names())}."
            )
            return None
        return provider
    labels = {_LABELS[provider]: provider for provider in providers}
    answer = await session.ui.select(title, list(labels))
    return None if answer is None else labels[answer]


def _typed_names() -> list[str]:
    """What the user can write after the command: the short name where there is one."""
    short = {provider: alias for alias, provider in _ALIASES.items()}
    return [short.get(provider, provider) for provider in _LABELS]


async def _login_claude_code() -> CommandResult:
    from mistralai_vibe_local_harness.vibe.adapters.generic._claude_code import (
        ClaudeCodeError,
    )
    from vibe.core.accounts.claude_code import claude_code_account

    try:
        account = await claude_code_account(os.environ)
    except ClaudeCodeError as error:
        return CommandResult(text=str(error))
    await asyncio.to_thread(save_account, CLAUDE_CODE, account)
    return _signed_in(
        f"your Claude {account['plan']} plan", CLAUDE_CODE, len(account["models"])
    )


async def _login_chatgpt(session: SessionContext) -> CommandResult:
    from vibe.core.accounts.chatgpt import REDIRECT_URI, SignIn
    from vibe.setup.auth._oidc_callback import OidcCallback
    from vibe.setup.auth._oidc_config import OidcError

    attempt = await asyncio.to_thread(SignIn.begin)
    url = attempt.url
    try:
        async with OidcCallback(REDIRECT_URI, attempt.state) as callback:
            _open_browser(url)
            pasted = asyncio.ensure_future(
                _answer(session, _SIGN_IN_DETAIL.format(url=url))
            )
            try:
                await asyncio.wait(
                    {pasted, callback.result}, return_when=asyncio.FIRST_COMPLETED
                )
                address = (
                    callback.result.result()
                    if callback.result.done()
                    else pasted.result()
                )
                if address is None:
                    return CommandResult()
                models = await asyncio.to_thread(attempt.finish, address)
            finally:
                pasted.cancel()
    except OidcError as error:
        return CommandResult(text=str(error))
    except httpx2.HTTPError as error:
        return CommandResult(text=f"OpenAI could not be reached: {error}")
    except OSError:
        return CommandResult(
            text="Port 1455 is in use, probably by another sign-in (Vibe, pi or "
            "Codex). End that one and try again."
        )
    return _signed_in("your ChatGPT plan", CHATGPT, models)


async def _answer(session: SessionContext, detail: str) -> str | None:
    return await session.ui.input("Sign in with ChatGPT", detail=detail)


async def _login_copilot(address: str, session: SessionContext) -> CommandResult:
    from vibe.core.accounts.copilot import SignIn

    try:
        attempt = await asyncio.to_thread(SignIn.begin, address)
        _open_browser(attempt.page)
        detail = _CODE_DETAIL.format(url=attempt.page, code=attempt.user_code)
        cancelled = asyncio.ensure_future(_shown(session, detail))
        try:
            while True:
                await asyncio.wait({cancelled}, timeout=attempt.interval)
                if cancelled.done():
                    return CommandResult()
                token = await asyncio.to_thread(attempt.poll)
                if token is not None:
                    break
        finally:
            cancelled.cancel()
        models = await asyncio.to_thread(attempt.finish, token)
    except httpx2.HTTPError as error:
        return CommandResult(text=f"GitHub could not be reached: {error}")
    return _signed_in("your GitHub Copilot plan", COPILOT, models)


async def _shown(session: SessionContext, detail: str) -> None:
    await session.ui.select("Sign in with GitHub", ["Cancel"], detail=detail)


async def _login_key(
    provider: str, given: str, session: SessionContext
) -> CommandResult:
    """``!command`` can be given at once, as in pi. A key cannot: what is typed at the
    prompt stays in the history.
    """
    if given and not given.startswith("!"):
        return CommandResult(
            text=f"Do not type the key here. Run /login {provider} and paste it in "
            "the box that opens."
        )
    if not given:
        way = await session.ui.select(_LABELS[provider], [_PASTE, _COMMAND])
        if way == _PASTE:
            return CommandResult(then=f"key:{provider}")
        if way is None:
            return CommandResult()
        typed = await session.ui.input(
            _COMMAND, detail="For example: op read 'op://private/anthropic/key'"
        )
        given = typed or ""
    command = given.removeprefix("!").strip()
    if not command:
        return CommandResult()
    account = {"type": "command", "command": ["sh", "-c", command]}
    await asyncio.to_thread(save_account, provider, account)
    return _signed_in(_LABELS[provider], provider, len(known_models()[provider]))


def _signed_in(account: str, provider: str, models: int) -> CommandResult:
    return CommandResult(
        text=f"Vibe can use {account} now. /model has its {models} models "
        f"({provider}/...).",
        then="reload",
    )


def _open_browser(url: str) -> None:
    """Best effort: the dialog shows the address too."""
    if sys.platform == "darwin":
        command = ["open", url]
    elif sys.platform == "win32" or "microsoft" in platform.release().lower():
        # Also from Linux inside Windows, which often has no ``xdg-open``.
        command = ["rundll32.exe", "url.dll,FileProtocolHandler", url]
    else:
        command = ["xdg-open", url]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


__all__ = ["account_commands"]
