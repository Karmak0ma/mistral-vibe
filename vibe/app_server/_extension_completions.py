"""Asks a model for a Python extension, outside the conversation.

The question goes the way of Vibe's own side calls, such as ``/btw``: with the
session's credentials, to any model the user can pick, and charged to the limits of
the run. The conversation does not change, and the model gets no tools.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from vibe.app_server._utility_call_context import UtilityCallContext
from vibe.core.llm.completion import (
    CompletionTransport,
    UtilityCompletionError,
    complete_once,
)
from vibe.core.telemetry.build_metadata import build_request_metadata
from vibe.core.types import LLMMessage, Role
from vibe.extensions import Model, ModelError, Reply

if TYPE_CHECKING:
    from vibe.config_values import ThinkingLevel
    from vibe.core.config import ModelConfig, VibeConfigSchema
    from vibe.core.llm.completion_budget import RunCompletionBudget


@dataclass(frozen=True, slots=True)
class Question:
    prompt: str
    model: str
    system: str
    thinking: str | None
    on_text: Callable[[str], None] | None


def offered_models(config: VibeConfigSchema) -> Sequence[Model]:
    return tuple(
        Model(
            alias=alias,
            name=model.display_name or alias,
            provider=model.provider,
            thinking_levels=tuple(model.thinking_levels),
            thinking=model.thinking,
        )
        for alias, model in config.runnable_models().items()
    )


async def ask_model(
    question: Question, context: UtilityCallContext, budget: RunCompletionBudget | None
) -> Reply:
    from mistralai_vibe_local_harness.vibe import CompletionPricing

    model = _chosen(question, context.config)
    try:
        provider = context.config.get_provider_for_model(model)
    except ValueError as error:
        raise ModelError(str(error)) from error
    messages = [LLMMessage(role=Role.user, content=question.prompt)]
    if question.system:
        messages.insert(0, LLMMessage(role=Role.system, content=question.system))

    async def tell(text: str) -> None:
        if question.on_text is not None:
            question.on_text(text)

    try:
        reply = await complete_once(
            provider=provider,
            model=model,
            messages=messages,
            max_tokens=None,
            metadata=build_request_metadata(
                launch_context=context.launch_context,
                session_id=context.session_id,
                call_type="secondary_call",
            ).model_dump(exclude_none=True),
            transport=CompletionTransport.from_config(
                context.config, http_transport_pool=context.http_transport_pool
            ),
            credentials=None
            if context.credentials is None
            else context.credentials.for_provider(provider.name),
            pricing=CompletionPricing(
                input_per_million=model.input_price,
                output_per_million=model.output_price,
                cached_input_per_million=model.cached_input_price,
            ),
            budget=budget,
            on_text=None if question.on_text is None else tell,
            completion_backend=context.completion_backend,
        )
    except UtilityCompletionError as error:
        reason = error.explanation or str(error)
        raise ModelError(f"{question.model}: {reason}") from error
    return Reply(
        text=reply.text,
        complete=reply.finish_reason == "stop",
        input_tokens=reply.usage.input_tokens,
        cached_input_tokens=reply.usage.cached_input_tokens,
        output_tokens=reply.usage.output_tokens,
    )


def settle(answered: Future[Reply], task: asyncio.Task[Reply]) -> None:
    """Hand the end of ``task`` to who waits for ``answered``, if anybody still does."""
    if not answered.set_running_or_notify_cancel():
        if not task.cancelled():
            # Read, or asyncio reports it as an error that nobody saw.
            task.exception()
        return
    if task.cancelled():
        answered.set_exception(ModelError("the session closed before the reply"))
    elif (error := task.exception()) is None:
        answered.set_result(task.result())
    elif isinstance(error, ModelError):
        answered.set_exception(error)
    else:
        told = ModelError(f"{type(error).__name__}: {error}")
        told.__cause__ = error
        answered.set_exception(told)


def _chosen(question: Question, config: VibeConfigSchema) -> ModelConfig:
    model = config.runnable_models().get(config.resolve_model_name(question.model))
    if model is None:
        raise ModelError(f"there is no model {question.model!r}")
    if question.thinking is None:
        return model
    if question.thinking not in {*model.thinking_levels, model.thinking}:
        offers = ", ".join(model.thinking_levels)
        raise ModelError(
            f"{question.model} has no thinking level {question.thinking!r}, but {offers}"
        )
    return model.model_copy(
        update={"thinking": cast("ThinkingLevel", question.thinking)}
    )


__all__ = ["Question", "ask_model", "offered_models", "settle"]
