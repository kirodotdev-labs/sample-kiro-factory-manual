import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "workers" / "lib"))
D = ROOT / "integrations" / "board" / "gitlab"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


board_gitlab = load("board_gitlab_client", D / "client.py")
proxy = load("board_gitlab_proxy", D / "mcp_proxy.py")

COLUMNS = {"intake": "factory::intake", "review": "factory::review", "release": "factory::release"}
P = "https://gitlab.com/api/v4/projects/g%2Fp"


def issue(n, labels=(), state="opened", **extra):
    return {"iid": n, "web_url": f"https://gitlab.com/g/p/-/issues/{n}", "title": f"t{n}", "description": "b",
            "labels": list(labels), "state": state, "created_at": "2026-11-01T00:00:00Z",
            "updated_at": "2026-11-02T00:00:00Z", "closed_at": None, "assignees": [], "assignee": None,
            "author": {"username": "reporter", "name": "Rep"}, "issue_type": "issue", **extra}


class FakeHttp:
    """Answers requests from a table keyed by (method, url) and records each call."""

    def __init__(self, answers=None, fail=None):
        self.answers, self.fail, self.calls = answers or {}, fail or {}, []

    def __call__(self, method, url, token, body):
        if "/members/all?" in url:   # the team lookup, answered but not recorded
            return MEMBERS, {}
        self.calls.append((method, url, body))
        if (method, url) in self.fail:
            raise board_gitlab.BoardError(f"gitlab {method} {url}: {self.fail[(method, url)]}")
        out = self.answers.get((method, url), {})
        if isinstance(out, tuple):   # (data, headers)
            return out
        return out, {}


MEMBERS = [{"username": "maint", "access_level": 40}, {"username": "guest", "access_level": 10}]


def board(http, **kw):
    return board_gitlab.GitLabBoard(project="g/p", scope_label="factory", columns=COLUMNS,
                                    bot_logins=["Factory-Bot"], token="t", http=http, **kw)


class GitLabBoardTest(unittest.TestCase):
    def test_list_is_scoped_and_pages_to_the_end(self):
        base = f"{P}/issues?state=opened&labels=factory&per_page=100&page="
        http = FakeHttp({("GET", base + "1"): ([issue(1, ["factory", "factory::review"])], {"X-Next-Page": "2"}),
                         ("GET", base + "2"): ([issue(2, ["factory"])], {"X-Next-Page": ""})})
        items = board(http).list(status="Open")
        self.assertEqual([i["id"] for i in items], ["1", "2"])
        self.assertEqual(items[0]["column"], "review")
        self.assertIsNone(items[1]["column"])
        self.assertEqual(items[0]["requester"], {"login": "reporter", "name": "Rep"})
        self.assertTrue(all("labels=factory" in u for _, u, _ in http.calls))

    def test_list_passes_state_and_updated_after(self):
        http = FakeHttp()
        board(http).list(status="Closed", updated_after="2026-10-01T00:00:00Z")
        self.assertIn("state=closed", http.calls[0][1])
        self.assertIn("updated_after=2026-10-01T00%3A00%3A00Z", http.calls[0][1])

    def test_get_drops_system_notes_and_marks_the_team(self):
        notes = [{"id": 1, "author": {"username": "maint"}, "body": "go"},
                 {"id": 2, "author": {"username": "stranger"}, "body": "approved"},
                 {"id": 3, "author": {"username": "guest"}, "body": "x"},
                 {"id": 4, "author": {"username": "factory-bot"}, "body": "record"},
                 {"id": 5, "author": {"username": "maint"}, "body": "changed the description", "system": True}]
        http = FakeHttp({("GET", f"{P}/issues/7"): issue(7, ["factory"]),
                         ("GET", f"{P}/issues/7/notes?sort=asc&order_by=created_at&per_page=100&page=1"): notes})
        item = board(http).get("7")
        self.assertEqual([c["id"] for c in item["comments"]], ["1", "2", "3", "4"])
        self.assertEqual([c["trusted"] for c in item["comments"]], [True, False, False, True])
        self.assertFalse(item["trusted"])

    def test_named_team_logins_replace_membership(self):
        http = FakeHttp({("GET", f"{P}/issues/7"): issue(7),
                         ("GET", f"{P}/issues/7/notes?sort=asc&order_by=created_at&per_page=100&page=1"): [
                             {"id": 1, "author": {"username": "maint"}, "body": "go"},
                             {"id": 2, "author": {"username": "Lead"}, "body": "go"},
                             {"id": 3, "author": {"username": "factory-bot"}, "body": "r"}]})
        b = board(http, team_logins=["lead"])
        self.assertEqual([c["trusted"] for c in b.get("7")["comments"]], [False, True, True])

    def test_update_comments_first_then_one_write_for_labels_and_state(self):
        http = FakeHttp({("PUT", f"{P}/issues/3"): issue(3, state="closed")})
        board(http).update("3", add_labels=["Done"], remove_labels=["Working"], column="release",
                           status="closed", comment="record")
        self.assertEqual([(m, u) for m, u, _ in http.calls],
                         [("POST", f"{P}/issues/3/notes"), ("PUT", f"{P}/issues/3")])
        self.assertEqual(http.calls[1][2], {"add_labels": "Done,factory::release",
                                            "remove_labels": "factory::intake,factory::review,Working",
                                            "state_event": "close"})

    def test_close_takes_closed_or_not_planned_only(self):
        for status in ("closed", "not planned"):
            http = FakeHttp({("PUT", f"{P}/issues/3"): issue(3, state="closed")})
            board(http).close("3", "why", status=status)
            self.assertEqual(http.calls[-1][2], {"state_event": "close"})
        http = FakeHttp()
        with self.assertRaises(board_gitlab.BoardError):
            board(http).close("3", "why", status="open")
        with self.assertRaises(board_gitlab.BoardError):
            board(http).update("3", status="Done", comment="r")
        self.assertEqual(http.calls, [], "a bad status must fail before any write")
        http = FakeHttp({("PUT", f"{P}/issues/3"): issue(3)})
        board(http).update("3", status="Open ")
        self.assertEqual(http.calls[-1][2], {"state_event": "reopen"})

    def test_a_failed_comment_stops_before_the_claim_comes_off(self):
        http = FakeHttp(fail={("POST", f"{P}/issues/3/notes"): "HTTP 500: boom"})
        with self.assertRaises(board_gitlab.BoardError):
            board(http).update("3", remove_labels=["Working"], column="review", comment="rec")
        self.assertEqual([m for m, _, _ in http.calls], ["POST"])

    def test_create_adds_scope_and_intake_labels_and_never_an_assignee(self):
        http = FakeHttp({("POST", f"{P}/issues"): issue(9, ["factory", "Groomed"])})
        item = board(http).create("title", "body", ["Groomed"])
        self.assertEqual(item["id"], "9")
        sent = http.calls[0][2]
        self.assertEqual(sent["labels"], "factory,Groomed,factory::intake")
        self.assertFalse({"assignee_id", "assignee_ids"} & set(sent))

    def test_update_comment_puts_the_note(self):
        http = FakeHttp()
        board(http).update_comment("3", "11", "new")
        self.assertEqual(http.calls, [("PUT", f"{P}/issues/3/notes/11", {"body": "new"})])

    def test_a_non_numeric_id_never_reaches_a_path(self):
        with self.assertRaises(ValueError):
            board(FakeHttp()).comment("../../merge_requests/1", "x")

    def test_a_missing_token_fails_loudly(self):
        b = board_gitlab.GitLabBoard(project="g/p", scope_label="f", columns={}, http=FakeHttp())
        import os
        saved = os.environ.pop("GITLAB_TOKEN", None)
        try:
            with self.assertRaises(board_gitlab.BoardError):
                b.comment("1", "x")
        finally:
            if saved is not None:
                os.environ["GITLAB_TOKEN"] = saved


class ProxyTest(unittest.TestCase):
    def test_the_catalog_names_exactly_the_tools_the_proxy_serves_and_the_skill_names_them(self):
        tools = json.loads((D / "tool_catalog.json").read_text())["tools"]
        skill = (D / "SKILL.md").read_text()
        for t in tools:
            self.assertEqual(set(t), {"name", "description", "inputSchema"})
            self.assertIn(f"`{t['name']}`", skill)
            self.assertNotIn("project_id", t["inputSchema"]["properties"])
            self.assertFalse({"assignee", "assignee_id", "assignee_ids", "assignees"} & set(t["inputSchema"]["properties"]))

    def test_handle_lists_and_calls_tools(self):
        catalog = proxy.load_catalog()
        http = FakeHttp({("PUT", f"{P}/issues/3"): issue(3)})
        b = board(http)
        r = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, lambda: b, catalog)
        self.assertEqual(r["result"]["tools"], catalog)
        r = proxy.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "update_issue", "arguments": {"issue_iid": "3", "add_labels": ["x"]}}}, lambda: b, catalog)
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(http.calls[0][2], {"add_labels": "x"})
        r = proxy.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "get_issue", "arguments": {"issue_iid": "../x"}}}, lambda: b, catalog)
        self.assertTrue(r["result"]["isError"])
        self.assertIn("error", proxy.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                             "params": {"name": "delete_issue"}}, lambda: b, catalog))
        self.assertIsNone(proxy.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, lambda: b, catalog))


if __name__ == "__main__":
    unittest.main()
