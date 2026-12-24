from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import stat
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from vibe.core.accounts import (
    CHATGPT,
    account_configuration,
    chatgpt,
    read_accounts,
    save_account,
)
from vibe.core.accounts.chatgpt import REDIRECT_URI, ChatGPTError, SignIn, access_token
from vibe.core.config import ModelConfig, ProviderConfig, VibeConfigSchema


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The forms OpenAI's token server got; it answers each with new tokens."""
    forms: list[dict[str, str]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/models":
            assert request.headers["authorization"] == "Bearer access-0"
            sol = {"slug": "gpt-6.2-sol", "visibility": "list"}
            hidden = {"slug": "inner", "visibility": "hide"}
            return httpx2.Response(200, json={"models": [sol, hidden]})
        number = len(forms)
        form = parse_qs(request.content.decode())
        forms.append({name: values[0] for name, values in form.items()})
        return httpx2.Response(
            200,
            json={
                "access_token": f"access-{number}",
                "refresh_token": f"refresh-{number}",
                "expires_in": 3600,
                "scope": "openid chatgpt.tokens.use.direct",
            },
        )

    client = httpx2.Client(transport=httpx2.MockTransport(answer))
    monkeypatch.setattr(chatgpt.httpx2, "Client", lambda **_: nullcontext(client))
    return forms


def test_a_chatgpt_sign_in_is_saved_for_its_owner_and_refreshed_once(
    sent: list[dict[str, str]], home: Path
) -> None:
    attempt = SignIn.begin()
    asked = parse_qs(urlsplit(attempt.url).query)
    assert asked["agent_name_hint"] == ["Mistral Vibe"]

    attempt.finish(f"{REDIRECT_URI}?code=c&client_id=issued&state={attempt.state}")

    assert sent[-1]["code_verifier"] == attempt.verifier
    assert access_token() == "access-0"
    assert [model["id"] for model in read_accounts()[CHATGPT]["models"]] == [
        "gpt-6.2-sol"
    ]
    assert stat.S_IMODE((home / "accounts.json").stat().st_mode) == 0o600

    save_account(CHATGPT, {**read_accounts()[CHATGPT], "expires": time.time() + 60})
    assert [access_token(), access_token()] == ["access-1", "access-1"]
    assert sent[-1]["refresh_token"] == "refresh-0"
    assert sent[-1]["client_id"] == "issued"
    # OpenAI refused this one before its time.
    assert access_token(refused="access-1") == "access-2"
    # The installation keeps its ID at the next sign-in.
    assert SignIn.begin().host == attempt.host


def test_a_chatgpt_answer_to_another_sign_in_is_refused(
    sent: list[dict[str, str]],
) -> None:
    attempt = SignIn.begin()

    with pytest.raises(ChatGPTError, match="another sign-in"):
        attempt.finish(f"{REDIRECT_URI}?code=c&client_id=x&state=other")
    with pytest.raises(ChatGPTError, match="must start with"):
        attempt.finish(f"https://evil.example/?code=c&state={attempt.state}")

    assert sent == []
    assert read_accounts() == {}


def test_only_the_models_of_an_account_are_offered() -> None:
    assert "models" not in account_configuration({})

    save_account(
        "claude-code",
        {
            "models": [
                {"id": "claude-opus-5-5[1m]", "name": "Opus"},
                {"id": "new", "name": "New"},
            ]
        },
    )
    save_account(CHATGPT, {"models": [{"id": "gpt-6.2-sol", "name": "Sol"}]})
    data = account_configuration({"ANTHROPIC_API_KEY": "from-the-shell"})

    for provider in data["providers"]:
        ProviderConfig.model_validate(provider)
    models = {
        alias: ModelConfig.model_validate(model)
        for alias, model in data["models"].items()
    }
    providers = {model.provider for model in models.values()}
    assert providers == {"claude-code", "chatgpt", "anthropic"}
    opus = models["claude-code/claude-opus-5-5"]
    assert opus.name == "claude-opus-5-5[1m]"
    assert "off" not in opus.thinking_levels
    assert models["chatgpt/gpt-6.2-sol"].display_name == "GPT-6.2 Sol (ChatGPT plan)"
    # A plan is not billed by the token.
    assert opus.input_price == 0 < models["anthropic/claude-opus-5-5"].input_price
    assert "from-the-shell" not in json.dumps(data)


def test_an_account_never_becomes_the_model_by_itself() -> None:
    model = {"provider": "llamacpp", "name": "local"}
    account = {"provider": "anthropic", "name": "claude-fable-5"}
    config = VibeConfigSchema.model_validate({
        "models": {"anthropic/claude-fable-5": account, "mine": model},
        "providers": account_configuration({})["providers"]
        + [{"name": "llamacpp", "api_base": "http://127.0.0.1"}],
    })

    assert config.get_active_model().alias == "mine"
