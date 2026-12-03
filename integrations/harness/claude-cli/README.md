# Harness: claude-cli

Claude Code (`claude`) as the agent harness. Set it with `integrations.harness.use`; `kiro-cli` stays the
default. It covers each harness capability this way:

- `render` writes, per agent worker, `claude/<worker>/worker.json` (the context files and skills the
  worker loads, as bundle-relative paths, from `agent.template.json`) and `claude/<worker>/mcp.json`
  (`{"mcpServers": ...}`, each server `type: stdio`, which `--mcp-config` reads).
- `install` builds, under `<bundle>/claude/<worker>/`, what Claude Code loads: `context.md`, the worker's
  context files joined in order, and `.claude/skills/<name>/`, a copy of each of the worker's skill
  directories. It writes nothing outside the bundle, so it needs no `HOME` of its own.
- `command` runs `claude -p <instruction> --output-format stream-json --verbose --permission-mode
  bypassPermissions --setting-sources project --strict-mcp-config --mcp-config=<mcp.json>
  --append-system-prompt-file=<context.md> --add-dir=<worker dir>`. The instruction comes first because
  `--mcp-config` and `--add-dir` take several values and would take it as one.
  `--model` is added from the worker's `model` or the config's, `--max-turns` from `maxTurns`,
  `--max-budget-usd` from `maxBudgetUsd`, `--bare` when `bare` is true. `extraArgs` follow.
- `result` reads the stream: the assistant's text and each tool call (`[tool] Name detail`) become the text;
  an error result adds an `[error]` line. `credits` is `None` unless `creditsPerUsd` is set, then the last
  `result` event's `total_cost_usd` (a client-side estimate in USD, not a bill) times that factor.

## Isolation

- Skills come only from `--add-dir`; context only from the appended prompt file; MCP servers only from
  `--mcp-config` with `--strict-mcp-config`; settings only from the project (`--setting-sources project`).
- Claude Code still loads the running user's `~/.claude` memory (`CLAUDE.md`), skills and plugins. A host
  keeps them out by running the factory as its own OS user, with `CLAUDE_CONFIG_DIR` (listed in `ENV`, so
  runs keep it) set to a directory of the factory's own, or by setting `bare: true`.
- `bare: true` also skips hooks, auto memory and the project's `CLAUDE.md`, never reads a login (set
  `ANTHROPIC_API_KEY`, or a Bedrock, Vertex or Foundry credential), and does not announce skills to the
  model, so install appends each skill's name, description and path to `context.md` and the agent reads the body
  on need.
- The run uses `bypassPermissions`, which a headless run needs. What bounds it is the host (README,
  Security). Claude Code may refuse that mode as root outside a sandbox; run the factory as a normal user.

## Claude Code facts this relies on

Checked against code.claude.com/docs (cli-reference, headless, sub-agents, skills, env-vars,
agent-sdk/typescript) on 2026-12-03. The pages name versions up to v2.1.335 and give no single current
version; no `claude` was installed to run `--version`. Flags used: `-p`, `--output-format stream-json`
(needs `--verbose`), `--permission-mode`, `--setting-sources`, `--strict-mcp-config`, `--mcp-config`,
`--append-system-prompt-file`, `--add-dir`, `--model`, `--max-turns`, `--max-budget-usd`, `--bare`.
The `result` event has `subtype` (`success`, `error_max_turns`, `error_during_execution`,
`error_max_budget_usd`, ...), `is_error`, `result`, `total_cost_usd`. Not documented, so `command`
cannot rely on it: the process exit code for an error result. The runner treats non-zero as failure; check
that a turn that hits `--max-turns` exits non-zero on your version, or the run record reads `succeeded`
with an `[error]` line in its trace.

Workers run as the main session, not as subagents, so `.claude/agents/*.md` is unused. Subagent frontmatter
(`tools`, `mcpServers`, `skills`, `maxTurns`) is the format to use if a future worker needs a tool allowlist.

## Needs

A `claude` on `PATH` (or `binary` set) whose `-p` takes the flags above (`claude -p "say ok"` answers), and a
credential it reads headless: `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, or a cloud provider's.

```json
"integrations": { "harness": { "use": "claude-cli", "binary": "claude", "maxTurns": 200 } }
```
