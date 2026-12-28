"""A Python extension, seen through `vibe -p` processes driven against the mock
model server.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.e2e.agent_loop_characterization.support import (
    assistant_text_chunks,
    single_tool_call_chunks,
)
from tests.e2e.common import run_vibe_headless, write_e2e_config
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer

pytestmark = [pytest.mark.timeout(180), pytest.mark.usefixtures("setup_e2e_env")]

_EXTENSION = """
from vibe.extensions import (
    Block, EditMessages, ReplaceText, Tool, ToolError,
)

def extension(vibe):
    def log(session, text):
        with open(session.cwd / "events.txt", "a") as file:
            file.write(text + "\\n")

    @vibe.on("session_start")
    def start(event, session):
        log(session, f"start with {len(session.entries.entries())} entries")

    @vibe.on("input")
    async def on_input(event, session):
        return ReplaceText(event.text.replace("colour", "color"))

    @vibe.on("tool_call")
    def guard(event, session):
        if "secret" in str(event.arguments):
            return Block("That file is off limits.")

    @vibe.on("tool_result")
    def redact(event, session):
        return ReplaceText(event.text.replace("hunter2", "[redacted]"))

    @vibe.on("context")
    def context(event, session):
        if any(e.data["kind"] == "counted" for e in session.entries.entries()):
            last = len(event.messages) - 1
            return EditMessages([{"type": "append", "index": 0, "text": "<counted>"}])

    @vibe.on("turn_end")
    def end(event, session):
        log(session, f"turn ended: {event.text}")

    @vibe.on("session_end")
    def close(event, session):
        log(session, "closed")

    def count(call, session):
        if "word" not in call.arguments:
            raise ToolError("Give me a word.")
        session.entries.append({"kind": "counted"}, call_id=call.call_id)
        return str(len(call.arguments["word"]))

    schema = {"type": "object", "properties": {"word": {"type": "string"}}}
    vibe.register_tool(Tool("count", "Counts letters.", schema, count))
"""


def _model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    calls = [
        ("read_file", {"path": "notes.txt"}),
        ("read_file", {"path": "secret.txt"}),
        ("demo__count", {}),
        ("demo__count", {"word": "four"}),
    ]
    if request_index < len(calls):
        name, arguments = calls[request_index]
        return single_tool_call_chunks(
            call_id=f"call_{request_index}", tool_name=name, arguments=arguments
        )
    return assistant_text_chunks("All done.")


def _long_context_model(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if request_index:
        return assistant_text_chunks("All done.")
    chunks = single_tool_call_chunks(
        call_id="call", tool_name="read_file", arguments={"path": "notes.txt"}
    )
    # Past any threshold, so that Vibe wants to compact before the next request.
    chunks[-1]["usage"] = {"prompt_tokens": 5_000_000, "completion_tokens": 4}
    return chunks


def _texts(payload: ChatCompletionsRequestPayload, role: str) -> list[str]:
    return [
        str(message.get("content", ""))
        for message in payload.get("messages", [])
        if message.get("role") == role
    ]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("target", [False, True])
@pytest.mark.parametrize("streaming_mock_server", [_model], indirect=True)
def test_an_extension_takes_part_in_a_run_and_keeps_its_state(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path, target: bool
) -> None:
    """*Prepare*: An extension with a handler for every event and a tool, and a
    broken one beside it.
    *Do*: Run `vibe -p`, then continue the session in a new process.
    *Assert*: Each answer took effect, and the entry the tool saved is there
    in the new process. The target runtime has all but the context edits.
    """
    vibe_home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(vibe_home, streaming_mock_server.api_base)
    if target:
        config = vibe_home / "config.toml"
        config.write_text("experimental_target_runtime = true\n" + config.read_text())
    folder = vibe_home / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_EXTENSION)
    (folder / "broken.py").write_text("import a_module_that_is_not_there\n")
    (e2e_workdir / "notes.txt").write_text("the password is hunter2\n")
    (e2e_workdir / "secret.txt").write_text("do not read\n")

    first = run_vibe_headless(e2e_workdir, ["-p", "which colour?", "--auto-approve"])
    second = run_vibe_headless(
        e2e_workdir, ["-p", "and now?", "--auto-approve", "--continue"]
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    requests = streaming_mock_server.requests
    assert "which color?" in "\n".join(_texts(requests[0], "user"))
    read, blocked, refused, counted = _texts(requests[4], "tool")
    assert "[redacted]" in read and "hunter2" not in read
    assert "That file is off limits." in blocked
    assert "Give me a word." in refused
    assert "4" in counted
    if not target:
        assert "<counted>" not in _texts(requests[3], "system")[0]
        assert _texts(requests[4], "system")[0].endswith("<counted>")
        assert _texts(requests[5], "system")[0].endswith("<counted>")
    assert (e2e_workdir / "events.txt").read_text().splitlines() == [
        "start with 0 entries",
        "turn ended: All done.",
        "closed",
        "start with 0 entries",
        "turn ended: All done.",
        "closed",
    ]


@pytest.mark.parametrize("hold", [True, False])
@pytest.mark.parametrize("streaming_mock_server", [_long_context_model], indirect=True)
def test_an_extension_that_manages_the_context_holds_off_compaction(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path, hold: bool
) -> None:
    vibe_home = Path(os.environ["VIBE_HOME"])
    write_e2e_config(vibe_home, streaming_mock_server.api_base)
    folder = vibe_home / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(
        "from vibe.extensions import EditMessages\n"
        "def extension(vibe):\n"
        "    @vibe.on('context')\n"
        "    def context(event, session):\n"
        "        with open(session.cwd / 'purposes.txt', 'a') as file:\n"
        "            file.write(event.purpose + '\\n')\n"
        f"        return EditMessages([], hold_compaction={hold})\n"
    )
    (e2e_workdir / "notes.txt").write_text("a note\n")

    done = run_vibe_headless(e2e_workdir, ["-p", "read the note", "--auto-approve"])

    purposes = (e2e_workdir / "purposes.txt").read_text().splitlines()
    if hold:
        assert done.returncode == 0, done.stderr
        assert purposes == ["agent", "agent"]
    else:
        # Vibe wanted to compact. That it cannot, with a size this far off, does not
        # matter here.
        assert purposes == ["agent"]
        assert "compaction summary" in done.stderr


_ASKS = """
import asyncio
from vibe.extensions import ModelError, Tool

def extension(vibe):
    async def ask(call, session):
        seen = []
        reply = await session.complete(
            "Is it right?", model="other", system="Be brief.", on_text=seen.append
        )
        try:
            await session.complete("Hello?", model="gone")
        except ModelError as error:
            told = str(error)
        models = sorted(model.alias for model in session.models)
        return f"{reply.text}|{reply.output_tokens}|{seen[-1]}|{told}|{models}"

    def ask_from_thread(call, session):
        return "thread: " + session.complete("And this?", model="other").result().text

    schema = {"type": "object", "properties": {}}
    vibe.register_tool(Tool("ask", "Asks.", schema, ask))
    vibe.register_tool(Tool("ask_from_thread", "Asks.", schema, ask_from_thread))
"""


def _two_models(
    request_index: int, payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    if payload.get("model") == "other-model":
        return assistant_text_chunks("Looks right.")
    results = sum(m.get("role") == "tool" for m in payload.get("messages", []))
    if results < 2:
        return single_tool_call_chunks(
            call_id=f"call_{results}",
            tool_name=("demo__ask", "demo__ask_from_thread")[results],
            arguments={},
        )
    return assistant_text_chunks("All done.")


@pytest.mark.parametrize("target", [False, True])
@pytest.mark.parametrize("streaming_mock_server", [_two_models], indirect=True)
def test_an_extension_asks_a_model_of_another_provider(
    streaming_mock_server: StreamingMockServer, e2e_workdir: Path, target: bool
) -> None:
    """*Prepare*: A session on one provider, and a second provider with a model.
    *Do*: Let two tools ask that model, one async and one on a thread.
    *Assert*: It got the question alone, and the tools its answer.
    """
    vibe_home = Path(os.environ["VIBE_HOME"])
    settings = ["experimental_target_runtime = true"] if target else []
    write_e2e_config(vibe_home, streaming_mock_server.api_base, settings=settings)
    with (vibe_home / "config.toml").open("a") as config:
        config.write(
            f"""
[[providers]]
name = "second"
api_base = "{streaming_mock_server.api_base}"
api_key_env_var = "MISTRAL_API_KEY"
backend = "generic"

[[models]]
name = "other-model"
provider = "second"
alias = "other"
"""
        )
    folder = vibe_home / "extensions"
    folder.mkdir()
    (folder / "demo.py").write_text(_ASKS)

    done = run_vibe_headless(e2e_workdir, ["-p", "ask around", "--auto-approve"])

    assert done.returncode == 0, done.stderr
    asked = [
        request
        for request in streaming_mock_server.requests
        if request.get("model") == "other-model"
    ]
    # The target runtime puts a heading of its own above it.
    [system] = _texts(asked[0], "system")
    assert system.endswith("Be brief.")
    assert "Is it right?" in _texts(asked[0], "user")[0]
    assert len(asked[0].get("messages", [])) == 2 and not asked[0].get("tools")
    awaited, threaded = _texts(streaming_mock_server.requests[-1], "tool")
    assert "Looks right.|4|Looks right.|there is no model 'gone'|" in awaited
    assert "'mock-model'" in awaited and "'other'" in awaited
    assert "thread: Looks right." in threaded
