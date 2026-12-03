"""Board client for GitLab issues, through the REST API (v4).

Used by script workers when `integrations.board.use` is "gitlab", and by `mcp_proxy.py`, which serves
the same operations to agents as MCP tools. The board is one project's issues that carry the scope
label (`boardId` is the project path, `scopeLabel` the label). The token is `GITLAB_TOKEN` in the
environment (sent as PRIVATE-TOKEN).

GitLab's issue update takes added labels, removed labels and the state in one request, so `update`
posts the comment first and then makes that one write: a crash leaves the record posted and the item
still claimed, which the janitor recovers.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

import factory_config

REPORTER = 20          # GitLab access level: can triage issues. Developer is 30.
STATES = {"open": "reopen", "reopened": "reopen", "closed": "close", "not_planned": "close"}


class BoardError(RuntimeError):
    pass


def _http(method: str, url: str, token: str, body: dict | None):
    """(parsed JSON, response headers) or raise BoardError with the status."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "PRIVATE-TOKEN": token, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            text = r.read().decode() or "null"
            return json.loads(text), dict(r.headers)
    except urllib.error.HTTPError as e:
        raise BoardError(f"gitlab {method} {url}: HTTP {e.code}: {e.read().decode()[:300]}")
    except urllib.error.URLError as e:
        raise BoardError(f"gitlab {method} {url}: {e.reason}")


def _person(user: dict | None) -> dict | None:
    login = (user or {}).get("username")
    return {"login": login, "name": (user or {}).get("name") or login} if login else None


class GitLabBoard:
    """BoardClient for GitLab issues. Construct with `from_config(cfg)`."""

    def __init__(self, *, project: str, scope_label: str, columns: dict[str, str],
                 host: str = "gitlab.com", bot_logins=(), team_logins=(), token: str | None = None,
                 http=None):
        self.project = project
        self.scope_label = scope_label
        self.columns = columns     # factory column -> label; an unmapped one is not recorded
        self.host = host
        self.bot_logins = frozenset(l.lower() for l in bot_logins)
        self.team_logins = frozenset(l.lower() for l in team_logins)
        self._token = token
        self._send = http or _http   # injectable for tests: (method, url, token, body) -> (json, headers)
        self._members: set[str] | None = None

    @classmethod
    def from_config(cls, cfg: dict) -> "GitLabBoard":
        b = "integrations.board"
        return cls(project=factory_config.get(cfg, f"{b}.boardId"),
                   scope_label=factory_config.get(cfg, f"{b}.scopeLabel"),
                   columns=factory_config.get(cfg, f"{b}.columns", {}, required=False),
                   host=factory_config.get(cfg, f"{b}.host", "gitlab.com", required=False),
                   bot_logins=factory_config.get(cfg, f"{b}.botLogins", [], required=False),
                   team_logins=factory_config.get(cfg, f"{b}.teamLogins", [], required=False))

    # ---- transport ----

    @property
    def _base(self) -> str:
        return f"https://{self.host}/api/v4/projects/{quote(self.project, safe='')}"

    def _call(self, method: str, path: str, body: dict | None = None, *, missing_ok: bool = False):
        token = self._token or os.environ.get("GITLAB_TOKEN", "")
        if not token:
            raise BoardError("GITLAB_TOKEN is not set")
        try:
            return self._send(method, f"{self._base}{path}", token, body)
        except BoardError as exc:
            if missing_ok and "HTTP 404" in str(exc):
                return None, {}
            raise

    def _pages(self, path: str) -> list:
        """Every item of a list endpoint: follows X-Next-Page until it is empty."""
        out, page = [], "1"
        sep = "&" if "?" in path else "?"
        while page:
            data, headers = self._call("GET", f"{path}{sep}per_page=100&page={page}")
            out += data or []
            page = {k.lower(): v for k, v in (headers or {}).items()}.get("x-next-page", "")
        return out

    @staticmethod
    def _iid(item) -> int:
        return int(item)   # a non-numeric id never reaches a path

    def _issue_path(self, item) -> str:
        return f"/issues/{self._iid(item)}"

    # ---- who is on the team ----

    def _member_logins(self) -> set[str]:
        if self._members is None:
            members = self._pages("/members/all")
            self._members = {m["username"].lower() for m in members
                             if m.get("access_level", 0) >= REPORTER and m.get("username")}
        return self._members

    def _trusted(self, user: dict | None) -> bool:
        """On the team: one of the factory's own usernames, then one of the instance's team logins when
        it names any, otherwise a project member with Reporter access or above. Other bots are not."""
        login = ((user or {}).get("username") or "").lower()
        if not login:
            return False
        if login in self.bot_logins:
            return True
        if self.team_logins:
            return login in self.team_logins
        return login in self._member_logins()

    # ---- records ----

    def _normalize(self, issue: dict, notes: list[dict] | None = None) -> dict:
        labels = [l if isinstance(l, str) else l.get("name") for l in issue.get("labels") or []]
        assignee = issue.get("assignee") or next(iter(issue.get("assignees") or []), None)
        return {
            "id": str(issue.get("iid")),
            "url": issue.get("web_url") or "",
            "title": issue.get("title") or "",
            "description": issue.get("description") or "",
            "labels": labels,
            "column": next((k for k, v in self.columns.items() if v in labels), None),
            "status": "closed" if issue.get("state") == "closed" else "open",
            "created": issue.get("created_at"),
            "updated": issue.get("updated_at"),
            "closed": issue.get("closed_at"),
            "assignee": _person(assignee),
            "requester": _person(issue.get("author")),
            "type": issue.get("issue_type") or issue.get("type") or "",
            "trusted": self._trusted(issue.get("author")),
            "comments": [{"id": str(n.get("id")), "author": _person(n.get("author")), "body": n.get("body") or "",
                          "created": n.get("created_at"), "updated": n.get("updated_at"),
                          "trusted": self._trusted(n.get("author"))}
                         for n in notes or [] if not n.get("system")],
        }

    # ---- BoardClient capabilities ----

    def list(self, *, status: str = "Open", updated_after: str | None = None) -> list[dict]:
        state = "closed" if status.strip().lower() == "closed" else "opened"
        query = {"state": state, "labels": self.scope_label}
        if updated_after:
            query["updated_after"] = updated_after
        return [self._normalize(i) for i in self._pages(f"/issues?{urlencode(query)}")]

    def get(self, item: str, *, comment_limit: int = 50) -> dict:
        """The item with every note (paged to the end, system notes dropped), whatever the limit."""
        issue, _ = self._call("GET", self._issue_path(item))
        notes = self._pages(f"{self._issue_path(item)}/notes?sort=asc&order_by=created_at")
        return self._normalize(issue, notes)

    def comment(self, item_id: str, body: str) -> None:
        self._call("POST", f"{self._issue_path(item_id)}/notes", {"body": body})

    def update_comment(self, item_id: str, comment_id: str, body: str) -> None:
        self._call("PUT", f"{self._issue_path(item_id)}/notes/{int(comment_id)}", {"body": body})

    def add_labels(self, item_id: str, labels: list[str]) -> None:
        if labels:
            self._call("PUT", self._issue_path(item_id), {"add_labels": ",".join(labels)})

    def remove_labels(self, item_id: str, labels: list[str]) -> None:
        if labels:
            self._call("PUT", self._issue_path(item_id), {"remove_labels": ",".join(labels)})

    def move(self, item_id: str, column: str) -> None:
        self.update(item_id, column=column)

    def close(self, item_id: str, reason_body: str, *, status: str = "closed") -> None:
        s = status.strip().lower().replace(" ", "_")
        if STATES.get(s) != "close":
            raise BoardError(f"close takes closed or not planned, not {status!r}")
        self.update(item_id, status=s, comment=reason_body)

    def create(self, title: str, body: str, labels: list[str]) -> dict:
        names = [self.scope_label, *labels]
        if "intake" in self.columns:
            names.append(self.columns["intake"])
        issue, _ = self._call("POST", "/issues", {"title": title, "description": body,
                                                  "labels": ",".join(dict.fromkeys(names))})
        return self._normalize(issue)

    def list_labels(self) -> list[dict]:
        return self._pages("/labels")

    def create_label(self, name: str, color: str = "#428BCA", description: str = "") -> dict:
        label, _ = self._call("POST", "/labels", {"name": name, "color": color, "description": description})
        return label

    def update(self, item_id: str, *, add_labels: list[str] | None = None,
               remove_labels: list[str] | None = None, column: str | None = None,
               status: str | None = None, comment: str | None = None) -> dict:
        event = None
        if status is not None:
            s = status.strip().lower().replace(" ", "_")
            if s not in STATES:
                raise BoardError(f"unknown status {status!r}: use open, closed or not planned")
            event = STATES[s]
        adds, removes = list(add_labels or []), []
        if column in self.columns:
            adds.append(self.columns[column])
            removes = [v for k, v in self.columns.items() if k != column]
        removes += list(remove_labels or [])   # the caller's, which carry the claim, come off with the rest
        adds = list(dict.fromkeys(adds))
        removes = [l for l in dict.fromkeys(removes) if l not in adds]
        if comment is not None:
            self.comment(item_id, comment)
        body = {}
        if adds:
            body["add_labels"] = ",".join(adds)
        if removes:
            body["remove_labels"] = ",".join(removes)
        if event:
            body["state_event"] = event
        if not body:
            return {"id": str(item_id)}
        issue, _ = self._call("PUT", self._issue_path(item_id), body)   # labels and state in one write
        return self._normalize(issue)


def from_config(cfg: dict) -> GitLabBoard:
    return GitLabBoard.from_config(cfg)
