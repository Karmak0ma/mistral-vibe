# Your own themes

A theme is a file `~/.vibe/themes/<name>.toml`. It starts from one of Vibe's themes and
changes the colors it names. `/theme` lists it under the name of the file.

```toml
extends = "monokai"      # one of Vibe's themes; without it `auto`

[colors]
background = "#2c2e34"
primary = "#76cce0"

[blocks]
user = "#313b42"
tool = "#3c4c43"
tool_error = "#523c45"
```

Two lines are enough to give one of Vibe's themes blocks: `[blocks]` and, for example,
`user = "#313b42"`.

An edit of the file shows after `/theme` (`Esc` leaves the picker) or `/reload`. A color is
`"#rrggbb"`. Vibe says which settings are wrong and leaves only those out. A file
that is not valid TOML, that has the name of one of Vibe's themes, or that extends an unknown
one does not load.

## `[blocks]`: tell the parts of a conversation apart

Each is the background of one kind of entry. One that is left out stays on the plain
background, as in all of Vibe's themes.

| Color | What it is behind |
|---|---|
| `user` | Your messages, also the one pinned at the top |
| `assistant` | The answers of the model |
| `thinking` | Its thinking |
| `tool` | A tool call that ended well |
| `tool_running` | A tool call that runs; without it `tool` |
| `tool_error` | A tool call that failed; without it `tool` |

`user_text` and `thinking_text` are the colors of the text itself, and `thinking_italic = true`
makes thinking italic. `tool_title` is the color of what a call did (`Read`, `[bash]`), and
`tool_detail` that of what follows it (`45 lines from app.py`).

A tool call with a background has a blank row of it above its title and below its last line.

The rows of a diff and a card of an extension with a background of its own keep theirs. Calls
that are folded into one line, as without `transcript_preview_lines`, get no block until the
line is opened.

## `[markdown]` and `[syntax]`: answers and code

Without these, the colors of answers and code follow from `[colors]`, mixed with white (black in
a light theme). A color here shows exactly as it is written.

- `[markdown]`: `heading`, `strong`, `code` (inline), `link`, `list` (bullets and numbers),
  `table_header` and `fence` (the box around code). `code_bold = false` takes the bold off inline
  code, and `quote_italic = true` makes quotes italic.
- `[syntax]`: `comment`, `keyword`, `function`, `class`, `builtin`, `string`, `number`,
  `constant`, `variable`, `operator`, `decorator`, `tag` and `attribute`. A token with a color here
  is neither bold nor italic, and an operator that is a word, like `or`, has the color of `keyword`.

## `[colors]`: the rest of the screen

`background`, `foreground`, `primary`, `secondary`, `accent`, `success`, `warning`, `error`,
`surface` (boxes), `border`, `selection`, `scrollbar`, `muted` (secondary text, such as the output
of a command), `input_border` (the lines of the input box, without it `border`) and `prompt` (the
`>` in it and before your messages).

- `prompt_mark = false` leaves that `>` out. The input box still shows `!` and `/` when you type a
  shell command or a slash command.
- After a change of `background`, `foreground` or `primary`, `surface`, `border`, `selection` and
  `scrollbar` follow from them unless the file has them too. The background also decides whether
  the theme is a dark one.
- `auto`, `ansi-dark` and `ansi-light` use the colors and the background of your terminal. To
  set `background`, extend another theme.
