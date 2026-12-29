"""What GitHub says about a target at one moment."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ghci.checks import fetch_workflow_tip_run
from ghci.github import Client, GitHubError, GitHubTransientError
from ghci.target import JobTarget, PrTarget, ResolvedTarget, RunTarget, WorkflowTarget


class State(Enum):
    EXPECTED = "expected"  # required, but nobody has reported it
    WAITING = "waiting"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"  # GitHub used a word gh-ci does not know


@dataclass(frozen=True)
class Run:
    """A workflow run."""
    id: int
    workflow_name: str | None  # None if GitHub could not read the workflow file
    url: str
    state: State


@dataclass(frozen=True)
class Check:
    """A job of a workflow run, another app's check, or a commit status."""
    id: int | str  # GitHub's ID, which is also the job's; a commit status has only its name
    name: str
    run: Run | None  # None for everything but jobs
    status: str  # GitHub's words, in lower case
    conclusion: str | None
    state: State
    url: str | None
    started_at: str | None
    completed_at: str | None


@dataclass(frozen=True)
class Snapshot:
    commit: str
    runs: tuple[Run, ...]  # those the target consists of: none for a job, which does not wait for the rest of its run
    checks: tuple[Check, ...]


def fetch(target: ResolvedTarget, client: Client) -> Snapshot:
    """Raises EmptyTargetError if the target's branch does not exist."""
    match target:
        case PrTarget():
            return _fetch_pr(target, client)
        case RunTarget():
            return _with_jobs(target, client, _fetch_run(target, client), attempt=target.attempt)
        case JobTarget():
            run = _fetch_run(target, client)
            job = client.get(f"{_actions(target)}/jobs/{target.job_id}", host=target.host)
            return Snapshot(commit=_field(run, "head_sha"), runs=(), checks=(_job(job, _run(run)),))
        case WorkflowTarget():
            tip, run = fetch_workflow_tip_run(target.owner, target.repo, target.workflow_path, branch=target.branch,
                                              host=target.host, gh_get=client.get)
            return Snapshot(commit=tip, runs=(), checks=()) if run is None else _with_jobs(target, client, run)


# States =====

_WAITING = frozenset({"queued", "waiting", "requested", "pending"})
_CONCLUSIONS = {
    "success": State.PASSED,
    "failure": State.FAILED,
    "timed_out": State.FAILED,
    "action_required": State.FAILED,
    "startup_failure": State.FAILED,
    "cancelled": State.CANCELLED,
    "skipped": State.SKIPPED,
    "neutral": State.SKIPPED,
    "stale": State.SKIPPED,
}
# A commit status has one word; these are a check's words for the same.
_COMMIT_STATUS = {
    "success": ("completed", "success"),
    "failure": ("completed", "failure"),
    "error": ("completed", "failure"),
}


def _state(status: str, conclusion: str | None) -> State:
    if status == "completed":
        return _CONCLUSIONS.get(conclusion or "", State.UNKNOWN)
    if status == "in_progress":
        return State.RUNNING
    if status == "expected":
        return State.EXPECTED
    return State.WAITING if status in _WAITING else State.UNKNOWN


# REST =====


def _actions(target: ResolvedTarget) -> str:
    return f"/repos/{target.owner}/{target.repo}/actions"


def _run_path(target: ResolvedTarget, run_id: int, attempt: int | None = None) -> str:
    return f"{_actions(target)}/runs/{run_id}" + (f"/attempts/{attempt}" if attempt is not None else "")


def _fetch_run(target: RunTarget | JobTarget, client: Client) -> dict:
    attempt = target.attempt if isinstance(target, RunTarget) else None
    return client.get(_run_path(target, target.run_id, attempt), host=target.host)


def _with_jobs(target: RunTarget | WorkflowTarget, client: Client, answer: dict, attempt: int | None = None) -> Snapshot:
    """`answer` was read before the jobs are: a run that had ended by then gets no more of them."""
    run = _run(answer)
    jobs = client.get(f"{_run_path(target, run.id, attempt)}/jobs?per_page=100", host=target.host, paginate=True)
    return Snapshot(commit=_field(answer, "head_sha"), runs=(run,),
                    checks=tuple(_job(job, run) for job in _field(jobs, "jobs")))


def _run(answer: dict) -> Run:
    return Run(id=_field(answer, "id"), workflow_name=answer.get("name"), url=_field(answer, "html_url"),
               state=_state(_field(answer, "status").lower(), _lower(answer.get("conclusion"))))


def _job(answer: dict, run: Run) -> Check:
    status, conclusion = _field(answer, "status").lower(), _lower(answer.get("conclusion"))
    return Check(id=_field(answer, "id"), name=_field(answer, "name"), run=run, status=status, conclusion=conclusion,
                 state=_state(status, conclusion), url=answer.get("html_url"), started_at=answer.get("started_at"),
                 completed_at=answer.get("completed_at"))


# GraphQL =====

# Asks for one commit by its hash: `commits(last: 1)` could be another commit on every page.
_CHECKS_QUERY = """
query($owner: String!, $repo: String!, $oid: GitObjectID!,
      $contexts: Boolean!, $contextsAfter: String, $suites: Boolean!, $suitesAfter: String) {
  repository(owner: $owner, name: $repo) {
    object(oid: $oid) {
      ... on Commit {
        statusCheckRollup {
          __typename
          contexts(first: 100, after: $contextsAfter) @include(if: $contexts) {
            pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on CheckRun {
                databaseId name status conclusion detailsUrl startedAt completedAt
                checkSuite { ...suite }
              }
              ... on StatusContext { context state targetUrl createdAt }
            }
          }
        }
        checkSuites(first: 100, after: $suitesAfter) @include(if: $suites) {
          pageInfo { hasNextPage endCursor }
          nodes { ...suite }
        }
      }
    }
  }
}
fragment suite on CheckSuite {
  databaseId status conclusion
  workflowRun { databaseId url workflow { name } }
}
""".strip()


def _fetch_pr(target: PrTarget, client: Client) -> Snapshot:
    pr = client.get(f"/repos/{target.owner}/{target.repo}/pulls/{target.pr_number}", host=target.host)
    commit = _field(pr, "head", "sha")
    contexts, suites = _Pages(), _Pages()
    while contexts.more or suites.more:
        answer = client.graphql(
            _CHECKS_QUERY, host=target.host, owner=target.owner, repo=target.repo, oid=commit,
            contexts=contexts.more, contextsAfter=contexts.after, suites=suites.more, suitesAfter=suites.after)
        found = _field(answer, "repository").get("object")
        if found is None:
            raise GitHubTransientError(f"GitHub's GraphQL API does not know commit {commit[:7]} yet")
        if contexts.more:
            rollup = found.get("statusCheckRollup")
            contexts.add(_field(rollup, "contexts") if rollup is not None else None)
        if suites.more:
            suites.add(_field(found, "checkSuites"))

    # A run is taken as first read: one that had ended by then gets no more jobs on the pages read later.
    runs: dict[int, Run] = {}
    checks = tuple(_check(node, runs) for node in contexts.nodes)
    for suite in suites.nodes:
        _suite_run(suite, runs)
    return Snapshot(commit=commit, runs=tuple(runs.values()), checks=checks)


class _Pages:
    """The nodes of a GraphQL connection, gathered page by page."""

    def __init__(self) -> None:
        self.nodes: list[dict] = []
        self.after: str | None = None
        self.more = True

    def add(self, page: dict | None) -> None:
        """`page` is None if the connection does not exist."""
        self.more = page is not None and _field(page, "pageInfo", "hasNextPage")
        if page is not None:
            nodes = _field(page, "nodes")
            if None in nodes:
                raise GitHubError("GitHub's answer has an empty entry in nodes")
            self.nodes += nodes
            self.after = page["pageInfo"].get("endCursor")


def _suite_run(suite: dict, runs: dict[int, Run]) -> Run | None:
    """The suite's workflow run, from `runs` or added to it; None if another app made the suite."""
    answer = suite.get("workflowRun")
    if answer is None:
        return None
    run_id = _field(answer, "databaseId")
    if run_id not in runs:
        runs[run_id] = Run(id=run_id, workflow_name=(answer.get("workflow") or {}).get("name"), url=_field(answer, "url"),
                           state=_state(_field(suite, "status").lower(), _lower(suite.get("conclusion"))))
    return runs[run_id]


def _check(node: dict, runs: dict[int, Run]) -> Check:
    kind = _field(node, "__typename")
    if kind == "CheckRun":
        status, conclusion = _field(node, "status").lower(), _lower(node.get("conclusion"))
        return Check(id=_field(node, "databaseId"), name=_field(node, "name"),
                     run=_suite_run(_field(node, "checkSuite"), runs), status=status, conclusion=conclusion,
                     state=_state(status, conclusion), url=node.get("detailsUrl"), started_at=node.get("startedAt"),
                     completed_at=node.get("completedAt"))
    if kind == "StatusContext":
        name, word = _field(node, "context"), _field(node, "state").lower()
        status, conclusion = _COMMIT_STATUS.get(word, (word, None))
        return Check(id=name, name=name, run=None, status=status, conclusion=conclusion,
                     state=_state(status, conclusion), url=node.get("targetUrl"), started_at=node.get("createdAt"),
                     completed_at=None)
    return Check(id=kind, name=kind, run=None, status="unknown", conclusion=None, state=State.UNKNOWN, url=None,
                 started_at=None, completed_at=None)


# Reading answers =====


def _field(answer: Any, *path: str) -> Any:
    """The value at `path`, which GitHub always gives."""
    for depth, name in enumerate(path, start=1):
        answer = answer.get(name) if isinstance(answer, dict) else None
        if answer is None:
            raise GitHubError(f"GitHub's answer has no {'.'.join(path[:depth])}")
    return answer


def _lower(word: str | None) -> str | None:
    return word.lower() if word is not None else None
