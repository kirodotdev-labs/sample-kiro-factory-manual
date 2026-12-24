"""The claude-cli harness: render, install, command and result, against a fake `claude` on PATH."""

import importlib.util
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
H = ROOT / "integrations" / "harness" / "claude-cli"

FAKE = """#!/usr/bin/env python3
import json, sys
argv = sys.argv[1:]
out = lambda e: print(json.dumps(e), flush=True)
out({"type": "system", "subtype": "init"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the board"},
     {"type": "tool_use", "name": "Bash", "input": {"command": "ls\\nmore"}}]}})
out({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done"}]}})
failed = "FAIL" in argv[1]
out({"type": "result", "subtype": "error_max_turns" if failed else "success", "is_error": failed,
     "result": "Done", "total_cost_usd": 0.5, "errors": []})
print("argv=" + json.dumps(argv), file=sys.stderr)
sys.exit(1 if failed else 0)
"""


def _load():
    spec = importlib.util.spec_from_file_location("claude_cli_harness", H / "client.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ClaudeCliHarnessTest(unittest.TestCase):
    def setUp(self):
        self.h = _load()
        self.tmp = Path(tempfile.mkdtemp())
        self.bundle = self.tmp / "bundle"
        (self.bundle / "modules" / "m").mkdir(parents=True)
        (self.bundle / "modules" / "m" / "a.md").write_text("alpha\n")
        (self.bundle / "modules" / "m" / "b.md").write_text("beta\n")
        (self.bundle / "skills" / "triage").mkdir(parents=True)
        (self.bundle / "skills" / "triage" / "SKILL.md").write_text(
            "---\nname: triage\ndescription: Sort the inbox\n---\nBody\n")
        (self.bundle / "skills" / "triage" / "notes.md").write_text("extra")
        b = str(self.bundle)
        self.workers = {"w": {"context": [{"path": f"{b}/modules/m/a.md", "chars": 6},
                                          {"path": f"{b}/modules/m/b.md", "chars": 5}],
                              "skills": [f"{b}/skills/triage/SKILL.md"]}}
        self.servers = {"board": {"command": "python3", "args": ["x.py"], "env": {"A": "1"}}}

    def _rendered(self, cfg=None):
        files = self.h.render(cfg or {}, bundle=str(self.bundle), workers=self.workers, mcp_servers=self.servers)
        for rel, text in files.items():
            (self.bundle / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.bundle / rel).write_text(text)
        return files

    def test_render_writes_the_worker_spec_and_mcp_config(self):
        files = self._rendered()
        self.assertEqual(sorted(files), ["claude/w/mcp.json", "claude/w/worker.json"])
        spec = json.loads(files["claude/w/worker.json"])
        self.assertEqual(spec["context"], ["modules/m/a.md", "modules/m/b.md"])
        self.assertEqual(spec["skills"], ["skills/triage/SKILL.md"])
        self.assertEqual(json.loads(files["claude/w/mcp.json"])["mcpServers"]["board"],
                         {"type": "stdio", "command": "python3", "args": ["x.py"], "env": {"A": "1"}})

    def test_install_joins_context_and_copies_skills(self):
        self._rendered()
        self.h.install({}, self.bundle, "w")
        self.assertEqual((self.bundle / "claude/w/context.md").read_text(), "alpha\n\nbeta\n")
        self.assertTrue((self.bundle / "claude/w/.claude/skills/triage/notes.md").is_file())
        self.h.install({"bare": True}, self.bundle, "w")
        text = (self.bundle / "claude/w/context.md").read_text()
        self.assertIn("- triage: Sort the inbox", text)

    def test_command_puts_the_instruction_first_and_isolates_the_run(self):
        argv = self.h.command({"maxTurns": 7, "extraArgs": ["--x"]}, bundle=self.bundle, worker="w",
                              instruction="do it", model="sonnet")
        self.assertEqual(argv[:3], ["claude", "-p", "do it"])
        root = self.bundle / "claude" / "w"
        for want in (f"--mcp-config={root}/mcp.json", f"--add-dir={root}", "--strict-mcp-config"):
            self.assertIn(want, argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "7")
        self.assertEqual(argv[-1], "--x")
        self.assertNotIn("--bare", argv)
        self.assertIn("--bare", self.h.command({"bare": True}, bundle=self.bundle, worker="w",
                                               instruction="i", model=None))

    def _run(self, instruction):
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        fake = bindir / "claude"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self._rendered()
        self.h.install({}, self.bundle, "w")
        argv = self.h.command({}, bundle=self.bundle, worker="w", instruction=instruction, model=None)
        env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
        return subprocess.run(argv, env=env, capture_output=True, text=True)

    def test_a_fake_claude_run_is_read_back(self):
        proc = self._run("go")
        self.assertEqual(proc.returncode, 0)
        out = self.h.result({"creditsPerUsd": 10}, proc.stdout)
        self.assertEqual(out["text"], "Reading the board\n[tool] Bash ls\nDone")
        self.assertEqual(out["credits"], 5.0)
        self.assertIsNone(self.h.result({}, proc.stdout)["credits"])

    def test_an_error_result_shows_in_the_text(self):
        proc = self._run("FAIL")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("[error] error_max_turns", self.h.result({}, proc.stdout)["text"])

    def test_result_survives_partial_and_garbage_output(self):
        self.assertEqual(self.h.result({}, "not json\n{\"type\": \"assistant\"")["text"], "")
        self.assertIsNone(self.h.result({"creditsPerUsd": 2}, "")["credits"])


if __name__ == "__main__":
    unittest.main()
