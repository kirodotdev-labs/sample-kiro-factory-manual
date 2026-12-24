"""Claude Code (`claude`) as the factory's agent harness. See integrations/harness/KIND.md."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

DEFAULT_BINARY = "claude"
ENV = ("CLAUDE_CONFIG_DIR",)  # a host relocates ~/.claude with it, so the run must see it too
_TOOL_DETAIL = ("description", "command", "file_path", "path", "pattern", "url", "query")


def _dir(worker: str) -> str:
    return f"claude/{worker}"


def _rel(path: str, bundle: str) -> str:
    """A bundle path as bundle-relative."""
    return path[len(bundle) + 1:] if bundle and path.startswith(bundle + "/") else path


def render(cfg: dict, *, bundle: str, workers: dict[str, dict], mcp_servers: dict[str, dict]) -> dict[str, str]:
    """Per worker: worker.json (what it loads) and mcp.json (its MCP servers, for --mcp-config)."""
    template = json.loads((Path(__file__).resolve().parent / "agent.template.json").read_text())
    base = {k: v for k, v in template.items() if not k.startswith("_")}
    servers = {name: {"type": "stdio", "command": s["command"], "args": list(s.get("args", [])),
                      "env": dict(s.get("env", {}))} for name, s in sorted(mcp_servers.items())}
    files = {}
    for worker, load in sorted(workers.items()):
        spec = dict(base, context=[_rel(c["path"], bundle) for c in load.get("context", [])],
                    skills=[_rel(s, bundle) for s in load.get("skills", [])])
        files[f"{_dir(worker)}/worker.json"] = json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        files[f"{_dir(worker)}/mcp.json"] = json.dumps({"mcpServers": servers}, indent=2, sort_keys=True,
                                                       ensure_ascii=False) + "\n"
    return files


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        k, sep, v = line.partition(":")
        if sep and not line.startswith((" ", "\t")):
            out[k.strip()] = v.strip().strip("\"'")
    return out


def install(cfg: dict, bundle: Path, worker: str) -> None:
    """Build claude/<worker>/context.md and .claude/skills/ in the bundle, from worker.json. Rewritten
    on every run, and only under the factory's own directory."""
    root = bundle / _dir(worker)
    spec = json.loads((root / "worker.json").read_text())
    parts = [(bundle / rel).read_text().rstrip("\n") for rel in spec["context"]]
    skills_dir = root / ".claude" / "skills"
    shutil.rmtree(skills_dir, ignore_errors=True)
    index = []
    for rel in spec["skills"]:
        src = (bundle / rel).parent
        shutil.copytree(src, skills_dir / src.name)
        meta = _frontmatter((src / "SKILL.md").read_text())
        index.append(f"- {meta.get('name') or src.name}: {meta.get('description', '')} "
                     f"(read {skills_dir / src.name / 'SKILL.md'} before using it)")
    if cfg.get("bare") and index:  # bare mode does not tell the model which skills exist
        parts.append("# Skills\n\n" + "\n".join(index))
    root.mkdir(parents=True, exist_ok=True)
    (root / "context.md").write_text("\n\n".join(parts) + "\n")


def command(cfg: dict, *, bundle: Path, worker: str, instruction: str, model: str | None) -> list[str]:
    root = bundle / _dir(worker)
    argv = [cfg.get("binary") or DEFAULT_BINARY, "-p", instruction,
            "--output-format", "stream-json", "--verbose", "--permission-mode", "bypassPermissions",
            "--setting-sources", "project", "--strict-mcp-config", f"--mcp-config={root / 'mcp.json'}",
            f"--append-system-prompt-file={root / 'context.md'}", f"--add-dir={root}"]
    if cfg.get("bare"):
        argv.append("--bare")
    model = model or cfg.get("model")
    if model:
        argv += ["--model", model]
    if cfg.get("maxTurns"):
        argv += ["--max-turns", str(cfg["maxTurns"])]
    if cfg.get("maxBudgetUsd"):
        argv += ["--max-budget-usd", str(cfg["maxBudgetUsd"])]
    return argv + list(cfg.get("extraArgs", []))


def _tool_line(block: dict) -> str:
    args = block.get("input") if isinstance(block.get("input"), dict) else {}
    detail = next((str(args[k]).splitlines()[0][:120] for k in _TOOL_DETAIL if args.get(k)), "")
    return f"[tool] {block.get('name', '')} {detail}".rstrip()


def result(cfg: dict, stdout: str) -> dict:
    """Read stream-json: one event per line. Text is the assistant's text blocks with each tool call on
    its own line; an error result adds an [error] line. Credits come from the last `result` event."""
    lines: list[str] = []
    final: dict | None = None
    for raw in (stdout or "").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            final = event
        elif event.get("type") == "assistant":
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and (block.get("text") or "").strip():
                    lines.append(block["text"].strip())
                elif block.get("type") == "tool_use":
                    lines.append(_tool_line(block))
    final = final or {}
    if final.get("is_error") or str(final.get("subtype", "success")) != "success":
        why = "; ".join(str(e) for e in final.get("errors") or []) or str(final.get("result") or "")
        lines.append(f"[error] {final.get('subtype', 'error')}{': ' + why if why else ''}")
    text = "\n".join(lines).strip() or str(final.get("result") or "")
    cost, factor = final.get("total_cost_usd"), cfg.get("creditsPerUsd")
    credits = round(float(cost) * float(factor), 4) \
        if isinstance(cost, (int, float)) and isinstance(factor, (int, float)) and factor else None
    return {"text": text, "credits": credits}
