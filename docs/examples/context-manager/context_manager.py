#!/usr/bin/env python3
"""A context manager for Vibe: the model compresses its own old work.

An example of a ``context_tool`` server (see README.md), on the standard
library alone. It offers three tools over MCP stdio:

- ``transform_context``: Vibe calls it before each model call. It labels the
  messages, sends summaries in place of compressed ranges, and reminds the model
  to compress when the context fills up.
- ``compress``: the model calls it with ranges of labels and a summary of each.
- ``search_compressed``: the model finds and reads what a summary left out.

Everything here is a pure function of the messages. The model's successful
``compress`` calls are in the messages, so replaying them rebuilds every block.
There is no file to keep in step with the session: a rewind that drops a
``compress`` call drops its block, a fork carries it, and a restart changes
nothing.

It also keeps the provider's prompt cache warm. What is sent for a message
depends only on the messages before it and on later ``compress`` calls, so the
start of the request changes when the model compresses and at no other time.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import json
import os
import re
import sys
from typing import Any

Message = dict[str, Any]

# Share of the model's window at which the model is asked to compress, and told to.
SOFT_SHARE = float(os.environ.get("CONTEXT_MANAGER_SOFT", "0.35"))
HARD_SHARE = float(os.environ.get("CONTEXT_MANAGER_HARD", "0.70"))
# Labelled messages between two reminders.
REMINDER_GAP = int(os.environ.get("CONTEXT_MANAGER_GAP", "10"))
# Tools whose output a block repeats word for word: a summary of instructions
# is not the instructions.
PROTECTED = frozenset(
    os.environ.get("CONTEXT_MANAGER_PROTECTED", "skill,todo").split(",")
)

DEFAULT_WINDOW = 128_000
CHARS_PER_TOKEN = 4
MAX_SESSIONS = 32
MAX_HITS = 8
SNIPPET = 240
PAGE = 8_000

STORED = "Stored block"
DUPLICATE = "[The same call was made again later; its result is there.]"


class Refused(Exception):
    """The model asked for something it can correct; the text tells it how."""


@dataclass
class Block:
    label: str
    start: int
    end: int
    topic: str
    summary: str


@dataclass
class State:
    """What the messages say about compression, up to some message."""

    blocks: list[Block] = field(default_factory=list)
    count: int = 0
    duplicates: set[int] = field(default_factory=set)
    reminders: dict[int, str] = field(default_factory=dict)


# --- reading the messages ----------------------------------------------------


def unit_ends(messages: list[Message]) -> list[int]:
    """For each message, where its unit ends: a tool call and its results are one."""
    ends = [0] * len(messages)
    end = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        ends[index] = end
        if messages[index]["role"] != "tool":
            end = index
    return ends


def label_places(messages: list[Message]) -> dict[int, int]:
    """Where each unit's label goes: unit start -> message that carries it.

    A unit is named by its first message. The model's own replies are never
    edited, so a tool call's label is on its last result, and a reply without a
    tool call has none: a range covers it from its neighbours.
    """
    ends = unit_ends(messages)
    places = {}
    for index, message in enumerate(messages):
        if message["role"] == "user":
            places[index] = index
        elif message["role"] == "assistant" and ends[index] - index > 1:
            places[index] = ends[index] - 1
    return places


def size(message: Message) -> int:
    calls = message.get("tool_calls")
    return len(message.get("text", "")) + (len(json.dumps(calls)) if calls else 0)


def compress_calls(messages: list[Message]) -> dict[int, list[dict[str, Any]]]:
    """The ranges of each successful compress call, by its result's index."""
    calls = {}
    asked: dict[str, Any] = {}
    for index, message in enumerate(messages):
        if message["role"] == "assistant":
            # Ids are only unique within a reply for some providers.
            asked = {call["id"]: call for call in message["tool_calls"]}
        elif message["role"] == "tool":
            call = asked.get(message["tool_call_id"])
            if (
                call is not None
                and call["name"].endswith("compress")
                and message["outcome"] == "success"
                and message["text"].startswith(STORED)
            ):
                calls[index] = call["arguments"]["ranges"]
    return calls


def replay(messages: list[Message], window: int) -> State:
    """The state after every compress call in ``messages``.

    One pass in order, deciding at each message from the ones before it only.
    That is what keeps an earlier decision, such as where a reminder is, the
    same in every later request.
    """
    state = State()
    calls = compress_calls(messages)
    places = set(label_places(messages).values())
    sent = 0
    since_reminder = REMINDER_GAP
    for index, message in enumerate(messages):
        sent += size(message)
        if index in calls:
            before = messages[: index + 1]
            for wanted in calls[index]:
                # Checked when the call was made; a range that no longer fits
                # is left alone instead of guessed at.
                try:
                    store(state, before, wanted)
                except Refused:
                    continue
            sent = sent_size(before, state)
            since_reminder = 0
        if index not in places:
            continue
        since_reminder += 1
        share = sent / CHARS_PER_TOKEN / window
        if share >= SOFT_SHARE and since_reminder > REMINDER_GAP:
            state.reminders[index] = reminder(share)
            since_reminder = 0
    return state


def reminder(share: float) -> str:
    if share >= HARD_SHARE:
        return (
            "[context manager: the context is nearly full. Finish the current "
            "step, then compress finished work before you do anything else.]"
        )
    return (
        "[context manager: the context is filling up. If earlier work is "
        "finished, compress it at the next good moment. Do not compress just to "
        "write a final answer.]"
    )


# --- compressing -------------------------------------------------------------


def resolve(label: str, state: State, places: dict[int, int]) -> tuple[int, int | None]:
    """The first message a label names, and where it ends if it is a block."""
    for block in state.blocks:
        if block.label == label:
            return block.start, block.end
    match = re.fullmatch(r"m(\d+)", label)
    if match is None or int(match[1]) not in places:
        raise Refused(f"There is no {label!r}. Copy labels from the messages.")
    return int(match[1]), None


def span(
    state: State, messages: list[Message], wanted: dict[str, Any]
) -> tuple[int, int]:
    """The messages a range covers, from its first to the one after its last."""
    places = label_places(messages)
    start, _ = resolve(wanted["start"], state, places)
    last, block_end = resolve(wanted["end"], state, places)
    end = block_end or unit_ends(messages)[last]
    if start >= end:
        raise Refused(f"{wanted['start']} comes after {wanted['end']}.")
    return start, end


def store(state: State, messages: list[Message], wanted: dict[str, Any]) -> Block:
    """Add the block ``wanted`` asks for, merging the blocks inside its range."""
    start, end = span(state, messages, wanted)
    kept = []
    for block in state.blocks:
        if block.end <= start or block.start >= end:
            kept.append(block)
        elif block.start < start or block.end > end:
            raise Refused(f"The range cuts through {block.label}. Include all of it.")
    state.count += 1
    made = Block(
        f"b{state.count}", start, end, wanted.get("topic", ""), wanted["summary"]
    )
    state.blocks = sorted([*kept, made], key=lambda block: block.start)
    # Compressing already changes the request from ``start`` on, so dropping
    # repeated results after it costs no further cache.
    state.duplicates |= repeated_results(messages, start)
    return made


def repeated_results(messages: list[Message], start: int) -> set[int]:
    """Results from ``start`` on that a later, identical call and result repeat."""
    latest: dict[str, int] = {}
    repeated = set()
    asked: dict[str, Any] = {}
    for index, message in enumerate(messages):
        if message["role"] == "assistant":
            asked = {call["id"]: call["arguments"] for call in message["tool_calls"]}
        elif message["role"] == "tool" and len(message["text"]) > len(DUPLICATE):
            key = json.dumps(
                [message["name"], asked.get(message["tool_call_id"]), message["text"]],
                sort_keys=True,
            )
            if latest.get(key, -1) >= start:
                repeated.add(latest[key])
            latest[key] = index
    return repeated


def check_request(
    messages: list[Message], state: State, wanted: dict[str, Any]
) -> None:
    """Refuse a new range a replay would accept but the model should not make."""
    if not wanted["summary"].strip():
        raise Refused("The summary is empty.")
    start, end = span(state, messages, wanted)
    newest = max(
        (
            index
            for index, message in enumerate(messages)
            if message["role"] == "user" and not message.get("context")
        ),
        default=-1,
    )
    if start <= newest < end:
        raise Refused(f"m{newest} is the user's current request. Leave it out.")
    if (start, end) in [(block.start, block.end) for block in state.blocks]:
        raise Refused("That is one block and nothing else. Leave it as it is.")
    before = sum(size(message) for message in messages[start:end])
    if len(wanted["summary"]) >= before:
        raise Refused("The summary is longer than what it replaces.")


# --- what is sent ------------------------------------------------------------


def block_text(block: Block, messages: list[Message]) -> str:
    title = f"[{block.label}: summary of earlier work"
    title += f", {block.topic}]" if block.topic else "]"
    kept = [
        f"[{message['name']} returned, word for word:]\n{message['text']}"
        for message in messages[block.start : block.end]
        if message["role"] == "tool" and message["name"] in PROTECTED
    ]
    return "\n\n".join([title, block.summary, *kept])


def edits_for(messages: list[Message], state: State) -> list[dict[str, Any]]:
    hidden = {
        index for block in state.blocks for index in range(block.start, block.end)
    }
    edits: list[dict[str, Any]] = [
        {
            "type": "replace",
            "start": block.start,
            "end": block.end,
            "text": block_text(block, messages),
        }
        for block in state.blocks
    ]
    tails: dict[int, list[str]] = {}
    for start, place in label_places(messages).items():
        tails.setdefault(place, []).append(f"[m{start}]")
    for place, text in state.reminders.items():
        tails.setdefault(place, []).append(text)
    for place, tail in tails.items():
        if place in hidden:
            continue
        text = "\n".join(tail)
        if place in state.duplicates:
            edits.append({
                "type": "set_tool_result",
                "index": place,
                "text": f"{DUPLICATE}\n{text}",
            })
        else:
            edits.append({"type": "append", "index": place, "text": text})
    # One of several results of a reply carries no label of its own.
    edits.extend(
        {"type": "set_tool_result", "index": index, "text": DUPLICATE}
        for index in sorted(state.duplicates - hidden - tails.keys())
    )
    return edits


def sent_size(messages: list[Message], state: State) -> int:
    total = sum(size(message) for message in messages)
    for block in state.blocks:
        total -= sum(size(message) for message in messages[block.start : block.end])
        total += len(block_text(block, messages))
    return total


# --- searching ---------------------------------------------------------------


def search(messages: list[Message], state: State, arguments: dict[str, Any]) -> str:
    hidden = [
        index for block in state.blocks for index in range(block.start, block.end)
    ]
    if (wanted := arguments.get("message")) is not None:
        if wanted not in hidden:
            raise Refused(f"Message {wanted} is not compressed.")
        text = full_text(messages[wanted])
        offset = arguments.get("offset", 0)
        rest = len(text) - offset - PAGE
        more = f"\n[{rest} more; offset {offset + PAGE}]" if rest > 0 else ""
        return text[offset : offset + PAGE] + more
    words = arguments.get("query", "").lower().split()
    if not words:
        raise Refused("Give a query, or the number of a message to read.")
    found = []
    for index in hidden:
        text = full_text(messages[index])
        lowered = text.lower()
        matched = [word for word in words if word in lowered]
        if matched:
            at = max(0, lowered.index(max(matched, key=len)) - SNIPPET // 3)
            snippet = " ".join(text[at : at + SNIPPET].split())
            found.append((-len(matched), index, snippet))
    if not found:
        return "Nothing compressed matches. Try other or more exact words."
    lines = [
        f"message {index} ({messages[index]['role']}): {snippet}"
        for _, index, snippet in sorted(found)[:MAX_HITS]
    ]
    return "\n".join([f"{len(found)} matches. Read one with `message`.", *lines])


def full_text(message: Message) -> str:
    calls = [
        f"{call['name']}({json.dumps(call['arguments'], ensure_ascii=False)})"
        for call in message.get("tool_calls", [])
    ]
    return "\n".join([message.get("text", ""), *calls]).strip()


# --- the server --------------------------------------------------------------


@dataclass
class Session:
    messages: list[Message]
    state: State


# The last request of each session, for the tool calls its reply makes. A lost
# entry comes back with the next request.
SESSIONS: OrderedDict[str, Session] = OrderedDict()


def transform_context(arguments: dict[str, Any], _session_id: str) -> dict[str, Any]:
    messages = arguments["messages"]
    state = replay(messages, arguments.get("context_window") or DEFAULT_WINDOW)
    SESSIONS[arguments["session_id"]] = Session(messages, state)
    SESSIONS.move_to_end(arguments["session_id"])
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.popitem(last=False)
    return {"edits": edits_for(messages, state)}


def current(session_id: str) -> Session:
    session = SESSIONS.get(session_id)
    if session is None:
        raise Refused("The context is not known yet. Try again.")
    return session


def compress(arguments: dict[str, Any], session_id: str) -> str:
    session = current(session_id)
    # On a copy: a call is stored whole or not at all, as its replay is.
    state = State(list(session.state.blocks), session.state.count)
    before = sent_size(session.messages, state)
    made = []
    for wanted in arguments["ranges"]:
        check_request(session.messages, state, wanted)
        made.append(store(state, session.messages, wanted))
    # Kept, so a second call in the same reply is checked against this one.
    session.state = state
    saved = (before - sent_size(session.messages, state)) // CHARS_PER_TOKEN
    names = ", ".join(f"{block.label} ({block.topic or 'untitled'})" for block in made)
    return f"{STORED} {names}. About {saved} tokens freed."


def search_compressed(arguments: dict[str, Any], session_id: str) -> str:
    session = current(session_id)
    return search(session.messages, session.state, arguments)


LABEL = {"type": "string", "pattern": "^[mb][0-9]+$"}
TOOLS = [
    {
        "name": "transform_context",
        "description": "Called by Vibe before each model call.",
        "inputSchema": {"type": "object"},
    },
    {
        "name": "compress",
        "description": (
            "Replace finished work in your context with summaries you write. "
            "Messages end with a label such as [m12]; a summary starts with one "
            "such as [b1: ...]. A range runs from one label to another, both "
            "included, with everything between them.\n"
            "Compress work that is finished and that you no longer need word for "
            "word: explorations with a clear result, verified changes, dead ends. "
            "Never compress the user's current request, or just before a final "
            "answer.\n"
            "The summary must let the work continue without the original: keep "
            "what the user asked for, decisions and their reasons, exact paths, "
            "names, commands and numbers still needed, and open problems. A range "
            "over earlier summaries merges them: write one new summary for it all. "
            "The original stays searchable with search_compressed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ranges": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "start": LABEL,
                            "end": LABEL,
                            "topic": {"type": "string", "maxLength": 120},
                            "summary": {"type": "string", "minLength": 1},
                        },
                        "required": ["start", "end", "topic", "summary"],
                    },
                }
            },
            "required": ["ranges"],
        },
    },
    {
        "name": "search_compressed",
        "description": (
            "Search the original messages behind your summaries, or read one in "
            "full. Use it when you need an exact command, error, number or "
            "wording that a summary leaves out."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for."},
                "message": {
                    "type": "integer",
                    "description": "A message number from a search, to read in full.",
                },
                "offset": {"type": "integer", "minimum": 0},
            },
        },
    },
]


def call_tool(params: dict[str, Any]) -> dict[str, Any]:
    arguments = params.get("arguments") or {}
    session_id = (params.get("_meta") or {}).get("ai.mistral/session_id", "")
    try:
        match params["name"]:
            case "transform_context":
                answer = transform_context(arguments, session_id)
                return {
                    "content": [],
                    "structuredContent": answer,
                    "isError": False,
                }
            case "compress":
                text = compress(arguments, session_id)
            case "search_compressed":
                text = search_compressed(arguments, session_id)
            case name:
                raise Refused(f"There is no tool {name!r}.")
    except Refused as refused:
        return {"content": [{"type": "text", "text": str(refused)}], "isError": True}
    except (KeyError, TypeError, AttributeError) as error:
        # Arguments that do not follow the schema.
        text = f"Invalid arguments: {type(error).__name__}: {error}"
        return {"content": [{"type": "text", "text": text}], "isError": True}
    return {"content": [{"type": "text", "text": text}], "isError": False}


def answer(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    match method:
        case "initialize":
            return {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "context-manager", "version": "1.0.0"},
            }
        case "ping":
            return {}
        case "tools/list":
            return {"tools": TOOLS}
        case "tools/call":
            return call_tool(params)
    return None


def main() -> None:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request or "method" not in request:
            continue  # A notification, or an answer to nothing we asked.
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        result = answer(request["method"], request.get("params") or {})
        if result is None:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
