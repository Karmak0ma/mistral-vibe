# Design: extensions, version 2

Status: all five stages are built. The contract of what exists is
[extensions.md](extensions.md).

Goal: extensions in this personal fork that can do what the owner's pi extensions
do. The stages are:

1. **Base**: parallel calls, cancellation, no fixed tool time limit, `/reload`.
2. **Session control**: messages into a session, interruption, turn outcomes.
3. **Subagents in Herdr panes**, an extension that proves stages 1 and 2.
4. **Simple UI**: dialogs, a status line, shortcuts.
5. **Full UI**: panels and custom screens.

## Decisions already made

| Decision | Reason |
| --- | --- |
| Extensions run inside the app server process | pi does the same. A terminal has its own app server, so a fault stays in one terminal. A protocol for every API part is a lot of code for one user |
| This is a private fork | No compatibility promise. New code goes in new files, so that merging a Vibe release stays easy |
| Outside Herdr, Vibe's own subagents stay as they are | So the API needs no control of native subagents. That removes the hardest part of stage 2 |

## Stage 1: base

### Parallel calls

Today one lock per extension and session covers handlers, tools and commands. A
tool that waits for a subagent would block the tool that cancels it.

- The lock covers **event handlers only**. They keep their promise: never two at
  the same time for one session.
- Tools and commands run beside each other and beside handlers.
- `EntryLog` gets its own lock, because two tools can now append together.
- `session.state` is shared. An extension that changes it from several tools guards
  it itself; the contract says so.

The Runtime already starts every action as its own task
(`_runtime.py`, `harness-action:<id>`), so nothing changes there.

### Cancellation and time limits

- The fixed limit of 600 s goes. `Tool(timeout_s=600)` stays the default and
  `timeout_s=None` removes it.
- An interrupted turn cancels the task of the tool. An `async` tool gets
  `asyncio.CancelledError` and can clean up.
- A plain function runs on a thread, which cannot be stopped. `ToolInvocation` gets
  `cancelled: threading.Event`, set on interruption and on timeout.

### `/reload`

Vibe has `/reload` for its configuration. It requires an idle session, derives the
configuration again and pushes it into the open session. Extensions join it:

1. Load the extension files again under new module names. If one fails, keep the
   old version of that extension running and report the error.
2. Swap the list inside the existing `ExtensionHost`, which every session holds. First,
   so that nothing starts work in a session for an extension that is about to go.
3. Call `session_end` on the old extensions, with `reason="reload"`, and then
   `session_start` on the new ones.
4. Let the existing reload push the new tool groups and commands. The other open
   sessions do the same, at the end of their turn if one runs.

Hook handlers and context projections are registered once with the Host. They must
therefore be **fixed dispatchers**, one for each event, that look the extensions up
when they run. Today they are built from the extensions loaded at start.

`session.state` is lost on a reload. `session.entries` is on disk and stays.

Tools have the same problem as handlers, and the same answer: one tool group for all
extensions, which exists as soon as the extensions folder does.

The risk that Core takes `requests_projected` only when a session is built was
checked: Core accepts new settings and tools for an open session.

### Settings

`~/.vibe/config.toml`:

```toml
[extensions]
disabled = ["name"]
disabled_in_subagents = ["name"]
```

A subagent in a Herdr pane is a full `vibe` process with the same Vibe home, so it
loads every extension, except those in `disabled_in_subagents`. A list of what to
leave out is simpler than pi's list of what to load: a new extension works in
subagents without more setup. Vibe's own subagents run in the parent's process and
share its extensions, so this list does not apply to them.

`VIBE_NO_EXTENSIONS=1` starts Vibe with none, for when one breaks the start.

Dependencies stay out: an extension uses the standard library and what Vibe ships.
No extension planned here needs more.

## Stage 2: session control

Additions to `SessionContext`. All can be called from any thread.

| Addition | Meaning |
| --- | --- |
| `send(text, *, wake=True)` | Give the model a message that the user did not type |
| `interrupt()` | Stop the running turn, as Esc does |
| `interactive: bool` | False in `vibe -p`, where nobody can answer and the process ends with the turn |
| `approval_policy: str` | The policy the session runs under, such as `accept-edits` |

New event `turn_settled`, with `outcome` (`completed`, `interrupted` or `failed`),
`text` (the last reply) and `error`. `turn_end` stays for what it is: a hook before
the reply is accepted, which does **not** run for an interrupted turn.

### How `send` works

| Session | Path | Existing code |
| --- | --- | --- |
| A turn runs | Added to that turn; the model reads it at its next call | `steer_turn` |
| Idle, `wake=True` | Starts a turn | `WakeEntry`, `_start_subscription_turn` |
| Idle, `wake=False` | Goes into the history at once, for the next turn | `inject_context`, as a message from another session |

- A turn can end between the check and the steer. The steer is then refused, and the
  message takes the idle path. A message is delivered once.
- `send` answers with a future, because a message can wait for a compaction to end while
  the session closes. An extension that saves results needs to know which arrived.
- **Limits like those of Vibe's wake turns**: at most 100 since the user last wrote
  (`[extensions] max_messages`; Vibe's own 20 would end a long job with background
  subagents), and
  none after the user stopped a turn. Held messages go into the history like those with
  `wake=False`, and a notice says so. Without this, an extension could spend money
  without end. Messages that join a turn count too: an extension that sends one from
  every `turn_end` would keep a single turn going for ever.
- An interruption by an extension is not one by the user, so it may go on afterwards. A
  message sent after it waits until that turn has ended, which would swallow it.
- To smart approve a message counts as one from another session, not as the user's word.
- Only for root sessions. In a native subagent it raises an error.

`turn_settled` comes from `SessionFollowerConsumer`, which reports every ended turn
with its final status. Its callbacks must not block, so the host starts a task.

`subagents` needs one more thing from stage 2: `vibe.replaces_subagents = True` turns off
`enable_subagents` for the sessions of this process, so that the model does not see
two ways to do the same thing.

## Stage 3: subagents in Herdr panes

The extension is `~/repos/pi-tools/vibe/subagents`, linked into
`~/.vibe/extensions`. It registers its tools only when `HERDR_ENV=1` and
`HERDR_PANE_ID` are set and the `herdr` binary is found. Otherwise it does nothing
and Vibe's own subagents are used.

### What was measured

A test in real panes of Herdr 0.9.5, with Vibe 3.2.8, this branch and a mock model:

| Step | Result |
| --- | --- |
| Start `vibe '<task>'` in a new pane with `pane split` and `pane run` | Works; result after about 5 s |
| Herdr's view of the child, with Vibe's `herdr` plugin on | `done`, and `blocked` on an approval |
| `herdr agent start` | Has no `vibe` kind |
| `herdr agent prompt` | Refused: `agent_not_ready`, also after `agent rename` |
| Follow-up by typing into the pane | Works |
| Approve in the pane | Works. Herdr shows `blocked` until the tool ends |
| Esc while a tool runs | Stops the tool. **No `turn_end` event and Herdr still shows `blocked`** |
| New message after Esc | Works, with the history |
| Close the pane, then `vibe --resume <id> '<task>'` | Same session, full history |

Two conclusions: Herdr's status cannot tell the parent when a task ends, and typing
into a pane can mix with what the user types there. So parent and child talk through
files, and Herdr is used only to open, close and check panes.

### Parent and child

The same extension runs in both. Each task has a folder, readable by the user only:

```text
<extension data>/children/<parent session>/<child session>/
  child.json     agent, pane, folder, and its tasks with their results
  prompt.txt     the task
  interrupt      parent to child: there while the turn must stop
  events.jsonl   child to parent: started, settled with outcome and text
```

- The parent picks the child's session ID and starts
  `vibe --session-id <uuid> ... "$(cat prompt.txt)"` with
  `VIBE_SUBAGENT_DIR=<folder>`.
- The child reports only for the session with that ID. Its shell commands inherit
  the variable, so a `vibe -p` started there must not report as the subagent.
- The child writes `turn_settled` to `events.jsonl`, and answers `interrupt` with
  `session.interrupt()`.
- Files survive a restart of the parent, which then finds its children again. A
  socket would not. Both sides look for new lines every 0.2 s.

- A follow-up closes the pane, if it is still open, and uses `--resume` in a new one,
  where the request counts as typed. Sending it to the open session with
  `session.send` was planned first. It would have been a second way for one thing,
  and Vibe holds such messages back once the user pressed Esc there.

### Tools

The names and behaviour follow `subagents-vflo`.

| Tool | Behaviour |
| --- | --- |
| `subagent(tasks[], async)` | Up to 8 tasks, 4 at a time. Waits, or returns IDs at once |
| `subagent_continue(taskId, task, async)` | Next request to the same child, with `--resume` in a new pane |
| `subagent_status(ids)` | States, without output |
| `subagent_wait(ids, timeoutSeconds)` | Waits for background tasks |
| `subagent_cancel(ids, kill)` | Pause by default, or kill |

`/subagents` lists the tasks with their panes.

- **Background results** use `session.send`, one message when all tasks of the call
  have ended. In `vibe -p` and in a subagent, an `async` call runs blocking and its
  result says so. The parent takes the end of a subagent's turn as the result, so a
  subagent that answers "started in the background" would lose the real one.
- **Pause** creates `interrupt`. If the child does not settle within
  10 s it is killed, and the result says so.
- **Kill** closes the pane, and then those of the child's own subagents, from the top:
  a child that is still there would answer to the end of its own, and start others. The saved sessions stay and can be continued.
- **Esc in the parent** while it waits pauses the children it waits for.
- **A child that dies**: the parent checks the pane every 2 s. A pane that is gone,
  or back at the shell, fails the task and keeps its last output.
- **The user types in a child's pane**: allowed. A turn that the parent did not ask
  for is not reported as a result.

### Agents

Built in: `explore` (reads only) and `build`. The user adds Markdown files in
`~/.vibe/extension-data/subagents/agents/`, in the format of `subagents-vflo`:
`name`, `description`, `model`, `thinking`, `subagents`, `tools` and `disabled_tools`, with the
instructions as the text.

- Model, thinking and tools become `--model`, `--thinking` and `--disabled-tools`.
  `--enabled-tools` limits tools only in `vibe -p`, so the child's extension checks a
  list of allowed tools before each call.
- A trusted project adds agents in `.vibe/agents/*.md`.
- `--system-prompt-file` also works only in `vibe -p`. The child's extension adds the
  instructions to the system prompt with a `context` edit, the same on each request.
- Vibe's own agent files are not used: `--agent` refuses those of type `subagent`.

### Rules

- **Approvals**: a child starts with the parent's `approval_policy`. The user
  answers its questions in its pane.
- **Trust**: a child trusts its folder when the user does, and a git worktree when the
  user trusts its repository. Elsewhere it works without the folder's configuration, and
  the parent's model is told. It never asks: nobody may look at its pane.
- **Compaction**: DCP needs Vibe not to summarize the history at its threshold, so an
  extension can hold that off (`EditMessages.hold_compaction`).
- **When the parent closes**, running children are killed. After a crash or a `/reload`
  they go on, and the parent finds them again.
- **Nesting**: a child gets these tools when its agent allows it: `build` does,
  `explore` does not, and an agent file says `subagents: true`. The limit is 3
  levels, as in `subagents-vflo`. `VIBE_SUBAGENT_DEPTH` carries the level, so that a
  `vibe` started by a child's shell command counts too. The folders name the parent
  task, which is how a kill finds the descendants.
- **Layout**: the first child opens to the right, the next ones below it. Focus stays
  with the parent.
- **Finished panes** close by default, after success and after failure, once the
  result is saved. The setting `keep_subagent_panes_open` has the names and meanings
  of `subagents-vflo`, but its default here is `close_on_success_and_failure`. A
  paused child keeps its pane. A closed child is continued with `--resume`.
- **Cost**: Vibe's limits and totals of the parent do not include these children.

## Stage 4: simple UI

| Part | Choice | Reason |
| --- | --- | --- |
| Dialogs | Vibe's own question box, with one more source of questions | It already queues, waits for a typing user, tells Herdr that the session is blocked, and has mouse support |
| Transport | The whole UI state after each change; the client compares | A message with "open" or "close" can be lost at a switch of sessions. Here the client reads the state once and is right again |
| Not the callbacks of the Session API | | They belong to a turn and stay in the history. An extension also asks when no turn runs |
| Availability | A client that never read the state gets no dialogs | `vibe -p` and editors would wait for ever for an answer |
| Time limits | Rest while a dialog waits | 15 seconds are for a fault, not for a user who reads |
| Life of a dialog | Ends with the call that opened it | Otherwise a stopped turn leaves a question whose answer nobody reads |
| Shortcuts | A key of a slash command | No second way to run something. The key is in the command list |
| Status | One text for each extension, 40 columns for all | The path and Vibe's gauges must stay readable |

The server names in its runtime state whether it has extensions, and the client asks only
then. So Vibe without extensions sends what it always sent, and the recorded sessions in
`client-e2e` hold.

## Stage 5: full UI

| Part | Choice | Reason |
| --- | --- | --- |
| Who draws | Python sends rows of styled text, the client draws them | The terminal belongs to the Rust client. Rows keep the user's theme, cut at whole characters and take nothing that acts on the terminal |
| Not pi's `render(width)` callback | A row has a left and a right part, and a meter fills the width | Most panels need the width only for that. Without a callback a resize needs no round trip |
| Panel | Declared like the status; one for each extension, in one column | The extension says what is there. It has no size, focus or keys to care for |
| Clicks in a panel | Run a slash command | No second way to run something, as with shortcuts |
| Screen | A loop over events, in the function that opened it | Callbacks would come on another thread and need locks. The loop keeps its state in local variables, and it has the life of a dialog: what was built for stage 4 closes it |
| Transport | The state has the rows of the top screen. Input goes the other way in batches, one request at a time | Requests run side by side in the server, so two could change the order of keys |
| First event | Always the size | The first pass of the loop can draw. No special case before the loop |
| Ctrl+C | Closes the screen in the client | The extension may be the one that hangs |
| Place in the order of surfaces | Below dialogs, approvals and what the user opened | A dialog of the screen itself must show above it |
| Panels from 100 columns | | They stay open without the user's doing, and the conversation keeps two thirds |

## After stage 5: what a sidebar needs

| Part | Choice | Reason |
| --- | --- | --- |
| Facts of the session | Properties to read (`usage`, `todos`, `thinking`, `plan_limits`), no events | The host sends only a panel that changed, so reading them every second is cheap. An event for each would need the same facts at the start as well |
| `context_window` | The model's, not Vibe's threshold for a compaction | An extension that holds compactions goes past the threshold |
| `plan_limits` | What the terminal read last | It reads after turns already. A second reader would double the requests |
| `session_start` | When the terminal opens the session | A panel or a status of use before the first message. The request for the UI state is the sign: only a terminal sends it |
| Between extensions | One dictionary for each session, `session.shared` | A sidebar shows what other extensions know. They need not know each other |

## Later additions

| Question | Decision | Why |
| --- | --- | --- |
| A message that joins a running turn | `input` sees it too, with `joins_turn` | A handler that redacts or refuses a message must not be got around by typing while a turn runs |
| When that one is blocked | It stays in the queue and is not offered to a turn again; it starts one of its own, where `input` sees it as any other | The user's text is not lost, and a handler is not asked at every tool call |
| The text shown | That of the `ReplaceText`, unlike for a message that starts a turn | Core has no hook point for a steer, so the history gets what is sent |
| The target runtime | Has the hooks of the local one: `_extension_hooks.py` has each event once and translates for both. No `context` and no entries, which need a projection of the request that its package does not have | A `tool_call` check that silently guards nothing is worse than none |
| Managed configuration | `[extensions]` needs no change in Settings Manager or in the allowlist of Le Chat Web: only the user's `config.toml` is read, on purpose. `transcript_preview_lines` needs none either: it is how one user likes the terminal, not something to manage | AGENTS.md asks for this statement with new settings |

## Cards: the look of a tool call

| Part | Choice | Reason |
| --- | --- | --- |
| Who draws | The extension gives rows, the client draws them, as for panels | A new width or theme needs no answer from the extension |
| When | The extension says it (`show_call`), Vibe never asks | One method serves a tool of its own, one of Vibe's, a call that runs and a job that outlives its call. The price: a changed setting of an extension does not redraw old cards |
| Where they live | `extensions/_cards.jsonl` in the folder of the main session, by call ID | Not in the tool result: the Session API must not carry data only Vibe reads (ADR 0020). A fork copies the folder |
| On the wire | In the UI state: all in the answer to a read, then only the changed ones, each with a revision | A session can have hundreds. A read and an update can cross |
| Vibe's mark and the error | Always there | The user must see that a call failed, whatever the extension drew |
| Groups | A call with a card is never folded into one | It would be hidden |

## Tests

Each has a real risk behind it. No test repeats what another one covers.

1. Stage 1: a tool is cancelled while another one waits; a thread tool sees
   `cancelled`; `/reload` changes a tool, a command and a handler in an open
   session; a broken file keeps the old version.
2. Stage 2, with the mock model: `send` during a turn, when idle, at the moment a
   turn ends, and after the user stopped a turn; `turn_settled` for each outcome.
3. Stage 3: the task logic against a fake `herdr` command, and one run in real panes
   that repeats the measured table through the tools.
4. Stage 4: the time limit and the life of a dialog against the host; the client's
   comparison of states in Rust; one run in a terminal with a command, a guard and a key.
5. Stage 5: the order and the end of a screen's events against the host; the order of keys,
   the layout, clicks and Ctrl+C in Rust; one run in a terminal with both parts.

## Not included

Live progress of a tool in the transcript, returning images, model calls,
other providers, sessions other than the current one, and hiding or replacing parts of Vibe's own UI. They wait until
an extension needs them.
