# Harness: claude-cli

Claude Code as the agent harness, selected with `integrations.harness.use`. It covers each harness
capability this way:

- `render` writes, for each agent worker, `claude/<worker>/worker.json` (the worker's context files
  and skills, as bundle paths, from `agent.template.json`) and `claude/<worker>/mcp.json` (the
  renderer's MCP servers, each `type: stdio`, in the shape `--mcp-config` reads).
- `install` builds, under `<bundle>/claude/<worker>/`, the files Claude Code loads: `context.md`, the
  worker's context files joined in order, and `.claude/skills/<name>/`, a copy of each of its skills.
  It writes nothing outside the bundle.
- `command` runs `claude -p <instruction> --output-format stream-json --verbose --permission-mode
  bypassPermissions --setting-sources project --strict-mcp-config --mcp-config=<mcp.json>
  --append-system-prompt-file=<context.md> --add-dir=<worker dir>`. The instruction comes first because
  `--mcp-config` and `--add-dir` take several values. `--model`, `--max-turns` and `--max-budget-usd`
  are added from the config, and `--bare` when `bare` is true. `extraArgs` follow, and must not set
  `--output-format`, `--verbose` or `--permission-mode`.
- `result` reads that stream: the assistant's messages and tool calls become the text, and an error
  result adds an `[error]` line. The credits are the last `result` event's `total_cost_usd` times
  `creditsPerUsd`, and none when that is unset.

Claude Code also loads the running user's `~/.claude` (memory, skills, plugins) into every run. A host
keeps them out by running the factory as its own OS user, or with `CLAUDE_CONFIG_DIR` set to a
directory of the factory's own; `bare: true` skips them too, and needs `ANTHROPIC_API_KEY` or a cloud
provider's credentials, since it never reads a login.

The agent runs with every permission granted and no approval prompt, which a headless run needs. What
bounds it is the host: the user it runs as, the credentials in its environment and the network it can
reach (README, Security).

The worker host needs a `claude` on `PATH` (or `binary` set) whose `-p` takes the flags above
(`claude -p "say ok"` answers), and a credential it reads headless, such as `ANTHROPIC_API_KEY` or
`CLAUDE_CODE_OAUTH_TOKEN`.

```json
"integrations": { "harness": { "use": "claude-cli", "binary": "claude", "maxTurns": 200 } }
```
