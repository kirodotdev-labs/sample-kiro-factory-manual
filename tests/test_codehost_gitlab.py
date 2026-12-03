"""The GitLab code host integration: its catalog matches its proxy, and the proxy speaks MCP."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
D = ROOT / "integrations" / "codehost" / "gitlab"


def load(name):
    spec = importlib.util.spec_from_file_location(f"gitlab_{name}", D / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GitlabCodehostTest(unittest.TestCase):
    def test_catalog_is_generated_from_the_proxy(self):
        self.assertEqual(json.loads((D / "tool_catalog.json").read_text()), load("mcp_proxy").catalog())

    def test_skill_names_every_tool(self):
        skill = (D / "SKILL.md").read_text()
        for name in load("mcp_proxy").TOOLS:
            self.assertIn(f"`{name}`", skill)

    def test_proxy_lists_tools_over_stdio(self):
        bundle = tempfile.mkdtemp()
        (Path(bundle) / "factory-config.json").write_text(json.dumps(
            {"repo": {"slug": "acme/app"}, "integrations": {"codehost": {"use": "gitlab"}}}))
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope", "arguments": {}}}]
        r = subprocess.run([sys.executable, str(D / "mcp_proxy.py")], input="\n".join(map(json.dumps, msgs)),
                           capture_output=True, text=True, env={**os.environ, "FACTORY_BUNDLE": bundle}, timeout=30)
        out = [json.loads(line) for line in r.stdout.splitlines()]
        self.assertEqual([m["id"] for m in out], [1, 2, 3])
        self.assertIn("create_merge_request", [t["name"] for t in out[1]["result"]["tools"]])
        self.assertTrue(out[2]["result"]["isError"])

    def _recording(self):
        proxy = load("mcp_proxy")
        gl = proxy.Gitlab("gitlab.example.com", "acme/app", "t")
        calls = []
        gl.request = lambda method, path, query=None, body=None, raw=False: calls.append(
            (method, path, query, body)) or {}
        return proxy, gl, calls

    def test_no_tool_takes_a_project_and_a_call_naming_one_is_refused(self):
        proxy, gl, calls = self._recording()
        for t in proxy.catalog()["tools"]:
            self.assertNotIn("project_id", t["inputSchema"]["properties"], t["name"])
        with self.assertRaises(proxy.ToolError):
            gl.call("get_merge_request", {"merge_request_iid": 1, "project_id": "other/project"})
        self.assertEqual(calls, [])
        gl.call("get_merge_request", {"merge_request_iid": 1})
        self.assertEqual(calls[0][1], "/api/v4/projects/acme%2Fapp/merge_requests/1")

    def test_there_is_no_approve_or_free_form_graphql_tool(self):
        proxy = load("mcp_proxy")
        self.assertFalse({"approve_merge_request", "execute_graphql"} & set(proxy.TOOLS))
        self.assertFalse(any("approve" in t["path"] for t in proxy.TOOLS.values()))
        skill = (D / "SKILL.md").read_text()
        self.assertNotIn("approve_merge_request", skill)
        self.assertNotIn("execute_graphql", skill)

    def test_reviewers_sends_only_the_fixed_query_for_the_configured_project(self):
        proxy, gl, calls = self._recording()
        gl.call("get_merge_request_reviewers", {"merge_request_iid": 7})
        method, path, _, body = calls[0]
        self.assertEqual((method, path), ("POST", "/api/graphql"))
        self.assertEqual(body, {"query": proxy.REVIEWERS_QUERY, "variables": {"path": "acme/app", "iid": "7"}})
        self.assertNotIn("mutation", proxy.REVIEWERS_QUERY)
        for bad in ({"merge_request_iid": 7, "query": "mutation { x }"}, {"merge_request_iid": "7) { x"}):
            with self.assertRaises((proxy.ToolError, ValueError)):
                gl.call("get_merge_request_reviewers", bad)
        self.assertEqual(len(calls), 1)

    def test_client_maps_a_merge_request_and_its_jobs(self):
        client = load("client").GitLab("acme/app", token="t")
        mr = {"iid": 7, "state": "opened", "draft": True, "sha": "abc", "source_branch": "f", "target_branch": "main",
              "has_conflicts": False, "detailed_merge_status": "mergeable", "web_url": "u", "head_pipeline": {"id": 9}}
        jobs = [{"name": "a", "status": "success"}, {"name": "b", "status": "failed", "allow_failure": True},
                {"name": "c", "status": "running"}]
        client._get = lambda path: jobs if "/jobs" in path else mr
        detail = client.pr_detail(7)
        self.assertEqual((detail["state"], detail["isDraft"], detail["mergeable"]), ("open", True, "MERGEABLE"))
        self.assertEqual([c["bucket"] for c in client.checks_read(7)], ["pass", "pass", "pending"])


if __name__ == "__main__":
    unittest.main()
