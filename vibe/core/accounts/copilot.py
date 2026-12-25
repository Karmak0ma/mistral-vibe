"""A GitHub Copilot plan, signed in to the way pi does.

The sign-in uses the client ID of Copilot Chat in VS Code: GitHub gives the models to
the programs it knows only. The user chose this knowing it; see
docs/adr/0026-provider-accounts.md. GitHub's token lasts, and buys a Copilot token that
ends after about half an hour.

Follows ``github-copilot.ts`` of pi (MIT).
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
import re
import time
from typing import Any

import httpx2

from mistralai_vibe_local_harness.vibe.adapters.generic._copilot import (
    COPILOT_HEADERS,
    copilot_api_base,
)
from vibe.core.accounts import (
    COPILOT,
    Account,
    AccountError,
    accounts_locked,
    copilot_default_base,
    known_models,
    read_accounts,
    save_account,
)
from vibe.utils.http import build_ssl_context

_CLIENT_ID = "Iv1.b507a08c87ecfe98"
_API_VERSION = "2026-06-01"
_GITHUB = "github.com"
_INDIVIDUAL_BASE = copilot_default_base(None)
# So that a long request does not start with a token that is about to end.
_REFRESH_EARLY_S = 300
_REFUSED_STATUSES = frozenset({401, 403, 404})

SIGN_IN_AGAIN = "Your GitHub Copilot sign-in has ended. Run /login copilot again."


class CopilotError(AccountError):
    """Something the user can read and act on."""


@dataclass(slots=True)
class SignIn:
    """One attempt: the user types ``user_code`` on ``page`` while Vibe asks GitHub."""

    domain: str
    user_code: str
    page: str
    device_code: str
    interval: float
    ends: float

    @classmethod
    def begin(cls, address: str = "") -> SignIn:
        """``address`` is that of a GitHub Enterprise; none means github.com."""
        domain = _domain(address)
        answer = _post_form(
            f"https://{domain}/login/device/code",
            {"client_id": _CLIENT_ID, "scope": "read:user"},
        )
        page = str(answer.get("verification_uri", ""))
        # It is given to the program that opens addresses, which opens more than pages.
        if not page.startswith("https://"):
            raise CopilotError("GitHub did not answer with a page to sign in on.")
        return cls(
            domain=domain,
            user_code=answer["user_code"],
            page=page,
            device_code=answer["device_code"],
            interval=max(1, answer.get("interval", 5)),
            ends=time.monotonic() + answer["expires_in"],
        )

    def poll(self) -> str | None:
        """GitHub's token, or none while the user is not done."""
        if time.monotonic() > self.ends:
            raise CopilotError("The code has ended. Run /login copilot again.")
        answer = _post_form(
            f"https://{self.domain}/login/oauth/access_token",
            {
                "client_id": _CLIENT_ID,
                "device_code": self.device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        if token := answer.get("access_token"):
            return token
        match answer.get("error"):
            case "authorization_pending":
                return None
            case "slow_down":
                self.interval = answer.get("interval") or self.interval + 5
                return None
            case error:
                reason = answer.get("error_description") or error
                raise CopilotError(f"GitHub did not sign you in: {reason}")

    def finish(self, github_token: str) -> int:
        """Save the account. Returns how many models it has."""
        account: Account = {
            "type": "oauth",
            "domain": None if self.domain == _GITHUB else self.domain,
            "refresh": github_token,
        }
        account |= _copilot_token(account)
        account["models"] = offered_models(account, switch_on=True)
        if not account["models"]:
            raise CopilotError("Your Copilot plan has no models that Vibe knows.")
        with accounts_locked():
            save_account(COPILOT, account)
        return len(account["models"])


def access_token(*, refused: str | None = None) -> str:
    """A token that works now. ``refused`` is one Copilot did not take."""
    account = _account()
    if _is_good(account, refused):
        return account["access"]
    with accounts_locked():
        # Another Vibe may have done it while this one waited.
        account = _account()
        if not _is_good(account, refused):
            account |= _copilot_token(account)
            save_account(COPILOT, account)
        return account["access"]


def _account() -> Account:
    account = read_accounts().get(COPILOT)
    if account is None or not {"access", "refresh"} <= account.keys():
        raise CopilotError(SIGN_IN_AGAIN)
    return account


def _is_good(account: Account, refused: str | None) -> bool:
    return (
        account["access"] != refused
        and time.time() < account.get("expires", 0) - _REFRESH_EARLY_S
    )


def _domain(address: str) -> str:
    if not address.strip():
        return _GITHUB
    domain = re.sub(r"^https?://", "", address.strip()).split("/")[0].lower()
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain):
        raise CopilotError(f"{address} is not the address of a GitHub Enterprise.")
    return domain


def _copilot_token(account: Account) -> dict[str, Any]:
    with _client() as client:
        response = client.get(
            f"https://api.{account['domain'] or _GITHUB}/copilot_internal/v2/token",
            headers=_headers(account["refresh"]),
        )
    if response.status_code in _REFUSED_STATUSES:
        raise CopilotError(
            f"GitHub gives this account no Copilot access (HTTP {response.status_code})"
            ". Check your Copilot plan, then run /login copilot again."
        )
    response.raise_for_status()
    answer = response.json()
    return {"access": answer["token"], "expires": answer["expires_at"]}


def offered_models(account: Account, *, switch_on: bool) -> list[dict[str, Any]]:
    """The models of this plan that Vibe knows how to ask.

    Some are off until the user accepts their terms, which in VS Code is a button.
    Like pi, a sign-in switches them on; nothing the user did not start may do so.
    """
    base = copilot_api_base(account["access"]) or copilot_default_base(
        account["domain"]
    )
    headers = _headers(account["access"])
    known = {model["id"] for model in known_models()[COPILOT]}
    with _client() as client:
        response = client.get(
            f"{base}/models", headers={**headers, "X-GitHub-Api-Version": _API_VERSION}
        )
        if not response.is_success:
            raise CopilotError(
                "GitHub signed you in, but Copilot did not name your models (HTTP "
                f"{response.status_code}). Try /login copilot again later."
            )
        offered = response.json()["data"]
        picked = [
            model
            for model in offered
            if model.get("model_picker_enabled") and _policy(model) != "disabled"
        ]
        usable = {model["id"] for model in picked}
        if not picked and base == _INDIVIDUAL_BASE:
            # Some personal plans mark no model for the picker, not even those that are
            # on. Elsewhere, no mark means that the organization offers none.
            picked = offered
            usable = {model["id"] for model in offered if _policy(model) == "enabled"}
        waiting = [
            model["id"]
            for model in picked
            if _policy(model) == "unconfigured" and model["id"] in known
        ]
        if switch_on:
            usable |= _switch_on(client, base, headers, waiting)
        return [{"id": model} for model in sorted(usable & known)]


def _policy(model: dict[str, Any]) -> str | None:
    return (model.get("policy") or {}).get("state")


def _switch_on(
    client: httpx2.Client, base: str, headers: dict[str, str], models: Sequence[str]
) -> set[str]:
    """Best effort: the others work without."""
    on = set()
    for model in models:
        with suppress(httpx2.HTTPError):
            response = client.post(
                f"{base}/models/{model}/policy",
                headers={
                    **headers,
                    "openai-intent": "chat-policy",
                    "x-interaction-type": "chat-policy",
                },
                json={"state": "enabled"},
            )
            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                break
            if response.is_success:
                on.add(model)
    return on


def _post_form(url: str, form: dict[str, str]) -> dict[str, Any]:
    with _client() as client:
        response = client.post(
            url,
            data=form,
            headers={
                "Accept": "application/json",
                "User-Agent": COPILOT_HEADERS["User-Agent"],
            },
        )
    response.raise_for_status()
    return response.json()


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        **COPILOT_HEADERS,
    }


def _client() -> httpx2.Client:
    return httpx2.Client(verify=build_ssl_context(), timeout=30)


__all__ = ["SIGN_IN_AGAIN", "CopilotError", "SignIn", "access_token", "offered_models"]
