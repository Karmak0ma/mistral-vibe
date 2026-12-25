"""A ChatGPT subscription, by OpenAI's "Sign in with ChatGPT" for open-source programs.

https://developers.openai.com/siwc/token-sharing-open-source. Vibe registers under its
own name at each sign-in, and OpenAI answers with a client ID for this computer. The
token goes to OpenAI's public Responses API.

Follows ``openai-chatgpt.ts`` of pi (MIT).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx2

from vibe.core.accounts import (
    CHATGPT,
    Account,
    AccountError,
    accounts_locked,
    read_accounts,
    save_account,
)
from vibe.utils.http import build_ssl_context

_AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
_RESOURCE = "https://api.openai.com/v1"
# OpenAI registers a new client for it and names that client in the callback.
_ANY_CLIENT = "dynamic_agent_client"
_NEEDED_SCOPE = "chatgpt.tokens.use.direct"
_SCOPE = f"openid profile email offline_access resource.invoke {_NEEDED_SCOPE}"
# OpenAI allows this address only.
REDIRECT_URI = "http://127.0.0.1:1455/auth/callback"
# So that a long request does not start with a token that is about to end.
_REFRESH_EARLY_S = 180
_REFUSED_STATUSES = frozenset({400, 401, 403})

SIGN_IN_AGAIN = "Your ChatGPT sign-in has ended. Run /login chatgpt to sign in again."


class ChatGPTError(AccountError):
    """Something the user can read and act on."""


@dataclass(frozen=True, slots=True)
class SignIn:
    """One attempt to sign in, from the page the user opens to the saved account."""

    host: str
    state: str
    verifier: str

    @classmethod
    def begin(cls) -> SignIn:
        # OpenAI knows an installation by this ID, so it stays the same.
        host = read_accounts().get(CHATGPT, {}).get("host") or str(uuid4())
        return cls(host, secrets.token_urlsafe(32), secrets.token_urlsafe(48))

    @property
    def url(self) -> str:
        digest = hashlib.sha256(self.verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return f"{_AUTHORIZE_URL}?" + urlencode({
            "client_id": _ANY_CLIENT,
            "agent_name_hint": "Mistral Vibe",
            "ext_agent_host_id": f"urn:uuid:{self.host}",
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "resource": _RESOURCE,
            "scope": _SCOPE,
            "state": self.state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "nonce": secrets.token_urlsafe(32),
        })

    def finish(self, address: str) -> int:
        """Save the account the browser came back with, at ``address``.

        Returns how many models it has.
        """
        parts = urlsplit(address.strip())
        if f"{parts.scheme}://{parts.netloc}{parts.path}" != REDIRECT_URI:
            raise ChatGPTError(f"The address must start with {REDIRECT_URI}")
        answer = {name: values[0] for name, values in parse_qs(parts.query).items()}
        if "error" in answer:
            raise ChatGPTError(f"ChatGPT did not sign you in: {answer['error']}")
        if not secrets.compare_digest(answer.get("state", ""), self.state):
            raise ChatGPTError("That address belongs to another sign-in. Try again.")
        if not answer.get("code") or not answer.get("client_id"):
            raise ChatGPTError("The address is not complete.")
        tokens = _tokens(
            {
                "grant_type": "authorization_code",
                "client_id": answer["client_id"],
                "code": answer["code"],
                "code_verifier": self.verifier,
                "redirect_uri": REDIRECT_URI,
                "resource": _RESOURCE,
            },
            refused="OpenAI did not accept this sign-in. Run /login chatgpt again.",
        )
        models = offered_models(tokens["access"])
        save_account(
            CHATGPT,
            {
                "type": "oauth",
                "host": self.host,
                "client": answer["client_id"],
                "models": models,
                **tokens,
            },
        )
        return len(models)


def access_token(*, refused: str | None = None) -> str:
    """A token that works now. ``refused`` is one OpenAI did not take."""
    account = _account()
    if _is_good(account, refused):
        return account["access"]
    with accounts_locked():
        # Another Vibe may have done it while this one waited.
        account = _account()
        if not _is_good(account, refused):
            account |= _tokens(
                {
                    "grant_type": "refresh_token",
                    "client_id": account["client"],
                    "refresh_token": account["refresh"],
                    "resource": _RESOURCE,
                },
                refused=SIGN_IN_AGAIN,
            )
            save_account(CHATGPT, account)
        return account["access"]


def _account() -> Account:
    account = read_accounts().get(CHATGPT)
    if account is None or not {"access", "refresh", "client"} <= account.keys():
        raise ChatGPTError(SIGN_IN_AGAIN)
    return account


def _is_good(account: Account, refused: str | None) -> bool:
    return (
        account["access"] != refused
        and time.time() < account.get("expires", 0) - _REFRESH_EARLY_S
    )


def offered_models(token: str) -> list[dict[str, Any]]:
    """The models of this account, in OpenAI's order."""
    with httpx2.Client(verify=build_ssl_context(), timeout=30) as client:
        response = client.get(
            f"{_RESOURCE}/models", headers={"Authorization": f"Bearer {token}"}
        )
    if not response.is_success:
        raise ChatGPTError(
            "ChatGPT signed you in, but OpenAI did not name your models (HTTP "
            f"{response.status_code}). Try /login chatgpt again later."
        )
    models = [
        {"id": model["slug"], "name": model.get("display_name") or model["slug"]}
        for model in response.json().get("models") or []
        if model.get("visibility") == "list"
    ]
    if not models:
        raise ChatGPTError("OpenAI offers your ChatGPT account no models here.")
    return models


def _tokens(form: dict[str, str], *, refused: str) -> dict[str, Any]:
    with httpx2.Client(verify=build_ssl_context(), timeout=30) as client:
        response = client.post(_TOKEN_URL, data=form)
    if response.status_code in _REFUSED_STATUSES:
        # The body can repeat what was sent, so it is not shown.
        raise ChatGPTError(refused)
    response.raise_for_status()
    answer = response.json()
    if _NEEDED_SCOPE not in str(answer.get("scope", "")).split():
        raise ChatGPTError(
            "ChatGPT signed you in, but did not let Vibe use your plan. Your plan or "
            "your organization may not allow it."
        )
    return {
        "access": answer["access_token"],
        "refresh": answer["refresh_token"],
        "expires": time.time() + answer["expires_in"],
    }


__all__ = [
    "REDIRECT_URI",
    "SIGN_IN_AGAIN",
    "ChatGPTError",
    "SignIn",
    "access_token",
    "offered_models",
]
