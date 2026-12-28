from __future__ import annotations

import asyncio
from concurrent.futures import Future
from typing import Any, cast

import pytest

from vibe.app_server import _extension_completions as completions
from vibe.app_server._extension_completions import (
    Question,
    ask_model,
    offered_models,
    settle,
)
from vibe.app_server._extension_messages import ExtensionMessages
from vibe.app_server._utility_call_context import UtilityCallContext
from vibe.core.config import ModelConfig, ProviderConfig
from vibe.core.llm.completion import (
    UtilityCompletionError,
    UtilityReply,
    UtilityTokenUsage,
)
from vibe.extensions import Completion, ModelError, Reply

_ANSWER = Reply("fine", True, 7, 2, 3)


class _Config:
    api_timeout = 1.0
    api_retry_max_elapsed_time = 1.0
    api_stream_idle_timeout = 1.0
    enable_system_trust_store = False

    def tls_client_certificate(self) -> None:
        return None

    def runnable_models(self) -> dict[str, ModelConfig]:
        return {
            "other/big": ModelConfig(
                name="big",
                provider="other",
                alias="other/big",
                thinking_levels=["low", "high"],
                thinking="low",
                input_price=3,
            )
        }

    def resolve_model_name(self, name: str) -> str:
        return name

    def get_provider_for_model(self, model: ModelConfig) -> ProviderConfig:
        return ProviderConfig(name=model.provider, api_base="http://other/v1")


def _context() -> UtilityCallContext:
    return UtilityCallContext(
        config=cast(Any, _Config()),
        session_id="one",
        launch_context=None,
        telemetry=None,
        credentials=None,
    )


def _question(**changes: Any) -> Question:
    values = {"model": "other/big", "system": "Be brief.", "thinking": "high"}
    return Question(**{"prompt": "Is it right?", "on_text": None, **values, **changes})


@pytest.mark.asyncio
async def test_a_question_goes_to_the_model_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict[str, Any] = {}

    async def complete(**request: Any) -> UtilityReply:
        sent.update(request)
        await request["on_text"]("fi")
        return UtilityReply("fine", UtilityTokenUsage(7, 3, 10, 2), "length")

    monkeypatch.setattr(completions, "complete_once", complete)
    seen: list[str] = []
    budget = cast(Any, object())

    reply = await ask_model(_question(on_text=seen.append), _context(), budget)

    assert reply == Reply("fine", False, 7, 2, 3)
    assert (sent["provider"].name, sent["model"].name) == ("other", "big")
    assert sent["model"].thinking == "high"
    assert [message.content for message in sent["messages"]] == [
        "Be brief.",
        "Is it right?",
    ]
    assert sent["budget"] is budget and sent["pricing"].input_per_million == 3
    assert seen == ["fi"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "told"),
    [
        ({"model": "gone"}, "there is no model 'gone'"),
        ({"thinking": "max"}, "has no thinking level 'max', but low, high"),
        ({}, "other/big: You are out of credits"),
    ],
)
async def test_what_went_wrong_is_told(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], told: str
) -> None:
    async def refuse(**request: Any) -> UtilityReply:
        raise UtilityCompletionError(
            "HTTP 402", status=402, rejection=None, explanation="You are out of credits"
        )

    monkeypatch.setattr(completions, "complete_once", refuse)

    with pytest.raises(ModelError, match=told):
        await ask_model(_question(**changes), _context(), None)


def test_the_models_are_plain_facts() -> None:
    [model] = offered_models(cast(Any, _Config()))

    assert (model.alias, model.name, model.provider) == (
        "other/big",
        "other/big",
        "other",
    )
    assert (model.thinking_levels, model.thinking) == (("low", "high"), "low")


class _Adapter:
    """The parts of a session that a question needs."""

    session_id = "one"
    _closed = False

    def __init__(self) -> None:
        self._subscription_tasks: set[asyncio.Task[Any]] = set()
        budget = type("Slot", (), {"budget": None})
        self._context = type("Context", (), {"completion_budget": budget})

    def _utility_call_context(self) -> UtilityCallContext:
        return _context()

    async def _read_history_entries(self) -> list[Any]:
        return []


def _ask(session: ExtensionMessages) -> Completion:
    return session.complete(
        "Is it right?", model="other/big", system="", thinking=None, on_text=None
    )


@pytest.mark.asyncio
async def test_an_answer_reaches_a_thread_and_a_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answer(*_: Any) -> Reply:
        return _ANSWER

    monkeypatch.setattr("vibe.app_server._extension_messages.ask_model", answer)
    session = ExtensionMessages(cast(Any, _Adapter())).on_this_loop()

    assert await _ask(session) == _ANSWER
    assert await asyncio.to_thread(lambda: _ask(session).result()) == _ANSWER
    with pytest.raises(RuntimeError, match="await the completion"):
        _ask(session).result()


@pytest.mark.asyncio
async def test_a_question_ends_with_who_asked_it_and_with_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def think(*_: Any) -> Reply:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            stopped.set()
        return _ANSWER

    monkeypatch.setattr("vibe.app_server._extension_messages.ask_model", think)
    adapter = _Adapter()
    session = ExtensionMessages(cast(Any, adapter)).on_this_loop()

    async def wait() -> Reply:
        return await _ask(session)

    waiting = asyncio.create_task(wait())
    await started.wait()
    waiting.cancel()
    await asyncio.wait_for(stopped.wait(), 5)

    started.clear()
    waiting = asyncio.create_task(wait())
    await started.wait()
    for task in list(adapter._subscription_tasks):
        task.cancel()
    with pytest.raises(ModelError, match="the session closed"):
        await waiting


@pytest.mark.asyncio
async def test_an_unknown_fault_is_a_model_error_too() -> None:
    async def fail() -> Reply:
        raise KeyError("oops")

    task = asyncio.create_task(fail())
    await asyncio.wait([task])
    answered: Future[Reply] = Future()
    settle(answered, task)

    with pytest.raises(ModelError, match="KeyError: 'oops'"):
        answered.result()
