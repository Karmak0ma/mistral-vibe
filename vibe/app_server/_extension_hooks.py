"""The events of extensions that Vibe's runtimes report through hooks.

The hook points and their data are the same in the local Runtime and in the target
runtime, and the types are not. So each event has one method that knows neither, and
one for each runtime that translates.

What a runtime holds of an extension never names one, see ``_extension_host``: there
is one binding for each event.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import replace
import secrets
from typing import TYPE_CHECKING, Any, Final, Protocol

from vibe.app_server._extension_calls import FAULTS, Running, check
from vibe.extensions import (
    Block,
    InputEvent,
    ReplaceArguments,
    ReplaceText,
    ToolCallEvent,
    ToolResultEvent,
    TurnEndEvent,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import (
        RustCompletionHookInput,
        RustHarnessHookBinding,
        RustPostAgentTurnHookResult,
        RustPostToolCallHookInput,
        RustPostToolCallHookResult,
        RustPreAgentTurnHookInput,
        RustPreAgentTurnHookResult,
        RustPreToolCallHookInput,
        RustPreToolCallHookResult,
    )
    from mistralai_vibe_local_harness.vibe import HookContext, HookHandlers

_PREFIX: Final = "extensions:"
_HOOK_POINTS: Final = {
    "input": "pre_agent_turn",
    "tool_call": "pre_tool_call",
    "tool_result": "post_tool_call",
    "turn_end": "post_agent_turn",
}
EXTENSION_INPUT_BINDING_ID: Final = f"{_PREFIX}input"


def is_extension_hook(binding_id: str) -> bool:
    return binding_id.startswith(_PREFIX)


class HandlerSource(Protocol):
    """What the hooks need of the extension host."""

    @property
    def active(self) -> bool: ...

    async def start_session(self, session_id: str) -> None: ...

    def adopt(self, session_id: str, root_session_id: str) -> None: ...

    def handlers(
        self, session_id: str, event: str
    ) -> Iterator[tuple[Running, Callable[..., Any]]]: ...

    async def handle(
        self, running: Running, handler: Callable[..., Any], event: Any
    ) -> Any: ...

    async def ask[T](
        self, running: Running, handler: Callable[..., Any], event: Any, *kinds: type[T]
    ) -> T | None: ...


class ExtensionHooks:
    def __init__(self, host: HandlerSource) -> None:
        self._host = host

    # The events, for any runtime.

    async def steered_input(self, session_id: str, text: str) -> str:
        """What goes to the running turn for ``text``, which the user typed.

        Raises ``SteeredInputRefusedError`` with the reason of an extension's
        :class:`Block`.
        """
        from mistralai_vibe_local_harness.vibe import SteeredInputRefusedError

        answer = await self._input(session_id, InputEvent(text, joins_turn=True))
        if isinstance(answer, Block):
            raise SteeredInputRefusedError(answer.reason)
        return text if answer is None else answer.text

    async def _input(
        self, session_id: str, event: InputEvent
    ) -> ReplaceText | Block | None:
        """Each handler sees what those before it made of the message."""
        replaced: ReplaceText | None = None
        for running, handler in self._host.handlers(session_id, "input"):
            answer = await self._host.ask(running, handler, event, ReplaceText, Block)
            if isinstance(answer, Block):
                return answer
            if isinstance(answer, ReplaceText):
                replaced = answer
                event = replace(event, text=answer.text)
        return replaced

    async def check_call(
        self, session_id: str, name: str, call_id: str, arguments: dict[str, Any]
    ) -> dict[str, Any] | Block:
        """The arguments the tool gets, or why it may not run."""
        try:
            for running, handler in self._host.handlers(session_id, "tool_call"):
                event = ToolCallEvent(name, call_id, arguments)
                answer = await self._host.handle(running, handler, event)
                check(running.api, answer, ReplaceArguments, Block)
                if isinstance(answer, Block):
                    return answer
                if isinstance(answer, ReplaceArguments):
                    arguments = dict(answer.arguments)
        # Also when the session is not open any more, which leaves nobody to ask.
        except (*FAULTS, RuntimeError) as error:
            return Block(f"Refused, because its check failed. {error}")
        return arguments

    async def _change_result(
        self, session_id: str, name: str, call: Any, result: Any, text_block: type[Any]
    ) -> Any:
        """``result`` as the model gets it. ``text_block`` is the runtime's type."""
        from mistralai.vibe.harness._tool_result_text import structured_content_text

        for running, handler in self._host.handlers(session_id, "tool_result"):
            text = _text(result.content, text_block)
            # What the model reads of a result that has no content.
            if not text and result.structured_content is not None:
                text = structured_content_text(result.structured_content)
            # Only a failed one has it.
            failure = getattr(result, "error", None)
            if failure is not None and not text:
                text = failure.message
            event = ToolResultEvent(
                name=name,
                call_id=call.call_id,
                arguments=dict(call.call.arguments),
                text=text,
                failed=failure is not None,
            )
            answer = await self._host.ask(running, handler, event, ReplaceText)
            if answer is None:
                continue
            # Not only the text: a program of the model reads the structured part,
            # and a failure is told by its message.
            update: dict[str, object] = {
                "content": _with_text(result.content, answer.text, text_block),
                "structured_content": None,
            }
            if failure is not None:
                update["error"] = failure.model_copy(
                    update={"message": answer.text, "details": None}
                )
            result = result.model_copy(update=update)
        return result

    async def _end_turn(self, session_id: str, text: str) -> None:
        for running, handler in self._host.handlers(session_id, "turn_end"):
            await self._host.ask(running, handler, TurnEndEvent(text))

    # The local Runtime.

    def bindings(self, order: int) -> list[RustHarnessHookBinding]:
        """For both runtimes: the target runtime's definitions are made of them."""
        from mistralai_vibe_local_harness.protocol import (
            RustAlwaysHookSelector,
            RustHarnessHookBinding,
        )

        if not self._host.active:
            return []
        return [
            RustHarnessHookBinding.model_validate({
                "id": f"{_PREFIX}{event}",
                "point": point,
                "order": order + index,
                "selector": RustAlwaysHookSelector(),
            })
            for index, (event, point) in enumerate(_HOOK_POINTS.items())
        ]

    def handlers(self) -> HookHandlers:
        """The Runtime's hook bodies, by the IDs of :meth:`bindings`."""
        from mistralai_vibe_local_harness.vibe import (
            AcceptOrRetryPostAgentHandler,
            HookHandlers,
        )

        if not self._host.active:
            return HookHandlers()
        return HookHandlers(
            pre_agent_turn={EXTENSION_INPUT_BINDING_ID: self._on_input},
            pre_tool_call={f"{_PREFIX}tool_call": self._on_tool_call},
            post_tool_call={f"{_PREFIX}tool_result": self._on_tool_result},
            # It never replaces the reply, which may therefore stream.
            post_agent_turn={
                f"{_PREFIX}turn_end": AcceptOrRetryPostAgentHandler(self._on_turn_end)
            },
            steered_input=self.steered_input,
        )

    async def _on_input(
        self, hook_input: RustPreAgentTurnHookInput, hook: HookContext
    ) -> RustPreAgentTurnHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreAgentTurnContinue,
            RustPreAgentTurnHookResult,
            RustTextContentBlock as TextBlock,
        )

        # Every extension, also one that listens to nothing else: it may have work of
        # an earlier process to go on with.
        await self._host.start_session(hook.session_id)
        content = list(hook_input.user_content)
        # A Turn that starts on context has no message of the user's.
        if hook_input.input_kind == "user":
            event = InputEvent(_text(content, TextBlock))
            answer = await self._input(hook.session_id, event)
            if isinstance(answer, Block):
                reason = TextBlock(text=answer.reason)
                return RustPreAgentTurnHookResult(output=RustHookSkip(reason=[reason]))
            if answer is not None:
                content = _with_text(content, answer.text, TextBlock)
        return RustPreAgentTurnHookResult(
            output=RustPreAgentTurnContinue(user_content=content)
        )

    async def _on_tool_call(
        self, hook_input: RustPreToolCallHookInput, hook: HookContext
    ) -> RustPreToolCallHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustHookSkip,
            RustPreToolCallContinue,
            RustPreToolCallHookResult,
            RustTextContentBlock,
        )

        call = hook_input.tool_call
        arguments = dict(call.call.arguments)
        answer = await self.check_call(
            hook.session_id, _local_name(call.call), call.call_id, arguments
        )
        if isinstance(answer, Block):
            reason = RustTextContentBlock(text=answer.reason)
            return RustPreToolCallHookResult(output=RustHookSkip(reason=[reason]))
        return RustPreToolCallHookResult(
            output=RustPreToolCallContinue(effective_arguments=answer)
        )

    async def _on_tool_result(
        self, hook_input: RustPostToolCallHookInput, hook: HookContext
    ) -> RustPostToolCallHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustPostToolCallHookResult,
            RustPostToolCallOutput,
            RustTextContentBlock,
        )

        call = hook_input.tool_call
        result = await self._change_result(
            hook.session_id,
            _local_name(call.call),
            call,
            hook_input.tool_result,
            RustTextContentBlock,
        )
        return RustPostToolCallHookResult(
            output=RustPostToolCallOutput(tool_result=result)
        )

    async def _on_turn_end(
        self, hook_input: RustCompletionHookInput, hook: HookContext
    ) -> RustPostAgentTurnHookResult:
        from mistralai_vibe_local_harness.protocol import (
            RustAcceptCandidate,
            RustCompletionHookAccept,
            RustPostAgentTurnHookResult,
            RustTextContentBlock,
        )

        text = _text(hook_input.candidate.message.content, RustTextContentBlock)
        await self._end_turn(hook.session_id, text)
        return RustPostAgentTurnHookResult(
            output=RustCompletionHookAccept(acceptance=RustAcceptCandidate())
        )

    # The target runtime.

    async def gate_app_call(
        self, session_id: str, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Check a call that an MCP App makes, outside of any turn."""
        from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied

        call_id = f"mcp-app-{secrets.token_hex(8)}"
        answer = await self.check_call(session_id, name, call_id, arguments)
        if isinstance(answer, Block):
            raise MCPAppToolDenied(answer.reason)
        return answer

    async def on_target(
        self, invocation: Any, session_id: str, root_session_id: str
    ) -> Any:
        """Answer one hook call of the target runtime for a session or subagent."""
        if session_id != root_session_id:
            self._host.adopt(session_id, root_session_id)
        from mistralai.vibe.harness.core.protocol import TextContentBlock as TextBlock
        from mistralai.vibe.harness.runtime import capabilities as caps

        from vibe.app_server._target_hooks import (
            qualified_target_tool_name as name_of,
            typed_target_text,
            with_target_prompt,
        )

        match invocation:
            case caps.PreAgentTurnHookInvocation():
                await self._host.start_session(session_id)
                content = list(invocation.user_content)
                typed = typed_target_text(content)
                if str(invocation.input_kind) == "user" and typed is not None:
                    answer = await self._input(session_id, InputEvent(typed))
                    if isinstance(answer, Block):
                        reason = TextBlock(text=answer.reason)
                        return caps.PreAgentTurnHookSkip(reason=[reason])
                    if answer is not None:
                        content = with_target_prompt(content, answer.text)
                return caps.PreAgentTurnHookContinue(user_content=content)
            case caps.PreToolCallHookInvocation(tool_call=call):
                arguments = dict(call.call.arguments)
                answer = await self.check_call(
                    session_id, name_of(call.call), call.call_id, arguments
                )
                if isinstance(answer, Block):
                    reason = TextBlock(text=answer.reason)
                    return caps.PreToolCallHookSkip(reason=[reason])
                return caps.PreToolCallHookContinue(effective_arguments=answer)
            case caps.PostToolCallHookInvocation(tool_call=call, tool_result=result):
                result = await self._change_result(
                    session_id, name_of(call.call), call, result, TextBlock
                )
                return caps.PostToolCallHookContinue(tool_result=result)
            case caps.PostAgentTurnHookInvocation(candidate=candidate):
                text = _text(candidate.message.content, TextBlock)
                await self._end_turn(session_id, text)
                return caps.PostAgentTurnHookAccept()
            case _:
                raise TypeError(f"no event for {type(invocation).__name__}")


def _local_name(call: Any) -> str:
    from mistralai_vibe_local_harness.vibe._hook_matcher import qualified_tool_name

    return qualified_tool_name(call)


def _text(content: Iterable[Any], text_block: type[Any]) -> str:
    return "\n".join(block.text for block in content if isinstance(block, text_block))


def _with_text(content: Sequence[Any], text: str, text_block: type[Any]) -> list[Any]:
    """``content`` with ``text`` for all its text; images and files stay."""
    others = [block for block in content if not isinstance(block, text_block)]
    return [text_block(text=text), *others]


__all__ = ["EXTENSION_INPUT_BINDING_ID", "ExtensionHooks", "is_extension_hook"]
