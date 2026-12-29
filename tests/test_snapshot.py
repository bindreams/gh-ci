from __future__ import annotations

from pathlib import Path

import graphql
import pytest
from answers import check_node, commit_json, job_json, run_json, status_node, suite_node

from ghci.github import GitHubError, GitHubTransientError
from ghci.snapshot import Check, Run, State, fetch
from ghci.target import JobTarget, PrTarget, RunTarget, WorkflowTarget

PR = PrTarget(owner="o", repo="r", host="github.com", pr_number=1)
RUN = RunTarget(owner="o", repo="r", host="github.com", run_id=1000)
JOB = JobTarget(owner="o", repo="r", host="github.com", run_id=1000, job_id=7)
WORKFLOW = WorkflowTarget(owner="o", repo="r", host="github.com", workflow_path="ci.yml", branch="main")


def _pr(fake_gh, *answers: dict, sha: str = "a1") -> None:
    fake_gh.set_get("/repos/o/r/pulls/1", {"head": {"sha": sha}})
    fake_gh.queue_graphql(*answers)


# Pull requests =====


def test_same_named_checks_of_two_runs_are_two_checks(fake_gh):
    first, second = suite_node(1, 100), suite_node(2, 200)
    _pr(fake_gh, commit_json([check_node(11, suite=first, conclusion="FAILURE"), check_node(12, suite=second)],
                             [first, second]))
    checks = fetch(PR, fake_gh).checks
    assert [(c.id, c.name, c.state) for c in checks] == [(11, "build", State.FAILED), (12, "build", State.PASSED)]


def test_pr_checks_are_those_of_its_head_commit(fake_gh):
    _pr(fake_gh, commit_json([], []), sha="abc")
    assert fetch(PR, fake_gh).commit == "abc"
    assert fake_gh.graphql_calls[0]["variables"]["oid"] == "abc"


def test_every_page_asks_for_the_same_commit_and_nothing_twice(fake_gh):
    suite = suite_node(1, 100)
    _pr(fake_gh,
        commit_json([check_node(11, "a", suite=suite)], [suite], checks_next="C1", suites_next="S1"),
        commit_json([check_node(12, "b", suite=suite)], [suite_node(2, 200)], checks_next="C2"),
        commit_json([check_node(13, "c", suite=suite)]))
    snapshot = fetch(PR, fake_gh)
    assert [c.name for c in snapshot.checks] == ["a", "b", "c"]
    assert [r.id for r in snapshot.runs] == [100, 200]
    asked = [c["variables"] for c in fake_gh.graphql_calls]
    assert [v["oid"] for v in asked] == ["a1"] * 3
    assert [(v["contexts"], v["contextsAfter"], v["suites"], v["suitesAfter"]) for v in asked] == [
        (True, None, True, None), (True, "C1", True, "S1"), (True, "C2", False, "S1")]


def test_run_that_ends_between_two_pages_is_still_unfinished(fake_gh):
    # Its last job may have been added to a page already read.
    before = suite_node(1, 100, status="IN_PROGRESS", conclusion=None)
    _pr(fake_gh,
        commit_json([check_node(11, "a", suite=before)], [before], checks_next="C1"),
        commit_json([check_node(12, "b", suite=suite_node(1, 100))]))
    snapshot = fetch(PR, fake_gh)
    assert [r.state for r in snapshot.runs] == [State.RUNNING]
    assert {c.run for c in snapshot.checks} == set(snapshot.runs)


def test_run_first_seen_without_its_job_keeps_that_state(fake_gh):
    other = suite_node(2, 200)
    _pr(fake_gh,
        commit_json([check_node(11, "a", suite=other)],
                    [suite_node(1, 100, status="IN_PROGRESS", conclusion=None), other], checks_next="C1"),
        commit_json([check_node(12, "b", suite=suite_node(1, 100))]))
    assert {r.id: r.state for r in fetch(PR, fake_gh).runs} == {100: State.RUNNING, 200: State.PASSED}


@pytest.mark.parametrize("rerun", [
    suite_node(1, 100, status="QUEUED", conclusion=None, updated="V"), suite_node(1, 100, updated="V"),
], ids=["started", "ended"])
def test_rerun_between_two_pages_is_worth_another_try(fake_gh, rerun):
    before = suite_node(1, 100)
    _pr(fake_gh,
        commit_json([check_node(11, "a", suite=before)], [before], checks_next="C1"),
        commit_json([check_node(12, "b", suite=rerun)]))
    with pytest.raises(GitHubTransientError, match="run 100"):
        fetch(PR, fake_gh)


def test_another_page_without_its_cursor_is_an_error(fake_gh):
    answer = commit_json([], [])
    answer["repository"]["object"]["checkSuites"]["pageInfo"]["hasNextPage"] = True
    _pr(fake_gh, answer)
    with pytest.raises(GitHubError, match="endCursor"):
        fetch(PR, fake_gh)


def test_checks_that_vanish_between_two_pages_are_worth_another_try(fake_gh):
    gone = commit_json()
    gone["repository"]["object"]["statusCheckRollup"] = None
    _pr(fake_gh, commit_json([status_node("ci/x", "SUCCESS")], [], checks_next="C1"), gone)
    with pytest.raises(GitHubTransientError):
        fetch(PR, fake_gh)


def test_run_without_jobs_is_a_run(fake_gh):
    _pr(fake_gh, commit_json([], [suite_node(1, 100, workflow="Slow", status="QUEUED", conclusion=None)]))
    snapshot = fetch(PR, fake_gh)
    assert [(r.id, r.workflow_name, r.state) for r in snapshot.runs] == [(100, "Slow", State.WAITING)]
    assert snapshot.checks == ()


def test_other_apps_checks_and_commit_statuses_belong_to_no_run(fake_gh):
    app = suite_node(1)
    _pr(fake_gh, commit_json([check_node(11, "lint", suite=app), status_node("ci/x", "PENDING")], [app]))
    snapshot = fetch(PR, fake_gh)
    assert [(c.id, c.name, c.run, c.state) for c in snapshot.checks] == [
        (11, "lint", None, State.PASSED), ("ci/x", "ci/x", None, State.WAITING)]
    assert snapshot.runs == ()


def test_commit_without_any_checks(fake_gh):
    answer = commit_json([], [])
    answer["repository"]["object"]["statusCheckRollup"] = None
    _pr(fake_gh, answer)
    assert fetch(PR, fake_gh).checks == ()


def test_commit_that_the_graphql_api_does_not_have_yet_is_worth_another_try(fake_gh):
    _pr(fake_gh, {"repository": {"object": None}})
    with pytest.raises(GitHubTransientError, match="a1"):
        fetch(PR, fake_gh)


@pytest.mark.parametrize("field", ["name", "status", "databaseId", "checkSuite"])
def test_missing_field_is_named(fake_gh, field):
    node = check_node(11, suite=suite_node(1, 100))
    node[field] = None
    _pr(fake_gh, commit_json([node], []))
    with pytest.raises(GitHubError, match=field):
        fetch(PR, fake_gh)


@pytest.mark.parametrize("checks, suites", [([None], []), ([], [None])], ids=["checks", "suites"])
def test_empty_entry_in_a_list_is_an_error(fake_gh, checks, suites):
    _pr(fake_gh, commit_json(checks, suites))
    with pytest.raises(GitHubError, match="nodes"):
        fetch(PR, fake_gh)


def test_every_field_is_kept_apart(fake_gh):
    suite = suite_node(1, 100)
    job = check_node(11, "build", suite=suite) | {"detailsUrl": "U", "startedAt": "S", "completedAt": "E"}
    status = status_node("ci/x", "ERROR") | {"targetUrl": "T", "createdAt": "C"}
    _pr(fake_gh, commit_json([job, status], [suite]))
    run = Run(id=100, workflow_name="CI", url="https://github.com/o/r/actions/runs/100", state=State.PASSED)
    assert fetch(PR, fake_gh).checks == (
        Check(id=11, name="build", run=run, status="completed", conclusion="success", state=State.PASSED, url="U",
              started_at="S", completed_at="E"),
        Check(id="ci/x", name="ci/x", run=None, status="completed", conclusion="failure", state=State.FAILED, url="T",
              started_at="C", completed_at=None))


def test_query_asks_for_everything_that_is_read(fake_gh):
    schema = graphql.build_schema((Path(__file__).parent / "github.graphql").read_text())
    app, suite = suite_node(1), suite_node(2, 100)
    checks = [check_node(11, suite=suite), check_node(12, "lint", suite=app), status_node("ci/x", "PENDING")]
    full = commit_json(checks, [app, suite, suite_node(3, 200, workflow="Slow", status="QUEUED", conclusion=None)])
    full["repository"]["object"]["__typename"] = "Commit"
    full["repository"]["object"]["statusCheckRollup"]["__typename"] = "StatusCheckRollup"

    class Server:
        """Gives only what the query selects."""
        get = staticmethod(fake_gh.get)

        def graphql(self, query, *, host, **variables):
            def field(source, info, **args):
                if info.field_name == "repository":
                    assert (args["owner"], args["name"]) == ("o", "r")
                if info.field_name == "object":
                    assert args == {"oid": "a1"}
                return source.get(info.field_name)
            result = graphql.graphql_sync(schema, query, full, variable_values=variables, field_resolver=field)
            assert result.errors is None
            return result.data

    _pr(fake_gh, full)
    assert fetch(PR, Server()) == fetch(PR, fake_gh)


# States =====


@pytest.mark.parametrize("status, conclusion, state", [
    *[(s, None, State.WAITING) for s in ("queued", "waiting", "requested", "pending")],
    ("in_progress", None, State.RUNNING),
    ("completed", "success", State.PASSED),
    *[("completed", c, State.FAILED) for c in ("failure", "timed_out", "action_required", "startup_failure")],
    ("completed", "cancelled", State.CANCELLED),
    *[("completed", c, State.SKIPPED) for c in ("skipped", "neutral", "stale")],
    ("completed", "new_word", State.UNKNOWN),
    ("completed", None, State.UNKNOWN),
    ("new_word", None, State.UNKNOWN),
])
def test_job_states(fake_gh, status, conclusion, state):
    fake_gh.set_get("/repos/o/r/actions/runs/1000", run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [job_json(7, status=status, conclusion=conclusion)]})
    [check] = fetch(RUN, fake_gh).checks
    assert (check.state, check.status, check.conclusion) == (state, status, conclusion)


@pytest.mark.parametrize("word, state", [
    ("SUCCESS", State.PASSED), ("FAILURE", State.FAILED), ("ERROR", State.FAILED), ("PENDING", State.WAITING),
    ("EXPECTED", State.EXPECTED), ("NEW_WORD", State.UNKNOWN),
])
def test_commit_status_states(fake_gh, word, state):
    _pr(fake_gh, commit_json([status_node("ci/x", word)], []))
    assert fetch(PR, fake_gh).checks[0].state is state


def test_check_of_an_unknown_type_is_unknown(fake_gh):
    _pr(fake_gh, commit_json([{"__typename": "NewThing"}], []))
    [check] = fetch(PR, fake_gh).checks
    assert (check.name, check.state) == ("NewThing", State.UNKNOWN)


# Runs, jobs and workflows =====


def test_run_with_its_jobs(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1000", run_json(status="in_progress", conclusion=None))
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [job_json(7), job_json(8, "test")]})
    snapshot = fetch(RUN, fake_gh)
    assert snapshot.commit == "a1"
    assert [(r.id, r.workflow_name, r.state) for r in snapshot.runs] == [(1000, "CI", State.RUNNING)]
    assert [(c.id, c.name, c.run) for c in snapshot.checks] == [
        (7, "build", snapshot.runs[0]), (8, "test", snapshot.runs[0])]


def test_earlier_attempt_of_a_run(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/2", run_json(run_attempt=2, conclusion="failure"))
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/2/jobs", {"jobs": [job_json(7, conclusion="failure")]})
    target = RunTarget(owner="o", repo="r", host="github.com", run_id=1000, attempt=2)
    snapshot = fetch(target, fake_gh)
    assert [c.state for c in snapshot.checks] == [State.FAILED]
    assert snapshot.runs[0].url == "https://github.com/o/r/actions/runs/1000/attempts/2"


def test_rerun_between_two_requests_does_not_mix_attempts(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1000", run_json(conclusion="failure"))
    fake_gh.set_get("/repos/o/r/actions/runs/1000/jobs", {"jobs": [job_json(8, status="queued", conclusion=None)]})
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [job_json(7, conclusion="failure")]})
    assert [c.id for c in fetch(RUN, fake_gh).checks] == [7]


def test_job_belongs_to_its_own_run_and_attempt(fake_gh):
    # GitHub answers for the job's ID whatever run the URL names.
    fake_gh.set_get("/repos/o/r/actions/jobs/7", job_json(7, run_id=5, run_attempt=2, conclusion="failure"))
    fake_gh.set_get("/repos/o/r/actions/runs/5/attempts/2", run_json(5, run_attempt=2, conclusion="failure"))
    [check] = fetch(JOB, fake_gh).checks
    assert check.run == Run(id=5, workflow_name="CI", url="https://github.com/o/r/actions/runs/5/attempts/2",
                            state=State.FAILED)


def test_job_does_not_wait_for_the_rest_of_its_run(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1", run_json(status="in_progress", conclusion=None))
    fake_gh.set_get("/repos/o/r/actions/jobs/7", job_json(7))
    snapshot = fetch(JOB, fake_gh)
    assert snapshot.runs == ()
    assert [(c.id, c.state, c.run.workflow_name) for c in snapshot.checks] == [(7, State.PASSED, "CI")]


def test_workflow_shows_the_run_of_the_branch_tip(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "tip"}})
    fake_gh.set_get("/repos/o/r/actions/workflows/ci.yml/runs", {"workflow_runs": [run_json(sha="tip")]})
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [job_json(7)]})
    snapshot = fetch(WORKFLOW, fake_gh)
    assert (snapshot.commit, [r.id for r in snapshot.runs], [c.id for c in snapshot.checks]) == ("tip", [1000], [7])


def test_workflow_whose_run_does_not_exist_yet(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "tip"}})
    fake_gh.set_get("/repos/o/r/actions/workflows/ci.yml/runs", {"workflow_runs": []})
    snapshot = fetch(WORKFLOW, fake_gh)
    assert (snapshot.commit, snapshot.runs, snapshot.checks) == ("tip", (), ())


@pytest.mark.parametrize("branch, runs, missing", [
    ({}, {"workflow_runs": []}, "commit"), ({"commit": {"sha": "tip"}}, {}, "workflow_runs"),
    ({"commit": {"sha": "tip"}}, {"workflow_runs": None}, "workflow_runs"),
])
def test_malformed_workflow_answer_is_named(fake_gh, branch, runs, missing):
    fake_gh.set_get("/repos/o/r/branches/main", branch)
    fake_gh.set_get("/repos/o/r/actions/workflows/ci.yml/runs", runs)
    with pytest.raises(GitHubError, match=missing):
        fetch(WORKFLOW, fake_gh)


def test_requests_go_to_the_targets_host_and_ask_for_full_pages(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1000", run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": []})
    fetch(RunTarget(owner="o", repo="r", host="git.corp", run_id=1000), fake_gh)
    assert {c["host"] for c in fake_gh.get_calls} == {"git.corp"}
    assert fake_gh.get_calls[-1] == {
        "path": "/repos/o/r/actions/runs/1000/attempts/1/jobs?per_page=100", "host": "git.corp", "paginate": True}
