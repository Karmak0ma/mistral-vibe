"""Accounts of model providers other than Mistral, made with ``/login``.

What each one is:

* ``anthropic`` and ``openai``: an API key. The key itself is where Vibe keeps every
  key (the keyring, else ``~/.vibe/.env``), or a command prints it.
* ``claude-code``: a Claude subscription, through the user's Claude Code. That program
  keeps the login; Vibe only remembers which models it offers.
* ``chatgpt``: a ChatGPT subscription, by OpenAI's "Sign in with ChatGPT". Vibe keeps
  its tokens.
* ``copilot``: a GitHub Copilot subscription. Vibe keeps its tokens.

``accounts.json`` in the Vibe folder says which accounts there are. Only their models
are offered, so nobody has to scroll past models that cannot run.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import cache
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from filelock import FileLock

from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger

ANTHROPIC = "anthropic"
OPENAI = "openai"
CLAUDE_CODE = "claude-code"
CHATGPT = "chatgpt"
COPILOT = "copilot"

KEY_VARIABLES = {ANTHROPIC: "ANTHROPIC_API_KEY", OPENAI: "OPENAI_API_KEY"}

type Account = dict[str, Any]


class AccountError(RuntimeError):
    """What stands in the way of an account, for the user to read and act on."""


def _file() -> Path:
    return VIBE_HOME.path / "accounts.json"


def read_accounts() -> dict[str, Account]:
    try:
        document = json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        # A sign-in writes it again. Failing here would stop every session.
        logger.warning("Could not read %s; it is ignored", _file(), exc_info=True)
        return {}
    if not isinstance(document, dict):
        return {}
    return {name: value for name, value in document.items() if isinstance(value, dict)}


def _stored() -> dict[str, Any]:
    """The file as it is, to write it again. Unlike ``read_accounts``, it does not take
    a file it cannot read for an empty one: that would delete the other accounts.
    """
    try:
        document = json.loads(_file().read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise AccountError(
            f"Vibe could not read {_file()} and leaves it as it is, for it may hold "
            "your other accounts. Repair the file, or move it away and sign in again."
        ) from error
    return document


def save_account(name: str, account: Account) -> None:
    with accounts_locked():
        _write({**_stored(), name: account})


def add_models(name: str, seen: Account, offered: list[dict[str, Any]]) -> bool:
    """Add what the plan offers now to the account ``seen`` before asking it.

    Nothing is taken away: the user did not ask for this, and a session whose model is
    gone cannot run. Only a sign-in makes the list anew. Returns whether it is another
    than ``seen`` has.
    """
    known = seen.get("models") or []
    names = {_plain(model["id"]) for model in offered}
    models = offered + [model for model in known if _plain(model["id"]) not in names]
    if models == known:
        return False
    with accounts_locked():
        # The tokens may be newer by now, and after a sign-in or a sign-out in the
        # meantime the list is about an account that is gone.
        account = read_accounts().get(name)
        if account is not None and account.get("models") == models:
            # Another Vibe was faster. This one does not show them yet.
            return True
        if account is None or (account.get("models") or []) != known:
            return False
        save_account(name, {**account, "models": models})
    return True


def remove_account(name: str) -> bool:
    with accounts_locked():
        accounts = _stored()
        if accounts.pop(name, None) is None:
            return False
        _write(accounts)
        return True


@contextmanager
def accounts_locked() -> Iterator[None]:
    """Keeps out other Vibe processes, and threads of this one.

    A ChatGPT refresh token works once, so two processes must not use it together.
    """
    _file().parent.mkdir(parents=True, exist_ok=True)
    with FileLock(f"{_file()}.lock", timeout=60, is_singleton=True):
        yield


def _write(accounts: Mapping[str, Account]) -> None:
    # ``mkstemp`` makes a file only its owner can read, and it holds tokens.
    handle, name = tempfile.mkstemp(dir=_file().parent, prefix=".accounts-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(accounts, file, indent=1)
        os.replace(name, _file())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def check_key_can_be_noted(provider: str) -> None:
    """Raise ``AccountError`` when ``note_key_saved`` could not add ``provider``.

    For before the key is stored: afterwards the user would read of a failure although
    the key is there, and would not find its models.
    """
    if provider in KEY_VARIABLES:
        _stored()


def note_key_saved(provider: str) -> None:
    """Offer the models of ``provider`` now that Vibe has a key for it."""
    if provider in KEY_VARIABLES:
        save_account(provider, {"type": "api_key"})


def is_account_model(alias: str) -> bool:
    """Whether ``alias`` is one ``account_configuration`` makes."""
    return alias.partition("/")[0] in {*KEY_VARIABLES, *_LABELS} and "/" in alias


def account_configuration(environ: Mapping[str, str]) -> dict[str, Any]:
    """The providers, and the models of those the user has an account for."""
    accounts = read_accounts()
    for name, variable in KEY_VARIABLES.items():
        if name not in accounts and environ.get(variable, "").strip():
            accounts[name] = {"type": "api_key"}
    models = [
        model
        for name, account in accounts.items()
        for model in _models_of(name, account)
    ]
    data: dict[str, Any] = {"providers": _providers(accounts)}
    if models:
        data["models"] = {model["alias"]: model for model in models}
    return data


def _providers(accounts: Mapping[str, Account]) -> list[dict[str, Any]]:
    providers: list[dict[str, Any]] = [
        {
            "name": ANTHROPIC,
            "api_base": "https://api.anthropic.com",
            "api_style": "anthropic",
            "api_key_env_var": KEY_VARIABLES[ANTHROPIC],
        },
        {
            "name": OPENAI,
            "api_base": "https://api.openai.com/v1",
            "api_style": "openai-responses",
            "api_key_env_var": KEY_VARIABLES[OPENAI],
        },
        {
            "name": CLAUDE_CODE,
            "api_base": "https://api.anthropic.com",
            "api_style": "claude-code",
        },
        {
            "name": CHATGPT,
            "api_base": "https://api.openai.com/v1",
            "api_style": "openai-chatgpt",
        },
        # One for each API of Copilot, since a provider has one style. The token
        # usually names another address, which then counts.
        *(
            {
                "name": f"copilot-{api}",
                "api_base": copilot_default_base(
                    accounts.get(COPILOT, {}).get("domain")
                ),
                "api_style": f"copilot-{api}",
                "reasoning_field_name": "reasoning_text",
            }
            for api in ("messages", "responses", "chat")
        ),
    ]
    for provider in providers:
        account = accounts.get(provider["name"], {})
        if account.get("type") == "command":
            provider["credential_command"] = account["command"]
    return providers


def copilot_default_base(domain: str | None) -> str:
    """The address of Copilot, for a token that names none."""
    if domain:
        return f"https://copilot-api.{domain}"
    return "https://api.individual.githubcopilot.com"


def _models_of(name: str, account: Account) -> list[dict[str, Any]]:
    if name == COPILOT:
        offered = {model["id"] for model in account.get("models") or []}
        return [
            {**_model(COPILOT, facts), "provider": f"copilot-{facts['api']}"}
            for facts in known_models()[COPILOT]
            if facts["id"] in offered
        ]
    if name in _LABELS:
        offered = account.get("models")
        return [
            _plan_model(name, model)
            for model in (offered if isinstance(offered, list) else [])
        ]
    if name in KEY_VARIABLES:
        return [_model(name, facts) for facts in known_models()[name]]
    return []


_LABELS = {CLAUDE_CODE: "Claude plan", CHATGPT: "ChatGPT plan", COPILOT: "Copilot"}


_NEWER = {
    # What is assumed of a model that is newer than ``models.json``.
    CLAUDE_CODE: {"context": 200_000, "output": 64_000, "levels": ["off"]},
    CHATGPT: {
        "context": 272_000,
        "output": 128_000,
        "levels": ["low", "medium", "high"],
    },
}


def _model(provider: str, facts: Mapping[str, Any]) -> dict[str, Any]:
    label = _LABELS.get(provider)
    levels = facts["levels"]
    model = {
        "name": facts["id"],
        "provider": provider,
        "alias": f"{provider}/{facts['id']}",
        "display_name": f"{facts['name']} ({label})" if label else facts["name"],
        "max_context_length": facts["context"],
        "max_output_tokens": facts["output"],
        "supports_images": facts["images"],
        "thinking_levels": levels,
        "thinking": "high" if "high" in levels else levels[-1],
    }
    if label is None:
        # A plan has no price per token, and one here would add up to a bill the
        # user never gets.
        entered, cached, written = facts["price"]
        model |= {
            "input_price": entered,
            "cached_input_price": cached,
            "output_price": written,
        }
    return model


def _plan_model(provider: str, offered: Mapping[str, Any]) -> dict[str, Any]:
    """A model as the plan's own list names it."""
    maker = ANTHROPIC if provider == CLAUDE_CODE else OPENAI
    route = offered["id"]
    plain = _plain(route)
    known = {facts["id"]: facts for facts in known_models()[maker]}.get(plain)
    if known is None:
        known = {**_NEWER[provider], "name": offered["name"], "images": True}
        if offered.get("large"):
            known["context"] = 1_000_000
        if offered.get("levels"):
            known["levels"] = offered["levels"]
    return {**_model(provider, {**known, "id": plain}), "name": route}


def _plain(route: str) -> str:
    # The part in brackets is how Claude Code is asked for the large window.
    return route.removesuffix("[1m]")


@cache
def known_models() -> dict[str, list[dict[str, Any]]]:
    text = Path(__file__).with_name("models.json").read_text(encoding="utf-8")
    return json.loads(text)


__all__ = [
    "ANTHROPIC",
    "CHATGPT",
    "CLAUDE_CODE",
    "COPILOT",
    "KEY_VARIABLES",
    "OPENAI",
    "Account",
    "AccountError",
    "account_configuration",
    "accounts_locked",
    "add_models",
    "check_key_can_be_noted",
    "copilot_default_base",
    "is_account_model",
    "known_models",
    "note_key_saved",
    "read_accounts",
    "remove_account",
    "save_account",
]
