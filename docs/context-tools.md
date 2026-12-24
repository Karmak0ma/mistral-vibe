# Context tools

A context tool lets an MCP server edit what the model is sent, before each model
call. Use one to drop stale tool output, to put summaries in place of finished
work, or to label messages. The session's history does not change, so rewind,
fork, resume and export work as before.

[`examples/context-manager`](examples/context-manager/README.md) is a complete
one in a single Python file.

## Configure

```toml
[[mcp_servers]]
name = "context"
transport = "stdio"
command = ["python3", "/path/to/context_manager.py"]
context_tool = "transform_context"
```

- Only stdio servers can have a `context_tool`, and only `config.toml` can set
  it, not a plugin.
- **The server receives the whole conversation, subagents' included.** Set it
  only for a server you trust with that.
- The model never sees the context tool. It calls the server's other tools
  directly, as `mcp_context__<tool>`.
- Those tools ask for approval like any MCP tool. To allow one:

  ```toml
  [tools.context_compress]
  permission = "always"
  ```

- Sessions on the experimental target runtime ignore `context_tool`.

## What the tool receives

| Argument | Meaning |
|---|---|
| `session_id` | The session, or the subagent's own session. The server's other tools get it as `_meta["ai.mistral/session_id"]`, and the id of the model's call as `_meta["ai.mistral/tool_call_id"]`. |
| `turn_id` | The running turn. |
| `model` | The model's name. |
| `provider` | The provider's name in the configuration. |
| `context_window` | The model's context window in tokens, or null when unknown. |
| `context_tokens` | The size the provider reported for the last model call, reply included. Null before the first call of a process. |
| `cwd` | The session's folder. |
| `messages` | The request's messages, in order. |

Each message has `index`, `role` and `text`. In `text`, a part that is not text
reads as its type, such as `[image]`. By role, a message also has:

| Role | Fields |
|---|---|
| `system` | none |
| `user` | `context: true` when Vibe wrote it, not the user |
| `assistant` | `tool_calls`: `id`, `name`, `arguments` (null when invalid). Reasoning is left out. |
| `tool` | `tool_call_id`, `name`, `outcome` (`success` or `failure`) |

Ignore fields you do not know: a later Vibe may add some.

## What it answers

Structured content with `edits`. All indexes are those of the messages received.

```json
{
  "edits": [
    { "type": "replace", "start": 4, "end": 19, "text": "Summary of ..." },
    { "type": "set_tool_result", "index": 22, "text": "[removed]" },
    { "type": "append", "index": 25, "text": "[m25]" },
    { "type": "set_reply", "index": 26, "arguments": { "call_1": { "path": "a" } } },
    { "type": "insert", "index": 28, "text": "A reminder." }
  ],
  "notices": ["Compressed 15 messages."]
}
```

- `replace` sends one message with `text` in place of the messages from `start`
  up to, but not including, `end`.
- `set_tool_result` sends `text` as a tool result's content.
- `append` adds `text` to the end of the system prompt, a user message or a tool
  result. Several can name the same message.
- `set_reply` changes one of the model's replies: `text` takes the place of its
  text, and `arguments` gives other arguments to the tool calls it names by id.
  Both are optional. The reply's reasoning goes out as it was.
- `insert` sends one more message before message `index`. The number of messages
  as `index` puts it last.

`notices` is optional: lines shown to the user and never to the model.

One invalid edit refuses them all. Edits cannot replace the system prompt,
separate a tool call from its results, or overlap a replaced range.

## Rules for a good context tool

- **Derive your state from the messages.** The model's calls to your other tools
  are in them, with their arguments and outcome. Replaying those calls gives the
  right state after a rewind, a fork or a restart. State you keep elsewhere will
  not.
- **An index is stable** until Vibe compacts the conversation, which rebuilds the
  messages and drops your tools' calls with them.
- **Decide each message from the ones before it.** Providers cache a request by
  its unchanged beginning. An edit that moves or changes in every request makes
  each one cost its full price.
- **Answer fast.** The model waits. After 15 seconds the request goes out
  without your edits, and after three failures in a row your tool is not called
  again until the next turn. The user sees a warning.
- One process serves every session, one call at a time.

## Vibe's own compaction

It stays on. Vibe compares the size the provider reports, so a request your tool
keeps small does not start it. If requests grow to the threshold anyway, or the
provider refuses one as too long, Vibe compacts as usual.
