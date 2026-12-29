"""What GitHub says about a target at one moment."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ghci.checks import fetch_workflow_tip_run
from ghci.github import Client, GitHubError, GitHubTransientError, field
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
    status: str  # a check's words, in lower case; a commit status's are translated
    conclusion: str | None
    state: State
    url: str | None
    started_at: str | None
    completed_at: str | None


@dataclass(frozen=True)
class Snapshot:
    commit: str
    runs: tuple[Run, ...]  # empty for a job, which does not wait for the rest of its run
    checks: tuple[Check, ...]


def fetch(target: ResolvedTarget, client: Client) -> Snapshot:
    """Raises EmptyTargetError if the target's branch does not exist."""
    match target:
        case PrTarget():
            return _fetch_pr(target, client)
        case RunTarget():
            run = client.get(_run_path(target, target.run_id, target.attempt), host=target.host)
            return _with_jobs(target, client, run, attempt=target.attempt)
        case JobTarget():
            job = client.get(f"{_actions(target)}/jobs/{target.job_id}", host=target.host)
            attempt = field(job, "run_attempt")
            run = client.get(_run_path(target, field(job, "run_id"), attempt), host=target.host)
            return Snapshot(commit=field(run, "head_sha"), runs=(), checks=(_job(job, _run(run, attempt)),))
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


def _with_jobs(target: RunTarget | WorkflowTarget, client: Client, answer: dict, attempt: int | None = None) -> Snapshot:
    """Read `answer` before the jobs: an attempt that has ended gets no more of them. `attempt` is the one the target
    names."""
    run = _run(answer, attempt)
    jobs_path = f"{_run_path(target, run.id, field(answer, 'run_attempt'))}/jobs?per_page=100"  # not a later re-run's
    jobs = client.get(jobs_path, host=target.host, paginate=True)
    return Snapshot(commit=field(answer, "head_sha"), runs=(run,),
                    checks=tuple(_job(job, run) for job in field(jobs, "jobs")))


def _run(answer: dict, attempt: int | None) -> Run:
    """`attempt`: the one its URL is to show; None for the latest."""
    url = field(answer, "html_url") + (f"/attempts/{attempt}" if attempt is not None else "")  # GitHub leaves it out
    return Run(id=field(answer, "id"), workflow_name=answer.get("name"), url=url,
               state=_state(field(answer, "status").lower(), _lower(answer.get("conclusion"))))


def _job(answer: dict, run: Run) -> Check:
    status, conclusion = field(answer, "status").lower(), _lower(answer.get("conclusion"))
    return Check(id=field(answer, "id"), name=field(answer, "name"), run=run, status=status, conclusion=conclusion,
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
  databaseId status conclusion updatedAt
  workflowRun { databaseId url workflow { name } }
}
""".strip()


def _fetch_pr(target: PrTarget, client: Client) -> Snapshot:
    pr = client.get(f"/repos/{target.owner}/{target.repo}/pulls/{target.pr_number}", host=target.host)
    commit = field(pr, "head", "sha")
    contexts, suites = _Pages(), _Pages()
    checks: list[Check] = []
    runs: _Runs = {}
    while contexts.more or suites.more:
        answer = client.graphql(
            _CHECKS_QUERY, host=target.host, owner=target.owner, repo=target.repo, oid=commit,
            contexts=contexts.more, contextsAfter=contexts.after, suites=suites.more, suitesAfter=suites.after)
        found = field(answer, "repository").get("object")
        if found is None:
            raise GitHubTransientError(f"GitHub's GraphQL API does not know commit {commit[:7]} yet")
        if contexts.more:
            rollup = found.get("statusCheckRollup")
            if rollup is not None:
                checks += [_check(node, runs) for node in contexts.add(field(rollup, "contexts"))]
            elif contexts.after is None:
                contexts.more = False  # nothing has reported on this commit
            else:
                raise GitHubTransientError(f"GitHub lost the checks of commit {commit[:7]} between two pages")
        if suites.more:
            for suite in suites.add(field(found, "checkSuites")):
                _suite_run(suite, runs)
    return Snapshot(commit=commit, runs=tuple(run for _, run in runs.values()), checks=tuple(checks))


class _Pages:
    """Where the reading of a GraphQL connection stands."""

    def __init__(self) -> None:
        self.after: str | None = None
        self.more = True

    def add(self, page: dict) -> list[dict]:
        """The page's nodes."""
        self.more = field(page, "pageInfo", "hasNextPage")
        if self.more:
            self.after = field(page, "pageInfo", "endCursor")
        nodes = field(page, "nodes")
        if None in nodes:
            raise GitHubError("GitHub's answer has an empty entry in nodes")
        return nodes


_Runs = dict[int, tuple[dict, Run]]  # by ID: the suite as first read, and its run


def _suite_run(suite: dict, runs: _Runs) -> Run | None:
    """The suite's workflow run, from `runs` or added to it; None if another app made the suite."""
    answer = suite.get("workflowRun")
    if answer is None:
        return None
    run_id = field(answer, "databaseId")
    # The first state read stays: a later one could say ended although an earlier page lacks the last job.
    if run_id not in runs:
        run = Run(id=run_id, workflow_name=(answer.get("workflow") or {}).get("name"), url=field(answer, "url"),
                  state=_state(field(suite, "status").lower(), _lower(suite.get("conclusion"))))
        runs[run_id] = suite, run
    first, run = runs[run_id]
    if first["status"] == "COMPLETED" and suite != first:
        raise GitHubTransientError(f"run {run_id} was started again while its checks were read")
    return run


def _check(node: dict, runs: _Runs) -> Check:
    kind = field(node, "__typename")
    if kind == "CheckRun":
        status, conclusion = field(node, "status").lower(), _lower(node.get("conclusion"))
        return Check(id=field(node, "databaseId"), name=field(node, "name"),
                     run=_suite_run(field(node, "checkSuite"), runs), status=status, conclusion=conclusion,
                     state=_state(status, conclusion), url=node.get("detailsUrl"), started_at=node.get("startedAt"),
                     completed_at=node.get("completedAt"))
    if kind == "StatusContext":
        name, word = field(node, "context"), field(node, "state").lower()
        status, conclusion = _COMMIT_STATUS.get(word, (word, None))
        return Check(id=name, name=name, run=None, status=status, conclusion=conclusion,
                     state=_state(status, conclusion), url=node.get("targetUrl"), started_at=node.get("createdAt"),
                     completed_at=None)
    return Check(id=kind, name=kind, run=None, status="unknown", conclusion=None, state=State.UNKNOWN, url=None,
                 started_at=None, completed_at=None)


def _lower(word: str | None) -> str | None:
    return word.lower() if word is not None else None
