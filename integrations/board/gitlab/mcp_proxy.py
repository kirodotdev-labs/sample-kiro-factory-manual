"""A stdio MCP server that gives agents the board capabilities on GitLab.

Started as `<python> mcp_proxy.py` with FACTORY_BUNDLE set to the rendered bundle (and GITLAB_TOKEN
in the environment). It reads the bundle's factory-config.json and serves the operations in
tool_catalog.json from the integration's client, so the project and scope label come from the
config and an agent cannot name another project or set an assignee. Messages are newline-delimited
JSON-RPC 2.0 on stdin/stdout.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROTOCOL = "2024-11-05"


def _bundle_paths() -> None:
    bundle = Path(os.environ.get("FACTORY_BUNDLE") or HERE.parents[2])
    for p in (bundle / "scripts" / "lib", HERE):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))


def load_catalog() -> list[dict]:
    return json.loads((HERE / "tool_catalog.json").read_text())["tools"]


def dispatch(board, name: str, a: dict):
    """Run one catalog tool against a BoardClient-like `board`."""
    if name == "list_issues":
        return board.list(status="Closed" if a.get("state") == "closed" else "Open",
                          updated_after=a.get("updated_after"))
    if name == "get_issue":
        return board.get(a["issue_iid"])
    if name == "create_issue":
        return board.create(a["title"], a["description"], list(a.get("labels") or []))
    if name == "update_issue":
        return board.update(a["issue_iid"], add_labels=a.get("add_labels"), remove_labels=a.get("remove_labels"),
                            column=a.get("column"), status=a.get("status"), comment=a.get("comment"))
    if name == "create_issue_note":
        board.comment(a["issue_iid"], a["body"])
        return {"ok": True}
    if name == "update_issue_note":
        board.update_comment(a["issue_iid"], a["note_id"], a["body"])
        return {"ok": True}
    if name == "list_labels":
        return board.list_labels()
    if name == "create_label":
        return board.create_label(a["name"], a.get("color") or "#428BCA", a.get("description") or "")
    raise KeyError(name)


def handle(msg: dict, board_factory, catalog: list[dict]) -> dict | None:
    """The JSON-RPC response to one request, or None for a notification."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "board-gitlab", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": catalog}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in {t["name"] for t in catalog}:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        try:
            text, is_error = json.dumps(dispatch(board_factory(), name, args), indent=1), False
        except Exception as exc:   # a tool failure is a result the agent reads, not a protocol error
            text, is_error = f"{type(exc).__name__}: {exc}", True
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> None:
    _bundle_paths()
    catalog = load_catalog()
    cache = {}

    def board():
        if "b" not in cache:
            import factory_config   # the bundle's scripts/lib/
            # The bundle's scripts/integrations/board/<use>.py, the render's copy of client.py.
            cache["b"] = factory_config.integration_client(factory_config.load(), "board")
        return cache["b"]

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(json.loads(line), board, catalog)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
