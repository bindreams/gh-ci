"""GitHub's answers, with the fields gh-ci reads."""
from __future__ import annotations

from typing import Any


def run_json(run_id: int = 1000, *, name: str | None = "CI", sha: str = "a1", status: str = "completed",
             conclusion: str | None = "success", repo: str = "o/r", **more: Any) -> dict:
    return {"id": run_id, "name": name, "head_sha": sha, "status": status, "conclusion": conclusion,
            "run_attempt": 1,
            "html_url": f"https://github.com/{repo}/actions/runs/{run_id}", "head_repository": {"full_name": repo}, **more}


def job_json(job_id: int, name: str = "build", *, run_id: int = 1000, status: str = "completed",
             conclusion: str | None = "success", **more: Any) -> dict:
    return {"id": job_id, "name": name, "run_id": run_id, "run_attempt": 1, "status": status,
            "conclusion": conclusion,
            "started_at": "S", "completed_at": "E", "html_url": f"job {job_id}", **more}


def suite_node(suite_id: int, run_id: int | None = None, *, workflow: str = "CI", status: str = "COMPLETED",
               conclusion: str | None = "SUCCESS", updated: str = "U") -> dict:
    run = None if run_id is None else {
        "databaseId": run_id, "url": f"https://github.com/o/r/actions/runs/{run_id}", "workflow": {"name": workflow}}
    return {"databaseId": suite_id, "status": status, "conclusion": conclusion, "updatedAt": updated, "workflowRun": run}


def check_node(check_id: int, name: str = "build", *, suite: dict, status: str = "COMPLETED",
               conclusion: str | None = "SUCCESS") -> dict:
    return {"__typename": "CheckRun", "databaseId": check_id, "name": name, "status": status, "conclusion": conclusion,
            "startedAt": "S", "completedAt": "E", "detailsUrl": "u", "checkSuite": suite}


def status_node(context: str, state: str) -> dict:
    return {"__typename": "StatusContext", "context": context, "state": state, "createdAt": "S", "targetUrl": "u"}


def commit_json(checks: list[dict] | None = None, suites: list[dict] | None = None, *,
                checks_next: str | None = None, suites_next: str | None = None) -> dict:
    """The answer to the query for a commit's checks. A list left out was not asked for."""
    def page(nodes: list[dict], cursor: str | None) -> dict:
        return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": nodes}

    commit: dict = {"statusCheckRollup": {}}
    if checks is not None:
        commit["statusCheckRollup"]["contexts"] = page(checks, checks_next)
    if suites is not None:
        commit["checkSuites"] = page(suites, suites_next)
    return {"repository": {"object": commit}}
