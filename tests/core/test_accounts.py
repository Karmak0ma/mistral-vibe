from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
import stat
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from tests.stubs.claude_code_stand_in import install_claude_code_stand_in
from vibe.core.accounts import (
    CHATGPT,
    CLAUDE_CODE,
    COPILOT,
    AccountError,
    account_configuration,
    add_models,
    chatgpt,
    copilot,
    read_accounts,
    remove_account,
    save_account,
)
from vibe.core.accounts.chatgpt import REDIRECT_URI, ChatGPTError, SignIn, access_token
from vibe.core.accounts.refresh import refresh_models
from vibe.core.config import ModelConfig, ProviderConfig, VibeConfigSchema
from vibe.core.config.layers import accounts as accounts_layer
from vibe.core.config.layers.accounts import AccountsLayer
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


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


class _GitHub:
    """GitHub and Copilot, as far as a sign-in needs them."""

    def __init__(self) -> None:
        self.answers = [{"error": "authorization_pending"}, {"access_token": "gho"}]
        self.tokens = 0
        self.switched_on: list[str] = []
        self.token_status = 200
        self.models = [
            _copilot_model("claude-opus-5.5", policy="unconfigured"),
            _copilot_model("gpt-6.2-sol"),
            _copilot_model("gemini-4-neon", policy="disabled"),
            _copilot_model("grok-4.7", picker=False),
            _copilot_model("not-known-to-vibe"),
        ]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        assert request.headers["user-agent"].startswith("GitHubCopilotChat/")
        if path == "/login/device/code":
            return httpx2.Response(
                200,
                json={
                    "device_code": "device",
                    "user_code": "ABCD-1234",
                    "verification_uri": "https://github.com/login/device",
                    "interval": 5,
                    "expires_in": 900,
                },
            )
        if path == "/login/oauth/access_token":
            return httpx2.Response(200, json=self.answers.pop(0))
        if path == "/copilot_internal/v2/token":
            assert request.headers["authorization"] == "Bearer gho"
            self.tokens += 1
            token = f"tid={self.tokens};proxy-ep=proxy.business.githubcopilot.com;"
            ends = time.time() + 1500
            return httpx2.Response(
                self.token_status, json={"token": token, "expires_at": ends}
            )
        assert request.url.host == "api.business.githubcopilot.com"
        assert request.headers["authorization"].startswith("Bearer tid=")
        if path == "/models":
            return httpx2.Response(200, json={"data": self.models})
        self.switched_on.append(path)
        return httpx2.Response(200)


def _copilot_model(name: str, *, picker: bool = True, policy: str = "enabled") -> dict:
    return {"id": name, "model_picker_enabled": picker, "policy": {"state": policy}}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    server = _GitHub()
    client = httpx2.Client(transport=httpx2.MockTransport(server))
    monkeypatch.setattr(copilot.httpx2, "Client", lambda **_: nullcontext(client))
    return server


def test_a_copilot_sign_in_offers_the_models_of_the_plan(github: _GitHub) -> None:
    attempt = copilot.SignIn.begin()
    assert attempt.user_code == "ABCD-1234"
    assert attempt.poll() is None
    token = attempt.poll()
    assert token == "gho"

    assert attempt.finish(token) == 2

    assert github.switched_on == ["/models/claude-opus-5.5/policy"]
    models = account_configuration({})["models"]
    assert {alias: model["provider"] for alias, model in models.items()} == {
        "copilot/claude-opus-5.5": "copilot-messages",
        "copilot/gpt-6.2-sol": "copilot-responses",
    }


def test_a_copilot_token_is_renewed_until_github_refuses(github: _GitHub) -> None:
    copilot.SignIn.begin().finish("gho")
    first = copilot.access_token()
    assert (copilot.access_token(), github.tokens) == (first, 1)

    second = copilot.access_token(refused=first)
    assert second != first

    github.token_status = 403
    with pytest.raises(copilot.CopilotError, match="no Copilot access"):
        copilot.access_token(refused=second)


def test_a_personal_plan_without_picker_marks_has_the_models_that_are_on(
    github: _GitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model in github.models:
        model["model_picker_enabled"] = False
    attempt = copilot.SignIn.begin()

    with pytest.raises(copilot.CopilotError, match="no models"):
        attempt.finish("gho")

    monkeypatch.setattr(
        copilot, "_INDIVIDUAL_BASE", "https://api.business.githubcopilot.com"
    )
    assert attempt.finish("gho") == 3


def _ids(name: str) -> list[str]:
    return [model["id"] for model in read_accounts()[name]["models"]]


@pytest.mark.asyncio
async def test_a_refresh_adds_new_models_of_each_plan_and_takes_none_away(
    github: _GitHub, home: Path
) -> None:
    copilot.SignIn.begin().finish("gho")
    github.switched_on.clear()
    github.models = [
        _copilot_model("claude-sonnet-5.5"),
        _copilot_model("claude-opus-5", policy="unconfigured"),
    ]
    old = [{"id": "claude-old", "name": "Old"}, {"id": "claude-new-9", "name": "9"}]
    save_account(CLAUDE_CODE, {"type": "claude-code", "models": old})
    # Its sign-in is incomplete, which must not stop the others.
    save_account(CHATGPT, {"models": [{"id": "gpt-6.2-sol", "name": "Sol"}]})
    program = home / "claude"
    install_claude_code_stand_in(program)
    environ = {"VIBE_CLAUDE_CODE_COMMAND": str(program), "PATH": "/usr/bin:/bin"}

    assert await refresh_models(environ)

    assert _ids(CLAUDE_CODE) == ["claude-sonnet-5-5", "claude-new-9[1m]", "claude-old"]
    assert _ids(COPILOT) == ["claude-sonnet-5.5", "claude-opus-5.5", "gpt-6.2-sol"]
    assert _ids(CHATGPT) == ["gpt-6.2-sol"]
    # Accepting terms is for the user, at a sign-in.
    assert github.switched_on == []
    assert not await refresh_models(environ)


def test_a_late_refresh_does_not_undo_a_sign_out_or_a_new_sign_in() -> None:
    seen = {"access": "old", "models": [{"id": "a"}]}

    assert not add_models(CHATGPT, seen, [{"id": "b"}])
    assert read_accounts() == {}

    save_account(CHATGPT, {"access": "new", "models": [{"id": "c"}]})
    assert not add_models(CHATGPT, seen, [{"id": "b"}])

    # Only the token was renewed.
    save_account(CHATGPT, {"access": "new", "models": [{"id": "a"}]})
    assert add_models(CHATGPT, seen, [{"id": "b"}])
    assert read_accounts()[CHATGPT] == {
        "access": "new",
        "models": [{"id": "b"}, {"id": "a"}],
    }


def test_two_vibes_that_find_the_same_new_models_both_show_them() -> None:
    seen = {"models": [{"id": "a"}]}
    save_account(CHATGPT, seen)

    assert add_models(CHATGPT, seen, [{"id": "b"}])
    assert add_models(CHATGPT, seen, [{"id": "b"}])

    assert not add_models(CHATGPT, read_accounts()[CHATGPT], [{"id": "b"}])


@pytest.mark.asyncio
async def test_a_refresh_does_not_spend_a_chatgpt_refresh_token(
    sent: list[dict[str, str]],
) -> None:
    account = {
        "access": "access-0",
        "refresh": "once",
        "client": "issued",
        "models": [{"id": "old", "name": "Old"}],
    }
    # It still works, but ends too soon for a request to a model.
    save_account(CHATGPT, {**account, "expires": time.time() + 60})
    assert not await refresh_models({})
    assert read_accounts()[CHATGPT]["refresh"] == "once"

    save_account(CHATGPT, {**account, "expires": time.time() + 3600})
    assert await refresh_models({})
    assert _ids(CHATGPT) == ["gpt-6.2-sol", "old"]
    assert sent == []


@pytest.mark.parametrize("content", [b'{"chatgpt": {"access": "a"},}', b"\xff", b"[]"])
def test_a_file_that_cannot_be_read_is_never_written_over(
    home: Path, content: bytes
) -> None:
    file = home / "accounts.json"
    file.write_bytes(content)

    # Sessions go on without the accounts.
    assert read_accounts() == {}
    with pytest.raises(AccountError, match="accounts.json"):
        save_account(COPILOT, {"access": "new"})
    with pytest.raises(AccountError, match="accounts.json"):
        remove_account(CHATGPT)

    assert file.read_bytes() == content


@pytest.mark.asyncio
async def test_a_reload_for_another_client_keeps_the_models_of_ones_own_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # The suite hides the keys of whoever runs it from this layer.
    monkeypatch.setattr(accounts_layer, "account_configuration", account_configuration)
    mine = SessionEnvironment.from_client({"ANTHROPIC_API_KEY": "mine", "HOME": "/"})
    with using_session_environment(mine):
        # A session works on a copy of the layers it was opened with.
        layer = deepcopy(AccountsLayer())
        before = await layer.load()

    with using_session_environment(SessionEnvironment.from_client({"HOME": "/"})):
        after = await layer.load(force=True)
        theirs = await AccountsLayer().load()

    assert (after.model_extra or {})["models"] == (before.model_extra or {})["models"]
    assert "models" not in (theirs.model_extra or {})
