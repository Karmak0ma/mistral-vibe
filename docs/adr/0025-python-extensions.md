# 0025 Python Extensions

- Status: Proposed
- Related: [0002](0002-core-engine-and-delivery-surfaces.md),
  [0007](0007-extension-mechanisms.md),
  [0018](0018-modular-app-server-capabilities.md)

## Decision

Vibe loads Python modules from `~/.vibe/extensions` into the app server and gives
them one narrow API, `vibe.extensions`. Only the `_extension_*` modules of
`vibe/app_server`, and Vibe's own `/login` in `_account_commands.py`, know both the API
and the app server or the Runtime. Its contract is
[docs/extensions.md](../extensions.md).

- **Existing seams.** Events are the Runtime's hook points, tools are provided
  tools. The one new Runtime seam is the *context projection*: a callable that
  answers a request's messages with edits. It takes and returns plain data, and
  the Runtime does not know who supplies it. The target runtime has the hooks and
  not the projection; Vibe reports the extensions that need it as config issues.
- **History stays whole.** An extension edits requests, never the stored history.
  Rewind, fork, export and compaction keep working on all messages.
- **State is pinned, not synchronized.** Entries are kept beside the session, as
  the goal is, and each names the message or tool call it belongs to. Nothing has to
  tell an extension about a rewind or a fork. The names come from the history, not from
  the request that extensions before it edited.
- **User folder only.** An extension has all of Vibe's rights. Trusting a project
  to configure Vibe is not consent to run its code in this process. `[extensions]` is
  therefore read from the user's `config.toml` alone and not from the layers of
  [0005](0005-layered-configuration.md), managed configuration included.
- **Tools run unasked.** An exception to [0004](0004-typed-permissioned-tools.md): an
  extension can do all its tools do without a call, so a question would protect nothing.
- **Faults stay local.** A module that does not load is reported and left out. A
  handler that fails is passed over, except a `tool_call` check, which refuses.
- **The user keeps the last word.** An extension can send the model messages, but only
  so many since the user last wrote, and it wakes no session that the user stopped.
- **Models are asked Vibe's way.** An extension asks a model through the utility
  completion that Vibe's own side calls use, so it never sees a credential and every
  provider works. The run's budget admits and charges it. It is not in the usage of the
  session, which is what the conversation costs.
- **Replaceable under open sessions.** `/reload` swaps the extensions. The Runtime
  keeps a session's hook bindings and tool routes from the moment it opens, so these
  are fixed: one binding for each event and one tool group. Each looks the extensions
  up when it is used.
- **Only handlers take turns.** Tools and commands run side by side, or a tool that
  waits would hold up the one that ends the wait.
- **The UI is state, not messages.** The server sends all that extensions show after each
  change, and a client draws it. An extension gives rows of styled text and never touches
  the terminal, so it cannot break the screen and follows the user's theme.
  Only a client that read the state gets questions, so none waits where nobody answers.
- **Core compacts by reported size** when a request may be smaller than the
  history (`requests_projected`), and not at all by itself while an extension says
  with each request that it manages the context (`holds_compaction`). A provider's
  refusal of a request that is too long still compacts, so a wrong promise costs one
  refused request and not the session.

## Rationale

Hooks see one point and no messages, and MCP servers see only their own calls. An
extension that manages context needs messages, tools, commands and state together.
In-process code gets them without a protocol, at the price of isolation.

A process per extension would keep a crash or a leak out of the app server. It
would also need a wire protocol for every part of the API, which must then stay
compatible. The API is plain data so that this can still be done later.

## Agent Guidance

- Add to the API only what an extension needs and cannot do now. Everything in
  `vibe.extensions` is public and hard to take back.
- Never pass Runtime or app-server types through the API.
- Update `docs/extensions.md` in the same change.

## Flag To User When

- An extension needs state the messages cannot place.
- An extension should come from a project or a plugin.
- A client other than the CLI has to show extension commands.
