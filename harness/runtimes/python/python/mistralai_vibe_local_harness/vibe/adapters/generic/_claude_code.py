"""Claude through the user's own Claude Code, for a Claude subscription.

Anthropic lets a subscription be used through the official Claude Code program,
not through a sign-in of another program. So each model call starts the installed
``claude`` in its non-interactive mode, and Claude Code signs the request with the
login it keeps itself. Vibe never reads that login.

Claude Code is made for running its own agent loop, and here Vibe runs it. Three
things keep the two apart:

* Claude Code gets the conversation and the tool names, but its tools refuse to
  run (``_claude_code_mcp.py``).
* Its requests go through a server on this computer (``_Relay``), which lets one
  through per call. Claude Code would otherwise ask the model again after a tool
  call.
* The relay puts Vibe's messages back in the request, because Claude Code adds
  reminders to them and drops the thinking it cannot match to its model.

The answer is the provider's own stream, so everything after this module, from
parsing to retries, is what an API key gets too.

The program names itself (``CLAUDE_CODE_ENTRYPOINT``) as Vibe. It must stay so:
Anthropic decides by it how to count the request.

Ported from https://github.com/earendil-works/pi-claude-code (MIT, Copyright (c)
2026 Armin Ronacher). Not ported: keeping a process for the next call. It only
helps after an answer without a tool call, and a start costs under a second.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sys
import tempfile
from typing import Any, Protocol
from uuid import uuid4

import httpx2

from mistralai_vibe_local_harness.vibe.adapters.generic._anthropic import (
    PREFIX_KEY,
    AnthropicAdapter,
    drop_stale_thinking,
)
from mistralai_vibe_local_harness.vibe.adapters.generic._model import (
    REASONING_BLOCK_TYPES,
)
from mistralai_vibe_local_harness.vibe.completion_profile import binds_thinking_blocks

logger = logging.getLogger(__name__)

COMMAND_ENV = "VIBE_CLAUDE_CODE_COMMAND"
ALLOW_USAGE_CREDITS_ENV = "VIBE_CLAUDE_CODE_ALLOW_USAGE_CREDITS"
ENTRYPOINT = "vibe-agent"

INSTALL_HINT = (
    "Claude Code is not installed. Install it with `npm install -g "
    f"@anthropic-ai/claude-code`, or set {COMMAND_ENV} to the program."
)
LOGIN_HINT = (
    "Claude Code is not signed in. Run `claude auth login` in a terminal, "
    "then try again."
)

_TOOL_PREFIX = "mcp__vibe__"
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,50}")
_CACHE_MARK = {"type": "ephemeral", "ttl": "1h"}
# How long Claude Code may take to start, or to take one message of the history.
_STEP_TIMEOUT_S = 60.0
# The last events come right after the answer; a missing one must not hold it up.
_LAST_EVENTS_TIMEOUT_S = 5.0
_OUTPUT_LINE_LIMIT = 64 * 1024 * 1024
_ERROR_TAIL = 500

# Settings that would send the request to another place or charge another account.
_CONFLICTING_VARIABLES = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_FOUNDRY_API_KEY",
)
_CONFLICTING_FLAGS = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)
# Not inherited: the key would replace the subscription, and the others describe a
# Claude Code that Vibe itself runs in.
_DROPPED_VARIABLES = ("ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_EXTRA_BODY")

_LOOPBACK = ("127.0.0.1", "localhost")

_COMMON_VARIABLES = {
    "CLAUDE_CODE_ENTRYPOINT": ENTRYPOINT,
    "ENABLE_TOOL_SEARCH": "false",
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_FEEDBACK_COMMAND": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL": "1",
    "CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_MAX_RETRIES": "0",
    "CLAUDE_CODE_TOTAL_TOKENS_REMINDER": "off",
    "DISABLE_AUTO_COMPACT": "1",
    "DISABLE_COMPACT": "1",
}
_COMMON_ARGUMENTS = (
    "-p",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--tools",
    "",
    "--setting-sources",
    "",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--permission-mode",
    "dontAsk",
    "--no-session-persistence",
)

_REQUEST_HEADERS_LEFT_OUT = frozenset({
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "proxy-authorization",
    "proxy-connection",
    "accept-encoding",
})
_RESPONSE_HEADERS_LEFT_OUT = frozenset({
    "connection",
    "content-encoding",
    "content-length",
    "transfer-encoding",
})


class ClaudeCodeAdapter(AnthropicAdapter):
    # Claude Code chooses the betas of its request, and this one is not there.
    BINDS_THINKING_BLOCKS = False

    def _settle_thinking(self, payload: dict[str, Any], model_name: str) -> str | None:
        # Only the relay knows what is sent before a thinking block (``restored``).
        return None


class ClaudeCodeError(RuntimeError):
    """Claude Code could not make the request; the same call fails again."""


class StreamingHttpClient(Protocol):
    def stream(
        self, method: str, url: str, *, content: bytes, headers: dict[str, str]
    ) -> AbstractAsyncContextManager[httpx2.Response]: ...


def claude_code_program(environ: Mapping[str, str]) -> str:
    command = environ.get(COMMAND_ENV) or "claude"
    program = shutil.which(command, path=environ.get("PATH"))
    if program is None:
        raise ClaudeCodeError(INSTALL_HINT)
    return program


def claude_code_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment of a Claude Code that uses the login it keeps itself."""
    conflicts = [name for name in _CONFLICTING_VARIABLES if environ.get(name)]
    conflicts += [name for name in _CONFLICTING_FLAGS if _is_on(environ.get(name))]
    if conflicts:
        raise ClaudeCodeError(
            "The Claude subscription cannot be used while these variables are "
            f"set, because they send requests elsewhere: {', '.join(conflicts)}"
        )
    kept = {
        name: value for name, value in environ.items() if name not in _DROPPED_VARIABLES
    }
    return {**kept, **_COMMON_VARIABLES}


def _reaching_loopback(environ: Mapping[str, str]) -> dict[str, str]:
    """``NO_PROXY`` for the relay: a proxy would get the login and the conversation.

    Programs differ in which spelling they read first, so both say the same.
    """
    names = ("NO_PROXY", "no_proxy")
    given = [
        host.strip()
        for name in names
        for host in environ.get(name, "").split(",")
        if host.strip()
    ]
    if "*" in given:
        # Some programs know it only when it stands alone.
        return dict.fromkeys(names, "*")
    return dict.fromkeys(names, ",".join(dict.fromkeys([*given, *_LOOPBACK])))


def claude_code_arguments() -> tuple[str, ...]:
    return _COMMON_ARGUMENTS


def stop_claude_code(process: asyncio.subprocess.Process) -> None:
    """End Claude Code and the tool server it started."""
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError, PermissionError):
        if sys.platform == "win32":
            process.kill()
        else:
            # It leads its own group (``start_new_session``).
            os.killpg(process.pid, signal.SIGKILL)


def _is_on(value: str | None) -> bool:
    return (value or "").strip().lower() not in {"", "0", "false", "no", "off"}


class ClaudeCodeClient:
    """Sends an Anthropic request through Claude Code instead of directly."""

    def __init__(
        self, http: StreamingHttpClient, *, cwd: Path, environ: Mapping[str, str]
    ) -> None:
        self._http = http
        self._cwd = cwd
        self._environ = environ

    @asynccontextmanager
    async def stream(
        self, method: str, url: str, *, content: bytes, headers: dict[str, str]
    ) -> AsyncIterator[httpx2.Response]:
        # The headers hold no credential: Claude Code makes its own.
        del headers
        call = _Call(json.loads(content))
        with tempfile.TemporaryDirectory(prefix="vibe-claude-code-") as folder:
            async with _Relay(self._http, url, call) as relay:
                worker = await self._start(call, Path(folder), relay.base_url)
                feeding = asyncio.create_task(worker.feed(call.frames))
                try:
                    response = await _first_answer(relay, worker, feeding)
                    response.request = httpx2.Request(method, url)
                    yield response
                    if response.is_success:
                        await worker.refuse_usage_credits(self._environ)
                finally:
                    feeding.cancel()
                    stop_claude_code(worker.process)
                    await asyncio.gather(feeding, return_exceptions=True)
                    await worker.closed()

    async def _start(self, call: _Call, folder: Path, base_url: str) -> _Worker:
        environ = claude_code_environment(self._environ)
        environ |= _reaching_loopback(environ)
        environ |= {
            "ANTHROPIC_BASE_URL": base_url,
            # The request carries nothing but the conversation.
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(call.body["max_tokens"]),
        }
        tools = folder / "tools.json"
        tools.write_text(json.dumps(call.tool_list), encoding="utf-8")
        system = folder / "system.md"
        system.write_text(call.system, encoding="utf-8")
        settings = folder / "settings.json"
        settings.write_text(
            json.dumps({"env": {"CLAUDE_CODE_EXTRA_BODY": json.dumps(call.extra)}}),
            encoding="utf-8",
        )
        script = str(Path(__file__).with_name("_claude_code_mcp.py"))
        server = {"command": sys.executable, "args": ["-I", script, str(tools)]}
        process = await asyncio.create_subprocess_exec(
            claude_code_program(self._environ),
            *_COMMON_ARGUMENTS,
            "--model",
            call.body["model"],
            "--max-turns",
            "1",
            "--system-prompt-file",
            str(system),
            "--settings",
            str(settings),
            "--mcp-config",
            json.dumps({"mcpServers": {"vibe": server}}),
            env=environ,
            # Claude Code tells the model where it runs.
            cwd=self._cwd if self._cwd.is_dir() else folder,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_OUTPUT_LINE_LIMIT,
            start_new_session=sys.platform != "win32",
        )
        return _Worker(process)


async def _first_answer(
    relay: _Relay, worker: _Worker, feeding: asyncio.Task[None]
) -> httpx2.Response:
    """The provider's answer, or the reason Claude Code never asked for one."""
    ended = asyncio.create_task(worker.ended.wait())
    waiting: set[asyncio.Future[Any]] = {relay.response, ended, feeding}
    try:
        while not relay.response.done():
            done, waiting = await asyncio.wait(
                waiting, return_when=asyncio.FIRST_COMPLETED
            )
            if relay.asked:
                # From here on the provider's answer says what went wrong.
                continue
            if feeding in done:
                feeding.result()
            if ended in done:
                raise ClaudeCodeError(worker.failure())
        return relay.response.result()
    finally:
        ended.cancel()


class _Worker:
    """One running Claude Code: takes the conversation and reports how it went."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.ended = asyncio.Event()
        self._results: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._rate_limit: dict[str, Any] = {}
        self._said = ""
        self._stderr = b""
        self._final_id: str | None = None
        self._finished = asyncio.Event()
        self._readers = (
            asyncio.create_task(self._read_events()),
            asyncio.create_task(self._read_stderr()),
        )

    async def feed(self, frames: list[dict[str, Any]]) -> None:
        """Give Claude Code the conversation; the last message starts the request.

        Each earlier message is confirmed before the next: sent together, Claude
        Code would take them as one new prompt.
        """
        stdin = self.process.stdin
        assert stdin is not None
        for index, frame in enumerate(frames):
            identifier = str(uuid4())
            asks = index == len(frames) - 1
            if asks:
                self._final_id = identifier
            line = json.dumps({**frame, "uuid": identifier}) + "\n"
            try:
                stdin.write(line.encode())
                await stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                await self._gone()
            if frame["type"] == "user" and not asks:
                await self._confirmed()

    async def _confirmed(self) -> None:
        taken = asyncio.create_task(self._results.get())
        ended = asyncio.create_task(self.ended.wait())
        try:
            await asyncio.wait(
                {taken, ended},
                timeout=_STEP_TIMEOUT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if taken.done():
                result = taken.result()
                if result.get("is_error") or result.get("num_turns") != 0:
                    raise ClaudeCodeError("Claude Code refused the conversation.")
                return
            if ended.done():
                raise ClaudeCodeError(self.failure())
            raise ClaudeCodeError("Claude Code did not take the conversation in time.")
        finally:
            taken.cancel()
            ended.cancel()

    async def _gone(self) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self.ended.wait(), _LAST_EVENTS_TIMEOUT_S)
        raise ClaudeCodeError(self.failure())

    def failure(self) -> str:
        said = self._said or self._stderr.decode(errors="replace").strip()
        if "/login" in said or "Not logged in" in said:
            return LOGIN_HINT
        detail = f": {said[-_ERROR_TAIL:]}" if said else "."
        return f"Claude Code stopped before it asked the model{detail}"

    async def refuse_usage_credits(self, environ: Mapping[str, str]) -> None:
        """Fail an answer that was charged on top of the plan.

        The answer is already paid for, but the agent loop would go on and spend
        more, and nothing else would tell the user.
        """
        with suppress(TimeoutError):
            await asyncio.wait_for(self._finished.wait(), _LAST_EVENTS_TIMEOUT_S)
        if self._rate_limit.get("isUsingOverage") is not True:
            return
        if _is_on(environ.get(ALLOW_USAGE_CREDITS_ENV)):
            return
        raise ClaudeCodeError(
            "This answer was charged to Claude usage credits, not to your plan. "
            "Vibe stopped so that no more is charged. Turn usage credits off at "
            "claude.ai/settings/usage, or set "
            f"{ALLOW_USAGE_CREDITS_ENV}=1 to allow them."
        )

    async def closed(self) -> None:
        await self.process.wait()
        for reader in self._readers:
            reader.cancel()
        await asyncio.gather(*self._readers, return_exceptions=True)

    async def _read_events(self) -> None:
        assert self.process.stdout is not None
        try:
            async for line in self.process.stdout:
                with suppress(json.JSONDecodeError):
                    self._take(json.loads(line))
        except ValueError:
            logger.warning("Claude Code sent a line that is too long to read")
        finally:
            with suppress(TimeoutError):
                # Its last words explain why it stopped.
                await asyncio.wait_for(asyncio.shield(self._readers[1]), 1)
            self.ended.set()
            self._finished.set()

    def _take(self, event: dict[str, Any]) -> None:
        match event.get("type"):
            case "rate_limit_event":
                self._rate_limit = event.get("rate_limit_info") or {}
            case "assistant":
                self._said = _text(event["message"].get("content"))
            case "result" if self._final_id is None:
                self._results.put_nowait(event)
            case "result":
                named = event.get("user_message_uuids")
                if named and self._final_id not in named:
                    self._results.put_nowait(event)
                    return
                if event.get("is_error") and isinstance(event.get("result"), str):
                    self._said = event["result"] or self._said
                self._finished.set()
                self.ended.set()

    async def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        while chunk := await self.process.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-65536:]


class _Call:
    """An Anthropic request in the shape Claude Code takes it."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.system = _text(body.get("system"))
        self._names: dict[str, str] = {}
        tools = [
            {**tool, "name": self._wire_name(tool["name"])}
            for tool in body.get("tools") or []
        ]
        self.tool_list = [
            {
                "name": tool["name"].removeprefix(_TOOL_PREFIX),
                "description": tool.get("description") or "",
                "inputSchema": _plain_schema(tool["input_schema"]),
            }
            for tool in tools
        ]
        self.messages = _merged([self._renamed(each) for each in body["messages"]])
        # What the thinking of the answer is bound to, once the request is known.
        self.prefix: str | None = None
        self.extra = self._extra([
            {**tool, "input_schema": _plain_schema(tool["input_schema"])}
            for tool in tools
        ])
        self.frames = [self._frame(message) for message in self.messages]
        for frame in self.frames[:-1]:
            if frame["type"] == "user":
                frame["shouldQuery"] = False
        if not self.frames or self.frames[-1]["type"] != "user":
            raise ClaudeCodeError("The conversation must end with a user message.")

    def _extra(self, tools: list[dict[str, Any]]) -> dict[str, Any]:
        """What Claude Code puts in its request as it is."""
        extra: dict[str, Any] = {
            name: self.body[name]
            for name in ("max_tokens", "output_config", "thinking", "tool_choice")
            if name in self.body
        }
        extra["tools"] = tools
        if extra.get("thinking", {"type": "disabled"})["type"] == "disabled":
            # Left out, Claude Code would choose its own thinking; and it asks to
            # keep earlier thinking, which the API refuses when thinking is off.
            extra["thinking"] = {"type": "disabled"}
            extra["context_management"] = {"edits": []}
        return extra

    def _wire_name(self, name: str) -> str:
        short = name
        if not _TOOL_NAME.fullmatch(name):
            digest = hashlib.sha256(name.encode()).hexdigest()[:8]
            short = f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)[:41]}_{digest}"
        wire = _TOOL_PREFIX + short
        self._names[wire] = name
        return wire

    def own_name(self, wire: str) -> str:
        return self._names.get(wire, wire)

    def _renamed(self, message: dict[str, Any]) -> dict[str, Any]:
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks = []
        for block in content:
            block = {key: value for key, value in block.items() if key != _MARK}
            if block["type"] == "tool_use":
                block["name"] = self._wire_name(block["name"])
            if block["type"] == "text" and not block["text"].strip():
                continue
            blocks.append(block)
        return {"role": message["role"], "content": blocks}

    def _frame(self, message: dict[str, Any]) -> dict[str, Any]:
        message = dict(message)
        if message["role"] == "assistant":
            message["model"] = self.body["model"]
            message["content"] = [
                {name: value for name, value in block.items() if name != PREFIX_KEY}
                for block in message["content"]
            ]
        else:
            message["content"] = [_no_command(block) for block in message["content"]]
        return {"type": message["role"], "message": message}

    def restored(self, sent: dict[str, Any]) -> dict[str, Any]:
        """Claude Code's request with Vibe's conversation in it.

        Claude Code's own system messages (the working folder, the date) go after
        the first message, where a new conversation has them. Left at the end,
        where a replay puts them, they would change place on each call and the
        prompt cache would never match.
        """
        theirs = sent["messages"]
        users = sum(message["role"] == "user" for message in theirs)
        expected = sum(message["role"] == "user" for message in self.messages)
        if users != expected:
            raise ClaudeCodeError(
                f"Claude Code sent {users} user messages of {expected}. Its version "
                "may be too new or too old for Vibe."
            )
        # Only the text: Claude Code also puts its own effort level there. As one: it
        # comes in one piece at first and in two later, and what stands before the
        # thinking of a reply must not change.
        notes = "\n\n".join(
            text
            for message in theirs
            if message["role"] == "system" and (text := _text(message["content"]))
        )
        messages = [
            {**message, "content": [dict(block) for block in message["content"]]}
            for message in self.messages
        ]
        if notes:
            note = {"type": "text", "text": notes}
            messages.insert(1, {"role": "system", "content": [note]})
        restored = {**sent, "messages": messages}
        if binds_thinking_blocks(sent["model"]):
            self.prefix = drop_stale_thinking(restored)
        else:
            for message in messages:
                for block in message["content"]:
                    block.pop(PREFIX_KEY, None)
        # Claude Code marks two places in the system prompt, and four are allowed.
        users = [each for each in restored["messages"] if each["role"] == "user"]
        for message in users[-2:]:
            message["content"][-1][_MARK] = dict(_CACHE_MARK)
        return restored


_MARK = "cache_control"
_EMPTY = {"type": "text", "text": "(empty)"}


def _merged(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages with user messages in a row as one, as Claude Code sends them.

    The results of tools go first in it, where the API wants them.
    """
    merged: list[dict[str, Any]] = []
    for message in messages:
        if merged and message["role"] == "user" == merged[-1]["role"]:
            merged[-1]["content"] += message["content"]
        else:
            merged.append(message)
    for message in merged:
        if message["role"] == "user":
            message["content"].sort(key=lambda block: block["type"] != "tool_result")
        message["content"] = message["content"] or [_EMPTY]
    return merged


def _no_command(block: dict[str, Any]) -> dict[str, Any]:
    """The block without the slash that makes Claude Code run its text as a command.

    The model gets the real text (``restored``). Only the slash changes: Claude Code
    marks its requests by letters of the first message, and the mark must fit it.
    """
    if block["type"] != "text":
        return block
    return {**block, "text": re.sub(r"^(\s*)/", r"\1.", block["text"])}


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


def _plain_schema(schema: Any) -> dict[str, Any]:
    """The schema without what Claude Code refuses at the top level."""
    plain = _without_null(schema)
    for name in ("oneOf", "allOf", "anyOf"):
        plain.pop(name, None)
    plain.setdefault("type", "object")
    if plain["type"] == "object" and not isinstance(plain.get("properties"), dict):
        plain["properties"] = {}
    return plain


def _without_null(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_without_null(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    plain = {name: _without_null(value) for name, value in schema.items()}
    kinds = plain.get("type")
    if isinstance(kinds, list) and "null" in kinds:
        kinds = [kind for kind in kinds if kind != "null"]
        plain["type"] = kinds[0] if len(kinds) == 1 else kinds
    branches = plain.get("anyOf")
    if isinstance(branches, list):
        real = [
            branch
            for branch in branches
            if not (isinstance(branch, dict) and branch.get("type") == "null")
        ]
        if len(real) == 1 and len(real) != len(branches) and isinstance(real[0], dict):
            del plain["anyOf"]
            plain |= real[0]
    return plain


class _Relay:
    """The address Claude Code sends its request to: one request, then no more."""

    def __init__(self, http: StreamingHttpClient, url: str, call: _Call) -> None:
        self._http = http
        self._url = url
        self._call = call
        # A secret path: any program of this computer can reach the port.
        self._path = f"/{secrets.token_urlsafe(32)}"
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.asked = False
        self.response: asyncio.Future[httpx2.Response] = (
            asyncio.get_running_loop().create_future()
        )

    @property
    def base_url(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}{self._path}"

    async def __aenter__(self) -> _Relay:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.response.done() and not self.response.cancelled():
            # Read, so that asyncio does not report it as forgotten.
            self.response.exception()

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._handle(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        request, *lines = head.split("\r\n")
        method, target, _ = request.split(" ", 2)
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (line.partition(":") for line in lines if line)
        }
        path, _, query = target.partition("?")
        if method != "POST" or path != f"{self._path}/v1/messages":
            writer.write(_plain_answer(404, b""))
            await writer.drain()
            return
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        if self.asked:
            error = {"type": "invalid_request_error", "message": "One request only"}
            writer.write(
                _plain_answer(
                    400, json.dumps({"type": "error", "error": error}).encode()
                )
            )
            await writer.drain()
            return
        self.asked = True
        try:
            await self._forward(writer, headers, body, query)
        except Exception as error:
            if self.response.done():
                raise
            self.response.set_exception(error)

    async def _forward(
        self,
        writer: asyncio.StreamWriter,
        headers: Mapping[str, str],
        body: bytes,
        query: str,
    ) -> None:
        restored = json.dumps(self._call.restored(json.loads(body))).encode()
        sent = {
            name: value
            for name, value in headers.items()
            if name not in _REQUEST_HEADERS_LEFT_OUT
        }
        sent["accept-encoding"] = "identity"
        url = f"{self._url}?{query}" if query else self._url
        async with self._http.stream(
            "POST", url, content=restored, headers=sent
        ) as upstream:
            answer = _Answer(self._call)
            kept = [
                (name, value)
                for name, value in upstream.headers.items()
                if name.lower() not in _RESPONSE_HEADERS_LEFT_OUT
            ]
            self.response.set_result(
                httpx2.Response(upstream.status_code, headers=kept, stream=answer)
            )
            lines = "".join(f"{name}: {value}\r\n" for name, value in kept)
            writer.write(
                f"HTTP/1.1 {upstream.status_code} Answer\r\n{lines}"
                "connection: close\r\n\r\n".encode("latin-1")
            )
            try:
                async for chunk in upstream.aiter_bytes():
                    answer.put(chunk)
                    if not writer.is_closing():
                        writer.write(chunk)
                answer.end()
            except Exception as error:
                answer.end(error)
            except BaseException:
                answer.end(httpx2.ReadError("The request was stopped."))
                raise
            with suppress(ConnectionError):
                await writer.drain()


def _plain_answer(status: int, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status} Answer\r\ncontent-type: application/json\r\n"
        f"content-length: {len(body)}\r\nconnection: close\r\n\r\n"
    ).encode() + body


class _Answer(httpx2.AsyncByteStream):
    """The provider's stream, with the tools under the names Vibe gave them.

    Its thinking also says what it is bound to, for Vibe to keep.
    """

    def __init__(self, call: _Call) -> None:
        self._call = call
        self._chunks: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()

    def put(self, chunk: bytes) -> None:
        self._chunks.put_nowait(chunk)

    def end(self, error: Exception | None = None) -> None:
        self._chunks.put_nowait(error)

    async def __aiter__(self) -> AsyncGenerator[bytes]:
        rest = b""
        while (chunk := await self._chunks.get()) is not None:
            if isinstance(chunk, Exception):
                raise chunk
            *lines, rest = (rest + chunk).split(b"\n")
            if lines:
                yield b"".join(self._line(line) + b"\n" for line in lines)
        if rest:
            yield rest

    def _line(self, line: bytes) -> bytes:
        if not line.startswith(b"data:") or b'"content_block_start"' not in line:
            return line
        try:
            event = json.loads(line.removeprefix(b"data:"))
        except json.JSONDecodeError:
            return line
        block = event.get("content_block") or {}
        if block.get("type") == "tool_use":
            block["name"] = self._call.own_name(block["name"])
        elif block.get("type") in REASONING_BLOCK_TYPES and self._call.prefix:
            block[PREFIX_KEY] = self._call.prefix
        else:
            return line
        return b"data: " + json.dumps(event).encode()


__all__ = [
    "INSTALL_HINT",
    "LOGIN_HINT",
    "ClaudeCodeAdapter",
    "ClaudeCodeClient",
    "ClaudeCodeError",
    "claude_code_arguments",
    "claude_code_environment",
    "claude_code_program",
    "stop_claude_code",
]
