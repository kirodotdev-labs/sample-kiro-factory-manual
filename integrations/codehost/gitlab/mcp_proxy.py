"""A stdio MCP server that gives agents the GitLab tools the `codehost-gitlab` skill names.

Started as `<python> mcp_proxy.py` with FACTORY_BUNDLE set. It reads `<bundle>/factory-config.json`
for the project (`repo.slug`) and host (`integrations.codehost.host`, default gitlab.com), and
authenticates with the GITLAB_TOKEN the host gives the run. Each tool is one GitLab call on the
configured project only: no tool takes a project, so an agent cannot reach another one. There is no
approve tool (the factory never approves) and no free-form GraphQL. `tool_catalog.json` is generated
from TOOLS: `python3 mcp_proxy.py --catalog > tool_catalog.json`.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL = "2024-11-05"
S, I, B, A = "string", "integer", "boolean", "array"

MR = ("merge_request_iid", I, "The merge request's iid.")
DISC = ("discussion_id", S, "The discussion (thread) id.")
PAGE = [("per_page", I, "Page size, up to 100."), ("page", I, "Page number.")]
# The one GraphQL document the proxy sends: each reviewer's review state, which REST does not show.
REVIEWERS_QUERY = (
    "query($path: ID!, $iid: String!) { project(fullPath: $path) { mergeRequest(iid: $iid) {"
    " reviewers { nodes { username mergeRequestInteraction { reviewState } } } } } }")


def tool(description, method, path, params, required=(), query=(), hook=None):
    """params: (name, type, description) tuples. A param named in `path` goes in the URL, one in
    `query` goes in the query string, the rest in the JSON body."""
    return {"description": description, "method": method, "path": path,
            "params": list(params), "required": list(required), "query": list(query), "hook": hook}


TOOLS: dict[str, dict] = {
    "create_merge_request": tool(
        "Open a merge request. draft=true prefixes the title with 'Draft: '.", "POST",
        "/projects/{project_id}/merge_requests",
        [("source_branch", S, "Head branch."), ("target_branch", S, "Base branch."), ("title", S, "Title."),
         ("description", S, "Body."), ("draft", B, "Open as a draft."),
         ("remove_source_branch", B, "Delete the source branch on merge.")],
        ["source_branch", "target_branch", "title"], hook="draft"),
    "update_merge_request": tool(
        "Edit a merge request's title or description, set draft true or false, or close or reopen it "
        "with state_event.", "PUT", "/projects/{project_id}/merge_requests/{merge_request_iid}",
        [MR, ("title", S, "New title."), ("description", S, "New body."),
         ("draft", B, "Set or clear draft status."), ("state_event", S, "close or reopen.")],
        ["merge_request_iid"], hook="draft"),
    "get_merge_request": tool(
        "Read a merge request: state, draft, head and base, merge status, labels, description, "
        "source_project_id and target_project_id.", "GET",
        "/projects/{project_id}/merge_requests/{merge_request_iid}", [MR], ["merge_request_iid"]),
    "get_merge_request_diffs": tool(
        "Read a merge request's changed files with their diffs.", "GET",
        "/projects/{project_id}/merge_requests/{merge_request_iid}/diffs", [MR, *PAGE],
        ["merge_request_iid"], query=["per_page", "page"]),
    "create_merge_request_note": tool(
        "Post a top-level comment on a merge request.", "POST",
        "/projects/{project_id}/merge_requests/{merge_request_iid}/notes",
        [MR, ("body", S, "Comment text.")], ["merge_request_iid", "body"]),
    "mr_discussions": tool(
        "List a merge request's discussions (threads) with their notes, authors, resolved flags and "
        "positions.", "GET", "/projects/{project_id}/merge_requests/{merge_request_iid}/discussions",
        [MR, *PAGE], ["merge_request_iid"], query=["per_page", "page"]),
    "create_merge_request_discussion_note": tool(
        "Reply in an existing discussion (thread).", "POST",
        "/projects/{project_id}/merge_requests/{merge_request_iid}/discussions/{discussion_id}/notes",
        [MR, DISC, ("body", S, "Reply text.")], ["merge_request_iid", "discussion_id", "body"]),
    "resolve_merge_request_thread": tool(
        "Resolve (resolved=true) or reopen a discussion.", "PUT",
        "/projects/{project_id}/merge_requests/{merge_request_iid}/discussions/{discussion_id}",
        [MR, DISC, ("resolved", B, "true to resolve.")], ["merge_request_iid", "discussion_id", "resolved"]),
    "get_merge_request_approval_state": tool(
        "Read approval rules and who approved. The review decision comes from `approved` on "
        "/approvals, returned here as approvals.", "GET",
        "/projects/{project_id}/merge_requests/{merge_request_iid}/approval_state", [MR],
        ["merge_request_iid"], hook="approvals"),
    "merge_merge_request": tool(
        "Merge once the pipeline succeeds (auto_merge true) or now. Branch protection and approval "
        "rules still decide.", "PUT", "/projects/{project_id}/merge_requests/{merge_request_iid}/merge",
        [MR, ("auto_merge", B, "Merge when the pipeline succeeds."), ("squash", B, "Squash commits."),
         ("sha", S, "Head SHA the merge must match."),
         ("should_remove_source_branch", B, "Delete the source branch.")], ["merge_request_iid"],
        hook="merge"),
    "list_pipelines": tool(
        "List pipelines, newest first; filter by sha or ref.", "GET", "/projects/{project_id}/pipelines",
        [("sha", S, "Commit SHA."), ("ref", S, "Branch or tag."), ("status", S, "Pipeline status."), *PAGE],
        query=["sha", "ref", "status", "per_page", "page"]),
    "list_pipeline_jobs": tool(
        "List a pipeline's jobs with status, allow_failure and web_url.", "GET",
        "/projects/{project_id}/pipelines/{pipeline_id}/jobs", [("pipeline_id", I, "Pipeline id."), *PAGE],
        ["pipeline_id"], query=["per_page", "page"]),
    "get_pipeline_job_output": tool(
        "Read a job's log.", "GET", "/projects/{project_id}/jobs/{job_id}/trace",
        [("job_id", I, "Job id.")], ["job_id"], hook="text"),
    "retry_pipeline_job": tool(
        "Re-run one job.", "POST", "/projects/{project_id}/jobs/{job_id}/retry", [("job_id", I, "Job id.")],
        ["job_id"]),
    "create_branch": tool(
        "Create a branch from a ref.", "POST", "/projects/{project_id}/repository/branches",
        [("branch", S, "New branch name."), ("ref", S, "Branch, tag or SHA to start from.")],
        ["branch", "ref"]),
    "push_files": tool(
        "Commit files to a branch through the API: files is a list of {file_path, content}; each is "
        "created or updated as needed. Never the default branch.", "POST",
        "/projects/{project_id}/repository/commits",
        [("branch", S, "Target branch."), ("commit_message", S, "Commit message."),
         ("files", A, "List of {file_path, content}."), ("start_branch", S, "Create the branch from this one.")],
        ["branch", "commit_message", "files"], hook="push"),
    "get_file_contents": tool(
        "Read a file at a ref; content is returned decoded.", "GET",
        "/projects/{project_id}/repository/files/{file_path}",
        [("file_path", S, "Path in the repository."), ("ref", S, "Branch, tag or SHA.")],
        ["file_path", "ref"], query=["ref"], hook="file"),
    "list_project_members": tool(
        "List project members including inherited ones, with username and access_level "
        "(30 Developer, 40 Maintainer, 50 Owner).", "GET", "/projects/{project_id}/members/all",
        [*PAGE], query=["per_page", "page"]),
    "get_merge_request_reviewers": tool(
        "Read each reviewer's username and review state (mergeRequestInteraction.reviewState, such as "
        "REQUESTED_CHANGES or APPROVED). Read-only.", "POST", "/graphql", [MR], ["merge_request_iid"],
        hook="reviewers"),
}


class ToolError(Exception):
    pass


def catalog() -> dict:
    tools = []
    for name, t in TOOLS.items():
        props = {n: {"type": ty, "description": d} for n, ty, d in t["params"]}
        props["files"] = props.get("files") and {**props["files"], "items": {
            "type": "object", "properties": {"file_path": {"type": S}, "content": {"type": S}},
            "required": ["file_path", "content"]}}
        props = {k: v for k, v in props.items() if v}
        tools.append({"name": name, "description": t["description"],
                      "inputSchema": {"type": "object", "properties": props, "required": t["required"]}})
    return {"tools": tools}


class Gitlab:
    def __init__(self, host: str, project: str, token: str):
        self.base = f"https://{host}"
        self.project, self.token = project, token

    def request(self, method, path, query=None, body=None, raw=False):
        url = self.base + path
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "PRIVATE-TOKEN": self.token, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                text = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ToolError(f"{method} {path.split('?')[0]}: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:500]}")
        except urllib.error.URLError as e:
            raise ToolError(f"{method} {path.split('?')[0]}: {e.reason}")
        if raw:
            return text
        return json.loads(text) if text.strip() else {}

    def call(self, name: str, args: dict):
        spec = TOOLS.get(name)
        if not spec:
            raise ToolError(f"unknown tool {name}")
        args = dict(args or {})
        if "project_id" in args:
            raise ToolError(f"{name}: project_id is not a parameter; every tool acts on the factory's project")
        missing = [r for r in spec["required"] if args.get(r) is None]
        if missing:
            raise ToolError(f"{name}: missing {', '.join(missing)}")
        hook = spec["hook"]
        if hook == "reviewers":
            unknown = set(args) - {"merge_request_iid"}
            if unknown:
                raise ToolError(f"{name}: unknown parameter {', '.join(sorted(unknown))}")
            return self.request("POST", "/api/graphql", body={"query": REVIEWERS_QUERY, "variables": {
                "path": self.project, "iid": str(int(args["merge_request_iid"]))}})
        args["project_id"] = self.project
        path, method = spec["path"], spec["method"]
        mr_path = "/projects/{project_id}/merge_requests/{merge_request_iid}"
        if hook == "draft":
            self._draft(args, mr_path)
        elif hook == "merge" and args.pop("auto_merge", False):
            args["merge_when_pipeline_succeeds"] = True
        elif hook == "push":
            self._push(args)
        names = {n for n, *_ in spec["params"]} | {"project_id", "actions", "merge_when_pipeline_succeeds"}
        unknown = set(args) - names
        if unknown:
            raise ToolError(f"{name}: unknown parameter {', '.join(sorted(unknown))}")
        enc = {k: urllib.parse.quote(str(v), safe="") for k, v in args.items()}
        full = "/api/v4" + path.format(**enc)
        query = {k: args[k] for k in spec["query"] if k in args}
        body = {k: v for k, v in args.items()
                if k not in query and "{" + k + "}" not in path and v is not None} if method != "GET" else None
        out = self.request(method, full, query or None, body, raw=hook == "text")
        if hook == "file":
            out["content"] = base64.b64decode(out.get("content", "")).decode("utf-8", "replace")
        elif hook == "approvals":
            out["approvals"] = self.request("GET", full.replace("/approval_state", "/approvals"))
        return out

    def _draft(self, args, mr_path):
        draft = args.pop("draft", None)
        if draft is None:
            return
        title = args.get("title")
        if title is None:
            iid = urllib.parse.quote(str(args["merge_request_iid"]), safe="")
            proj = urllib.parse.quote(args["project_id"], safe="")
            title = self.request("GET", f"/api/v4/projects/{proj}/merge_requests/{iid}")["title"]
        for prefix in ("Draft:", "draft:", "[Draft]", "(Draft)"):
            if title.startswith(prefix):
                title = title[len(prefix):].lstrip()
        args["title"] = ("Draft: " + title) if draft else title

    def _push(self, args):
        proj = urllib.parse.quote(args["project_id"], safe="")
        branch = args["branch"]
        actions = []
        for f in args.pop("files"):
            p = urllib.parse.quote(f["file_path"], safe="")
            try:
                self.request("GET", f"/api/v4/projects/{proj}/repository/files/{p}",
                             {"ref": args.get("start_branch") or branch})
                action = "update"
            except ToolError as e:
                if "HTTP 404" not in str(e):
                    raise
                action = "create"
            actions.append({"action": action, "file_path": f["file_path"], "content": f["content"]})
        args["actions"] = actions


def load() -> Gitlab:
    bundle = os.environ.get("FACTORY_BUNDLE")
    if not bundle:
        raise SystemExit("FACTORY_BUNDLE is not set")
    with open(os.path.join(bundle, "factory-config.json")) as f:
        cfg = json.load(f)
    token = os.environ.get("GITLAB_TOKEN", "")
    return Gitlab(cfg["integrations"]["codehost"].get("host") or "gitlab.com", cfg["repo"]["slug"], token)


def reply(msg_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": msg_id}
    msg.update({"error": error} if error else {"result": result})
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(gl, msg: dict):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return
    if method == "initialize":
        reply(mid, {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "codehost-gitlab", "version": "1"}})
    elif method == "ping":
        reply(mid, {})
    elif method == "tools/list":
        reply(mid, catalog())
    elif method == "tools/call":
        p = msg.get("params") or {}
        try:
            out = gl().call(p.get("name"), p.get("arguments"))
            text = out if isinstance(out, str) else json.dumps(out)
            reply(mid, {"content": [{"type": "text", "text": text}]})
        except (ToolError, KeyError, SystemExit) as e:
            reply(mid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
    else:
        reply(mid, error={"code": -32601, "message": f"method not found: {method}"})


def main() -> None:
    if "--catalog" in sys.argv:
        print(json.dumps(catalog(), indent=2))
        return
    cache = []

    def gl():
        if not cache:
            cache.append(load())
        return cache[0]

    for line in sys.stdin:
        if line.strip():
            try:
                handle(gl, json.loads(line))
            except json.JSONDecodeError:
                reply(None, error={"code": -32700, "message": "parse error"})


if __name__ == "__main__":
    main()
