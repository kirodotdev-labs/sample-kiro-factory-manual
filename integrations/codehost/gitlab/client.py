"""The `codehost` client on GitLab, for scripts: the read side through GitLab's REST API.

    from_config(cfg).checks_read(123)

A merge request's iid is the number. The token is `GITLAB_TOKEN` from the environment. It implements
what the shipped scripts read (`pr_detail` and `checks_read`); the other capabilities raise
NotImplementedError, and agents perform them through the `codehost-gitlab` skill.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

# GitLab job and pipeline statuses in the buckets the interface names.
_BUCKET = {"success": "pass", "passed": "pass", "failed": "fail", "canceled": "cancel", "canceling": "cancel",
           "skipped": "skipping", "manual": "skipping", "created": "pending", "pending": "pending",
           "running": "pending", "waiting_for_resource": "pending", "preparing": "pending",
           "scheduled": "pending"}
_STATE = {"opened": "open", "merged": "merged", "closed": "closed", "locked": "open"}


class GitLab:
    def __init__(self, slug: str, host: str = "gitlab.com", token: str | None = None):
        self.slug, self.host = slug, host
        self.token = token if token is not None else os.environ.get("GITLAB_TOKEN", "")

    def _get(self, path: str):
        url = f"https://{self.host}/api/v4/projects/{urllib.parse.quote(self.slug, safe='')}{path}"
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": self.token, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"GET {path.split('?')[0]}: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"GET {path.split('?')[0]}: {e.reason}")

    def pr_detail(self, number: int) -> dict:
        mr = self._get(f"/merge_requests/{int(number)}")
        status = mr.get("detailed_merge_status") or ""
        return {"number": mr["iid"], "state": _STATE.get(mr.get("state"), mr.get("state")),
                "isDraft": bool(mr.get("draft")),
                "headRefOid": mr.get("sha"), "headRefName": mr.get("source_branch"),
                "baseRefName": mr.get("target_branch"),
                "mergeable": "CONFLICTING" if mr.get("has_conflicts") else
                             "UNKNOWN" if status in ("checking", "unchecked", "preparing") else "MERGEABLE",
                "url": mr.get("web_url")}

    def checks_read(self, number: int) -> list[dict]:
        """The jobs of the head pipeline as {name, state, bucket}. No pipeline yet is an empty list."""
        mr = self._get(f"/merge_requests/{int(number)}")
        pipeline = mr.get("head_pipeline") or {}
        if not pipeline.get("id"):
            return []
        out, page = [], 1
        while True:
            jobs = self._get(f"/pipelines/{pipeline['id']}/jobs?per_page=100&page={page}")
            for j in jobs:
                bucket = _BUCKET.get(j.get("status"), "pending")
                if bucket == "fail" and j.get("allow_failure"):  # does not hold the MR back
                    bucket = "pass"
                out.append({"name": j["name"], "state": (j.get("status") or "").upper(), "bucket": bucket})
            if len(jobs) < 100:
                return out
            page += 1

    def _unsupported(self, *_a, **_k):
        raise NotImplementedError("not in the script client; agents use the codehost-gitlab skill")

    pr_open = pr_update = pr_ready = pr_comment = pr_reply = pr_resolve_thread = _unsupported
    checks_rerun = reviews_read = branch_push = _unsupported


def from_config(cfg: dict) -> GitLab:
    return GitLab(cfg["repo"]["slug"], cfg["integrations"]["codehost"].get("host") or "gitlab.com")
