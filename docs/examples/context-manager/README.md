# Context manager

The model compresses its own finished work. It gets labels on messages, a
`compress` tool that puts a summary it writes in place of a range, and a
`search_compressed` tool for what the summary left out. Repeated identical tool
results are dropped when it compresses, and it is reminded when the context
fills up.

One file, Python 3.12 or later, no dependencies. See
[Context tools](../../context-tools.md) for how it plugs in.

```toml
[[mcp_servers]]
name = "context"
transport = "stdio"
command = ["python3", "/path/to/context_manager.py"]
context_tool = "transform_context"

[tools.context_compress]
permission = "always"

[tools.context_search_compressed]
permission = "always"
```

Settings are environment variables, under `[mcp_servers.env]`:

| Variable | Default | Meaning |
|---|---|---|
| `CONTEXT_MANAGER_SOFT` | `0.35` | Share of the window at which the model is asked to compress |
| `CONTEXT_MANAGER_HARD` | `0.70` | Share at which it is told to |
| `CONTEXT_MANAGER_GAP` | `10` | Labelled messages between two reminders |
| `CONTEXT_MANAGER_PROTECTED` | `skill,todo` | Tools whose output a summary keeps word for word |

Sizes are estimates, at four characters a token, without tool definitions,
reasoning or images.

There is no command to undo a compression. Rewind to before it.
