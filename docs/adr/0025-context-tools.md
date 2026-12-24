# 0025 Context Tools

## Decision

A user may name one tool of a configured stdio MCP server as its
`context_tool`. The Runtime calls it before each agent model call with a view of
the request's messages, and applies the edits it returns to that request only.
This is the extension point for context management: pruning, summaries the model
writes, labels and reminders. The contract is in
[context-tools.md](../context-tools.md).

- **An MCP server is the extension host.** It already has discovery, project
  trust, process lifecycle, crash backoff, permissions and status. There is no
  second extension process, manifest or protocol.
- **The history is never edited.** The Session, its journal, exports, rewind,
  fork, smart approve and compaction all read the whole context. Only the
  outgoing request is projected.
- **No extension state in the Session.** A context tool derives its state from
  the messages, where the model's calls to the server's other tools are. That
  is what makes it follow rewind, fork and resume. It keeps
  [0002](0002-core-engine-and-delivery-surfaces.md)'s rule against competing
  stores, and [0020](0020-runtime-access-through-the-session-api.md)'s against
  Vibe-only data in the Session API.
- **The Runtime still decides what is sent.** It validates the edits as a whole
  and refuses any that would replace the system prompt or separate a tool call
  from its results. An edited reply keeps its reasoning, which providers sign.
- **It fails open.** A crash, a timeout or an invalid answer sends the request
  without that server's edits and warns the user once a Turn. After three
  failures in a row the tool rests until the next Turn.
- **Consent is explicit.** Only `config.toml` sets `context_tool`. A plugin's
  server cannot: installing a plugin is not consent to hand it the conversation.
  Such a server, and no other third-party server, also receives the Session id.
- **Its other tools are called directly**, not from programs, under
  `mcp_<server>__<tool>`: a call inside a program is not in the messages by
  itself.
- **Core trusts the provider's reported size.** With `requests_projected` set,
  the compaction check has no least size taken from the history's bytes, and
  does not compact a request nothing has measured yet. Native compaction stays
  on as the safety net: it starts when what was really sent reaches the
  threshold, or when the provider refuses a request as too long.

The local runtime implements this. The target runtime does not: its Sessions
ignore `context_tool`.

## Rationale

A context hook needs the message list, so it cannot be a shell command per
event without paying a process start before every model call. MCP servers are
long-lived and already trusted by the same configuration.

A rejected alternative was a `pre_llm_call` hook that Core dispatches with the
messages. Core sends the Runtime message deltas; dispatching the whole list
would copy it through the journal for each call, and a replaced list would need
its own recovery rules. Editing at the model call needs neither.

Another was a hook that vetoes compaction. An extension that vetoes and then
fails leaves a Session nothing can shrink.

## Agent Guidance

- Keep `_context_tool.py` free of Session, Core and MCP lifecycle concerns.
- Add an edit type only with the rule that keeps the request valid.
- Keep the message view stable: add fields, never rename or remove one.
- Never store what a context tool answered, and never feed an edited request
  back into the context.

## Flag To User When

- A change would let a context tool stop a model call or edit the history.
- A context tool would be set from anywhere but the user's configuration.
- An extension needs durable state that the messages cannot carry.
