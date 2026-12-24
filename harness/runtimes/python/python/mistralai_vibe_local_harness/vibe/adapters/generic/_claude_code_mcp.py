"""The tool list Claude Code is started with, as an MCP server that runs nothing.

Vibe runs the tools. Claude Code only has to know their names, so that it accepts
a conversation that calls them. A call that reaches this server is refused.

Run as a script by Claude Code, so it uses the standard library only.
Ported from ``inert-mcp.mjs`` of https://github.com/earendil-works/pi-claude-code
(MIT, Copyright (c) 2026 Armin Ronacher).
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

_REFUSAL = "Denied: only Vibe runs tools."


def _answer(method: object, tools: object) -> dict[str, Any]:
    match method:
        case "initialize":
            return {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "vibe-tool-list", "version": "1"},
            }
        case "tools/list":
            return {"tools": tools}
        case "tools/call":
            return {"isError": True, "content": [{"type": "text", "text": _REFUSAL}]}
        case _:
            return {}


def main() -> None:
    tools = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if request.get("id") is None:
            continue
        answer = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": _answer(request.get("method"), tools),
        }
        sys.stdout.write(json.dumps(answer) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
