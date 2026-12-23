# Python extensions

An extension is Python code that Vibe loads into its own process. It can change
what the model is sent, take part in tool calls, add tools and slash commands, and
save state with a session.

Use the smallest thing that does the job. A [hook](../vibe/plugins/builtins/vibe/skills/vibe/SKILL.md)
runs a command at one point and needs no Python. An MCP server adds tools and can
be shared with other programs. Write an extension when you need the messages of a
request, or several of these parts with shared state.

## Install

Put a file `<name>.py`, or a folder `<name>` with an `__init__.py`, in
`~/.vibe/extensions`. The name is lowercase letters, digits and single
underscores. Files that start with `_` or `.` are skipped. Restart Vibe after a
change. Delete the file to remove the extension.

**An extension has all the rights of Vibe itself**: your files, your keys, your
network. Vibe asks nothing before it runs one, also not before its tools run.
Install only code you have read. A project folder cannot bring extensions, even
when you trust it.

An extension that does not load is left out and reported at the start of the
session. Its imports come from Vibe's own Python: it can use the standard library
and what Vibe ships.

## Shape

```python
from vibe.extensions import (
    Command, CommandResult, ExtensionAPI, SessionContext, Tool, ToolInvocation,
)

def extension(vibe: ExtensionAPI) -> None:
    def count(call: ToolInvocation, session: SessionContext) -> str:
        return str(len(call.arguments["text"].split()))

    vibe.register_tool(Tool(
        name="count_words",
        description="Counts the words of a text.",
        input_schema={"type": "object", "required": ["text"],
                      "properties": {"text": {"type": "string"}}},
        run=count,
    ))

    def hello(args: str, session: SessionContext) -> CommandResult:
        return CommandResult(text=f"Hello {args}")

    vibe.register_command(Command("hello", "Says hello", hello, argument_hint="[name]"))
```

Vibe calls `extension` once per process. One process serves many sessions, and
subagents are sessions too, so nothing of one session may be kept in a module
variable. Use `session.state` for memory and `session.entries` for disk.

The model knows the tool as `<extension>__<name>`, here `demo__count_words`. A tool
raises `ToolError` to refuse a call; the model reads the message. A command runs at
once, also while the agent works. Its `text` is shown to the user. Its `prompt`, if
any, is sent to the model as the user's next message. A built-in command of the
same name wins.

## Events

Register a handler with `@vibe.on("<event>")`. It gets the event and the session.
`None` changes nothing.

| Event | When | Can answer |
| --- | --- | --- |
| `session_start` | Before the first event of a session in this process | |
| `input` | The user sent a message | `ReplaceText`, `Block` |
| `context` | Before each model call, compaction included | `EditMessages` |
| `tool_call` | Before a tool runs | `ReplaceArguments`, `Block` |
| `tool_result` | Before the model reads a result | `ReplaceText` |
| `turn_end` | The last reply of a turn | |
| `session_end` | The session closed | |

Several handlers of one event run in the order they were registered, and
extensions in the order of their names, after the user's hooks. An extension can
have one `context` handler. `input`, `tool_call`, `tool_result` and `turn_end` see
tools by their qualified name, such as `file_system.bash`.

A plain function runs on a thread, so it may block. An `async` function runs on the
event loop that every session shares, so it must not. Handlers of one extension
never run at the same time for one session, unless one ran out of time and its
thread could not be stopped.

## Editing what the model is sent

`context` gets `messages`, a flat view of the request. The history of the session
is never changed: the edits apply to this one request.

| Role | Fields besides `index`, `role`, `text` |
| --- | --- |
| `system` | |
| `user` | `context: true` when Vibe wrote it, not the user |
| `assistant` | `tool_calls`: a list of `id`, `name`, `arguments` |
| `tool` | `tool_call_id`, `name`, `outcome` (`success` or `failure`) |

Reasoning is not shown. An image or a file is named, as in `[image]`.

`EditMessages` takes a list of edits. Every index refers to the messages as they
were received.

| Edit | Effect |
| --- | --- |
| `{"type": "replace", "start", "end", "text"}` | One context message in place of `start` up to, not including, `end` |
| `{"type": "insert", "index", "text"}` | One more context message before `index` |
| `{"type": "append", "index", "text"}` | Text at the end of a system, user or tool message |
| `{"type": "set_tool_result", "index", "text"}` | Other text for a tool result |
| `{"type": "set_reply", "index", "text"?, "arguments"?}` | Other text, or other arguments by tool call ID, for a reply |

Either all edits apply or none. An edit cannot remove the system prompt or separate
a tool call from its results.

Answer with the same edits for the same messages. A provider's prompt cache ends at
the first difference from the last request.

`event.purpose` is `"compaction"` when Vibe asks for a summary of the
conversation. After it, the history is the summary, and all indexes change. With a
`context` handler loaded, Vibe decides to compact by the size the provider reports
and not by the size of the history.

## State

`session.state` is a dictionary in memory, dropped when the session closes.

`session.entries` is saved in the session's folder. An entry is a JSON object that
is pinned to a place in the conversation: to the last message, or with
`call_id=...` to the tool call that made it. `entries()` returns those whose place
is still there. A rewind therefore hides what was saved after that point, and a
fork starts with what its history holds, without any work by the extension. It is
empty until the first `context` event of the process, and a compaction hides every
entry made before it.

`vibe.data_dir` is a folder for the extension's own files, such as settings. Create
it before use.

`session.notify(text)` shows the user a line at the next model call, or with the
command's answer.

## When it goes wrong

- A handler that raises, answers with the wrong type or takes over 15 seconds is
  passed over: the message, request or result goes on as it was. The user is told
  once per session, and the log has the details.
- `tool_call` is the exception. A check that failed must not let the call through,
  so the call is refused.
- A tool has 600 seconds and a command 60.
- `context` that fails 3 times in a row rests until the next turn.
- An extension that ends the process, blocks the event loop or leaks memory does so
  for every session of the process. Vibe cannot prevent that.
