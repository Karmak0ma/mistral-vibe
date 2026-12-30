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
underscores. Files that start with `_` or `.` are skipped. `/reload` loads the files
again, for every open session: changed, new and deleted ones. Vibe looks for the
folder when it starts, so restart it after you create the folder.

To keep an extension but not load it, name it in `~/.vibe/config.toml` and `/reload`.
A project's configuration cannot do this.

```toml
[extensions]
disabled = ["name"]
disabled_in_subagents = ["other"]
```

`disabled_in_subagents` counts only in a Vibe that runs as a subagent of another one:
the extension that starts it sets `VIBE_SUBAGENT_DEPTH` to a number above 0.

If an extension breaks the start of Vibe, start it with `VIBE_NO_EXTENSIONS=1`.

**An extension has all the rights of Vibe itself**: your files, your keys, your
network. Vibe asks nothing before it runs one, also not before its tools run.
Install only code you have read. A project folder cannot bring extensions, even
when you trust it.

An extension that does not load is left out and reported at the start of the
session or by `/reload`, where the version that ran before goes on. Its imports come from Vibe's own Python: it can use the standard library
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

Vibe calls `extension` when it starts and at every `/reload`. One process serves many sessions, and
subagents are sessions too, so nothing of one session may be kept in a module
variable. Use `session.state` for memory and `session.entries` for disk.

The model knows the tool as `<extension>__<name>`, here `demo__count_words`. A tool
raises `ToolError` to refuse a call; the model reads the message. A tool has
`timeout_s=600` seconds; `None` removes the limit. A command runs at once, also while the agent works. Its `text` is shown to the user. Its `prompt`, if
any, is sent to the model as the user's next message, unless the user has gone to
another session by then. A built-in command of the same name wins, except `/login` and
`/logout`, which an extension can replace.

`Command(..., shortcut="alt+s")` also gives it a key, which runs it without arguments
while the prompt has the focus. A shortcut is `f1` to `f12`, or `ctrl+`, `alt+` or
`ctrl+alt+` with a letter, a digit, `up`, `down`, `left` or `right`. It takes the key from
Vibe, except the few that work everywhere, such as Ctrl+C. Two extensions cannot have
the same one.

## Events

Register a handler with `@vibe.on("<event>")`. It gets the event and the session.
`None` changes nothing.

| Event | When | Can answer |
| --- | --- | --- |
| `session_start` | The terminal opened the session. Without a terminal, before its first turn. Also right after a `/reload` | |
| `input` | The user sent a message. `joins_turn` tells whether it goes to the turn that runs or starts one | `ReplaceText`, `Block` |
| `context` | Before each model call, compaction included | `EditMessages` |
| `tool_call` | Before a tool runs | `ReplaceArguments`, `Block` |
| `tool_result` | Before the model reads a result | `ReplaceText` |
| `turn_end` | The last reply of a turn | |
| `turn_settled` | A turn is over: `outcome` is `completed`, `interrupted` or `failed`, with the last `text` and the `error` | |
| `session_end` | The session closed, or `/reload` replaces the extension; see `reason` | |

Several handlers of one event run in the order they were registered, and
extensions in the order of their names, after the user's hooks. An extension can
have one `context` handler. `input`, `tool_call`, `tool_result` and `turn_end` see
tools by their qualified name, such as `file_system.bash`.

A message that joins a running turn is shown to `input` without the files and skills it
brings, and the conversation then shows the text of a `ReplaceText`. After a `Block` it
does not join: one from the queue stays there until it starts a turn, when `input` sees it
again. So does one whose turn ended meanwhile. Messages of extensions are not reported.

For a message that starts a turn, `text` also holds the files and skills it brings, and a
`ReplaceText` takes the place of all of it. To change only what the user typed, replace
that part of `text` and keep the rest.

`turn_end` runs before the turn is over, and not at all for one that was interrupted or
failed. `turn_settled` comes after every turn of a main session, not of a subagent.

While a shell command runs, the terminal shows its output as it comes. `tool_result`
changes what the model reads, not what the user saw. Its text takes the place of all
the text and data of the result, also for a program the model wrote; images stay.

With `experimental_target_runtime` (off by default), `context` handlers do not run, and
`session.entries` stays empty, for nothing tells it which messages the model gets. Vibe
tells the user which extensions have a `context` handler. All other events work.

## What runs at the same time

A plain function runs on a thread, so it may block. An `async` function runs on the
event loop that every session shares, so it must not.

Event handlers of one extension never run at the same time for one session, unless
one ran out of time and its thread could not be stopped. Tools and commands do run
at the same time, beside each other and beside the handlers. Guard what they share
in `session.state` with a lock. `session.entries` guards itself.

When the user interrupts the turn, or the time is up, an `async` tool gets
`asyncio.CancelledError`. A thread cannot be stopped, so a plain tool that takes long
has to look at `call.cancelled`, a `threading.Event`:

```python
while not call.cancelled.wait(1):
    ...
```

## Controlling the session

These work from any handler, tool, command, task or thread until the session closes, and
return at once. In one of Vibe's own subagents `send` and `interrupt` raise
`RuntimeError`: it belongs to the model that started it.

| Part of `session` | Meaning |
| --- | --- |
| `send(text, wake=True)` | Gives the model a message that the user did not type |
| `interrupt()` | Stops the turn that runs, if any |
| `cwd` | The folder the session works in now: it can move to a worktree |
| `interactive` | False in `vibe -p`, where nobody answers and the process ends with the turn |
| `approval_policy` | The name of the policy in force now, such as `accept-edits` |
| `model` | The alias of the model the session is set to now |
| `thinking` | The thinking level the model works with now, such as `high` or `off` |
| `usage` | A `SessionUsage`: `context_tokens` of the last model call, the model's `context_window`, and `input_tokens`, `cached_input_tokens` and `output_tokens` of all calls. Without subagents |
| `todos` | The plan of the model's `todo` tool, as `Todo(text, status)` |
| `plan_limits` | How much of the user's Vibe plan is spent, as `PlanLimit(window, percent, resets_at)` for the `month` and the `week`. As the terminal last read it: at its start and after turns, once a minute at most. Empty without a plan |
| `shared` | A dictionary that all extensions have in common in this session, to tell each other something. It is gone when the session closes |
| `folder_trust(folder)` | `trusted`; `undecided`, when Vibe would ask about the folder at its start there; or `untrusted`, when the user said no or there is nothing to ask about. A git worktree without a decision of its own is `trusted` when its repository is |

An extension that starts another Vibe in a terminal nobody watches passes `--trust` when
`folder_trust` says `trusted`, and sets `VIBE_NO_TRUST_PROMPT=1`. Vibe then does not ask
about a folder that is not trusted; it leaves its configuration out, as `vibe -p` does.
With `VIBE_EXIT_ON_FAILURE=1` it does not wait for a reader when the session cannot start,
an API key is missing or its server ends: it prints the error and exits with code 1.

A message joins the turn that runs, also one that is about to end: the model then goes
on. When no turn runs it starts one. With `wake=False`, and always in `vibe -p`, it goes
into the history instead, for the next turn. Messages sent close together arrive
together. After `interrupt()`, a message waits for the turn to end and then starts a new
one.

`send` answers with a `concurrent.futures.Future`, which most extensions can ignore. It is
done once a turn or the history has the message, and fails when the message was lost, as
when the session closed first. An extension that must not lose a result keeps it until
then. Never call its `result()` on Vibe's event loop, which has to deliver the message:
use `add_done_callback`, which runs there, or `await asyncio.wrap_future(...)`. Do not
wait for it in a handler either, for the turn may wait for the handler.

Vibe stops an extension that would go on without the user. A message does not start a
turn, but waits in the history, when

- the user stopped a turn since their last message. `interrupt()` does not count.
- extensions sent 100 since the user's last message. `max_messages` under `[extensions]`
  in `~/.vibe/config.toml` changes the number; 0 is no limit. What joined or woke the
  agent together counts as one. A turn that runs then also gets no
  more; they follow when it ends.

The user gets a notice and goes on with a message of their own.

The model reads the text as it is. Say in it where it comes from.

`vibe.replaces_subagents = True` turns Vibe's own subagents off while the extension is
loaded. It is for an extension that brings its own.

## Asking a model

`session.complete` asks a model outside the conversation, for a second opinion, a summary
or a judgement. It can be any model of `session.models`, also one of another provider than
the session's:

```python
async def review(call, session):
    try:
        reply = await session.complete(
            call.arguments["plan"],
            model="chatgpt/gpt-6.2-sol",
            system="You review plans. Name the biggest risk.",
            thinking="high",
        )
    except ModelError as error:
        raise ToolError(str(error)) from error
    return reply.text
```

- `await` it in an `async` function, and call `.result()` in a plain one.
- `session.models` has those the user can pick in `/model`, each a `Model(alias, name,
  provider, thinking_levels, thinking)`. `model` is the `alias` of one. Without `thinking`
  it works with its own level.
- The model gets `system` and the prompt and nothing else: no history and no tools. The
  conversation does not change.
- `Reply` has the `text`, which can be empty, `complete`, which is false when the text was
  cut off, and `input_tokens`, `cached_input_tokens` and `output_tokens`.
- `on_text` gets the text written so far each time it grows. It runs on the event loop.
- `ModelError` says why there is no reply, for the user to read: a missing account, a spent
  limit, a provider that refuses.
- An `async` function that is cancelled takes its question back. A plain one has to call
  `cancel()` on what `complete` returned. A command has 60 seconds, which a model that
  thinks can need: let a tool ask, or a task.
- **The user pays for it, and the provider of the model gets the text.** Say so when that is
  another provider than the session's. It counts against the limits of a `vibe -p` run, but
  is not in `session.usage`.

## The terminal: dialogs, status line, panels, screens and cards

`session.ui` works from the same places as the parts above, also in Vibe's own subagents.

| Part of `session.ui` | Gives |
| --- | --- |
| `select(title, options, detail="")` | The option the user chose, or `None` |
| `confirm(title, detail="")` | `True` for yes |
| `input(title, detail="")` | The text the user typed, which may have several lines, or `None` |
| `set_status(text)` | A few words in the bottom line until they change; `None` takes them away |
| `set_panel(rows, title="")` | A panel beside the conversation until it changes; `None` takes it away |
| `show_call(call_id, card)` | How a tool call looks in the conversation; `None` goes back to Vibe's own look |
| `screen(title, tick=None)` | The whole terminal in place of the conversation, with its keys and clicks |
| `available` | Whether a terminal shows the dialogs and screens |

A dialog takes the place of the prompt. `await` it in an `async` function, and call
`.result()` in a plain one:

```python
colour = await session.ui.select("Which colour?", ["red", "green"])
sure = session.ui.confirm("Delete it?", detail="It cannot be undone.").result()
```

- The time limit of a handler, tool or command rests while its dialog waits. A `context`
  handler is the exception, so ask somewhere else.
- `None`, or `False` from `confirm`, is the answer when the user presses Esc and also when
  nobody can answer: in `vibe -p`, and after the session closed. So let it mean the safe
  choice.
- A dialog closes when the function that opened it ends, for example because the user
  stopped the turn. One opened by a task that outlives its function stays, until the
  session closes or `/reload`.
- Dialogs wait for each other, for Vibe's own questions, and for a user who is typing.

Each extension has one place in the bottom line. All together get 40 columns, and less in a
narrow terminal. `set_status` does nothing in a subagent. Set it in `session_start` to have
it there from the beginning.

### Rows

A panel and a screen show rows. Vibe draws them in the colors of the user's theme. All names
below come from `vibe.extensions`.

```python
rows = [
    "plain text",
    Line(["tests ", Span("failed", "bold error")], right="3 of 40"),
    Line("open the log", selected=True),
    Meter(0.35, "warning"),
]
```

- `Span(text, style)`: `style` has any of the words `bold`, `italic` and `underline`, and a
  color: `text`, `muted`, `accent`, `success`, `warning`, `error`, or one such as `#ffcc00`.
  `on` and a color give the background, as in `"bold text on error"`. Two more colors are
  made for that: `surface`, a little apart from the terminal's own, and `track`, the empty
  part of a bar.
- `Line(text, right="", selected=False, command=None)`: `right` stands at the right edge
  and stays whole when `text` has to be cut. `selected` marks the row as in Vibe's lists.
- `Meter(fraction, style="accent")`: a bar over the whole width.
- `bar([(0.4, "accent"), (0.1, "success")], width=24)`: the spans of a bar with several
  parts, to put in a `Line` beside other text. A part that is not 0 has at least one cell.
- A row is one line of text. Control characters are taken out, and an unknown style raises
  `ValueError` where you set it.

### Cards: the look of a tool call

```python
from vibe.extensions import Card, Diff, Line, Markdown, Span, bar

def deploy(call, session):
    title = [Span("[deploy]", "bold accent"), " to staging"]
    session.ui.show_call(call.call_id, Card(title, ["uploading"], background="surface"))
    log, changes = upload()
    done = Line([Span(" DONE ", "bold text on success"), " ", *bar([(1.0, "success")], 10)])
    session.ui.show_call(
        call.call_id,
        Card(title, [done], expanded=[done, Markdown(log), Diff(*changes, path="app.py")]),
    )
    return "deployed"
```

- `Card(title, rows=(), expanded=None, background="")`. Vibe puts its own mark before the
  title: it turns while the call runs, and shows whether it worked.
- `rows` always show. `expanded` takes their place after a click on the card or `Ctrl+O`;
  without it the result that the model reads shows there.
- A card has two more kinds of rows: `Markdown(text)`, drawn as the model's replies with
  their code blocks, and `Diff(old, new, path="", start_line=None)`, drawn as Vibe's edits.
  `start_line` is the line of the file where `old` begins, from 1.
- It is for any tool, not only the extension's own. A `tool_call` or `tool_result` handler
  has the `call_id` of Vibe's tools and those of MCP servers. When two extensions draw the
  same call the last one counts.
- It can change at any time, also after the call ended: a background job can show its end.
  Cards are saved with the session, and a resumed one and a fork show them. A card that
  changes all the time is saved when it has not changed for 2 seconds.
- A card changes nothing for the model. An error of the call always shows below the card.
- At most 200 rows, and 100,000 characters in one `Markdown` or `Diff`.
- Only Vibe's own terminal shows cards. `vibe -p` and editors do not.

### Panels

`session.ui.set_panel(rows)` shows the rows at the right of the conversation, below the
panels of other extensions. Call it again with all rows to change them.

- A row with `Line(..., command="tasks open 3")` runs that slash command at a click.
- Long texts wrap, unless the row has something at the right. The mouse wheel scrolls.
- A panel needs a terminal of 100 columns. A narrower one hides it, and it comes back
  with the room. Vibe has no key that hides panels: give yours a command with a shortcut.
- Like the status, it does nothing in a subagent and can start with `session_start`.
- Vibe sends only a panel that changed to the terminal. So a task that builds all rows
  again every second is a simple way to show something that has no event, such as
  `session.usage`.

### Screens

A screen is a loop over what the user does. Show all rows again after each event:

```python
def browse(args: str, session: SessionContext) -> CommandResult:
    chosen = 0
    with session.ui.screen("Files") as screen:
        for event in screen:
            match event:
                case Key("escape"):
                    break
                case Key("down"):
                    chosen = min(chosen + 1, len(files) - 1)
                case Key("up"):
                    chosen = max(chosen - 1, 0)
                case Key("enter"):
                    return CommandResult(f"Chose {files[chosen]}")
            first = max(0, chosen - screen.height + 1)
            screen.show([
                Line(name, selected=i == chosen) for i, name in enumerate(files)
            ][first:])
    return CommandResult()
```

In an `async` function, use `with` the same and `async for`.

| Event | Means |
| --- | --- |
| `Resize(width, height)` | The room for rows. Always the first event, so the first pass of the loop shows something |
| `Key(name, text)` | A key such as `a`, `space`, `enter`, `pageup`, `shift+tab` or `ctrl+x`. `text` is what it types. The mouse wheel is `up` and `down`, and a paste is `paste` with its text |
| `Click(row, column)` | A click, counted from 0 in the rows that `show` was given |
| `Tick()` | Nothing happened for `tick` seconds. For a screen that shows something live |

- What does not fit is cut off. Nothing wraps or scrolls by itself: choose the rows to
  show from `screen.height`.
- Ctrl+C always closes the screen, also when the extension hangs. The loop then ends.
  Ctrl+C, Ctrl+D, Ctrl+Y, Ctrl+Z and Ctrl+\ do not reach the extension. Esc does, so handle it.
- Like a dialog, a screen closes when the function that opened it ends, its time does not
  count, and without a terminal it is closed from the start, so that the loop never runs.
- A dialog opened over a screen, and an approval of the agent, show above it. The screen
  comes back after the answer. Of several screens the newest shows.
- The agent works on while a screen is open.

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
| `{"type": "set_tool_result", "index", "text"}` | This text alone for a tool result: an image in it goes too |
| `{"type": "set_reply", "index", "text"?, "arguments"?}` | Other text, or other arguments by tool call ID, for a reply |

Either all edits apply or none. An edit cannot remove the system prompt or separate
a tool call from its results, or leave a reply without text and tool calls.

Answer with the same edits for the same messages. A provider's prompt cache ends at
the first difference from the last request.

`event.purpose` is `"compaction"` when Vibe asks for a summary of the
conversation. After it, the history is the summary, and all indexes change. With a
`context` handler loaded, Vibe decides to compact by the size the provider reports
and not by the size of the history.

`EditMessages(edits, hold_compaction=True)` says that the extension keeps the context
small. Vibe then does not compact at its threshold, until a request goes out without
it: also when the handler fails or the extension is gone. Vibe still compacts on
`/compact`, when the model asks for it, and when the provider refuses a request as too
long. The footer and `/context` meanwhile count against all that the model takes, not
against the threshold, which does not apply.

## State

`session.state` is a dictionary in memory, dropped when the session closes and at
`/reload`. What the extension started on its own, such as a task or a thread, goes on
until its `session_end` handler stops it.

`session.entries` is saved in the session's folder. An entry is a JSON object that
is pinned to a place in the conversation: to the last message, or with
`call_id=...` to the tool call that made it. `entries()` returns those whose place
is still there. A rewind therefore hides what was saved after that point, and a
fork starts with what its history holds, without any work by the extension. What
other extensions edit of the request changes nothing about that. It is
empty until the first `context` event of the process, and a compaction hides every
entry made before it.

| Part of `session.entries` | Meaning |
| --- | --- |
| `entries()` | Those that belong to the conversation, in its order: `data`, the time `at` and the `index` of the message |
| `append(data, after=None, call_id=None)` | Saves one, pinned to the message with the index `after`, to the last one, or to a tool call |
| `view(messages)` | What `entries()` would be for other messages, such as the first ones |
| `names` | A name for each message, the same in every request, in a fork and after a restart |
| `seen_at(index)` | When the message was first sent, in seconds since the epoch |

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
- A tool or a command that Vibe cannot offer, such as one with a schema that is not
  JSON, keeps its extension from loading.
- A command has 60 seconds, not counting its dialogs and screens.
- `context` that fails 3 times in a row rests until the next turn.
- An extension that ends the process, blocks the event loop or leaks memory does so
  for every session of the process. Vibe cannot prevent that.
