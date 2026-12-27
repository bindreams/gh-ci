from __future__ import annotations

import io

import pytest

from ghci.clock import FakeClock
from ghci.github import GitHubError, GitHubTransientError
from ghci.ignore import IgnoreRule
from ghci.target import PrTarget, RunTarget, WorkflowTarget
from ghci.colors import Palette
from ghci.watch import loop
from ghci.watch.retry import DeadlineReached, Retry


def run_watch(*, clock, interval, timeout, stderr, palette=Palette(False), gh_graphql_fn=None, **kwargs):
    retry = Retry(clock=clock, interval=interval, timeout=timeout, stderr=stderr, palette=palette)
    return loop.run_watch(retry=retry, gh_graphql_fn=gh_graphql_fn, **kwargs)


# Helpers =====


def _pr_meta(state="open", mergeable=True, mergeable_state="clean", head_sha="sha1"):
    meta = {"state": state, "mergeable": mergeable, "mergeable_state": mergeable_state}
    if head_sha is not None:
        meta["head"] = {"sha": head_sha}
    return meta


_SAME_AS_HEAD = object()


def _graphql_payload(nodes, *, has_next=False, end_cursor="X", head_sha="sha1",
                     pr_state="OPEN", suites=None, suites_has_next=False,
                     suites_end_cursor="S2", branch_tip=_SAME_AS_HEAD):
    commit = {"statusCheckRollup": {"contexts": {
        "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
        "nodes": nodes,
    }}}
    if suites is not None:
        commit["checkSuites"] = {
            "pageInfo": {"hasNextPage": suites_has_next, "endCursor": suites_end_cursor},
            "nodes": suites,
        }
    return {
        "repository": {
            "pullRequest": {
                "state": pr_state,
                "mergeable": "MERGEABLE",
                "headRefOid": head_sha,
                "headRef": {"target": {"oid": head_sha if branch_tip is _SAME_AS_HEAD else branch_tip}},
                "commits": {"nodes": [{"commit": commit}]},
            }
        }
    }


def _suite(*, status="QUEUED", conclusion=None, app_slug="github-actions",
           run_db_id=200, workflow="CI", with_workflow_run=True, runs=0):
    node = {
        "status": status, "conclusion": conclusion,
        "app": {"slug": app_slug}, "checkRuns": {"totalCount": runs},
    }
    node["workflowRun"] = (
        {"databaseId": run_db_id,
         "url": f"https://example.com/runs/{run_db_id}",
         "workflow": {"name": workflow}}
        if with_workflow_run else None
    )
    return node


def _node(name, *, status="COMPLETED", conclusion="SUCCESS", required=False, db_id=1):
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://example.com/{name}",
        "isRequired": required,
        "databaseId": db_id,
        "checkSuite": {
            "workflowRun": {
                "databaseId": 100,
                "url": "https://example.com/runs/100",
                "workflow": {"name": "CI"},
            }
        },
    }


def _status_context(name, *, state="EXPECTED", required=True):
    return {
        "__typename": "StatusContext",
        "context": name,
        "state": state,
        "targetUrl": None,
        "isRequired": required,
    }


def _run_watch_pr(fake_gh, *, interval=10.0, timeout=0.0, stalled_timeout=60.0,
                   ignore_rules=None, clock=None):
    clock = clock or FakeClock()
    stderr = io.StringIO()
    code, summary = run_watch(
        target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
        ignore_rules=ignore_rules or [],
        interval=interval,
        timeout=timeout,
        stalled_timeout=stalled_timeout,
        clock=clock,
        stderr=stderr,
        gh_get=fake_gh.gh_get,
        gh_graphql_fn=fake_gh.gh_graphql,
    )
    return code, summary, stderr.getvalue(), clock


# Initial snapshot exits =====


def test_initial_snapshot_already_green(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([_node("lint", conclusion="SUCCESS")]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 0
    assert "Passed: lint" in summary


def test_initial_snapshot_already_red(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([
        _node("ok", conclusion="SUCCESS", db_id=1),
        _node("bad", conclusion="FAILURE", db_id=2),
    ]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 3
    assert "Failed: bad" in summary


def test_initial_snapshot_all_skipped_exits_4(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([
        _node("a", conclusion="SKIPPED"),
        _node("b", conclusion="NEUTRAL"),
    ]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 4
    assert "no productive ci" in summary.lower()


def test_pr_closed_exits_4_immediately(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1",
                     _pr_meta(state="closed"))
    # No GraphQL call expected.
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 4
    assert "closed" in summary.lower()


def test_pr_dirty_exits_4_immediately(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1",
                     _pr_meta(mergeable=False, mergeable_state="dirty"))
    fake_gh.queue_graphql(_graphql_payload([]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 4
    assert "conflict" in summary.lower()


def test_pr_behind_exits_4_immediately(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1",
                     _pr_meta(mergeable_state="behind"))
    fake_gh.queue_graphql(_graphql_payload([]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 4
    assert "behind" in summary.lower()


# Fresh push: PR lags its branch, CI not registered yet =====


def test_no_checks_yet_waits_for_ci_to_register(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([]),
        _graphql_payload([]),
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)]),
        _graphql_payload([_node("build", status="COMPLETED", conclusion="SUCCESS")]),
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert "Passed: build" in summary


def test_no_checks_registered_exits_4_after_stalled_timeout(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[_graphql_payload([], head_sha="abcdef123") for _ in range(100)])
    code, summary, _, clock = _run_watch_pr(fake_gh, interval=10.0, stalled_timeout=60.0)
    assert code == 4
    assert "no productive ci" in summary.lower()
    assert "No checks registered for abcdef1 within 60s" in summary
    assert 60.0 < clock.now() <= 80.0


def test_pr_lagging_branch_tip_ignores_stale_head_checks(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        # PR still shows the old head, whose checks failed.
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new"),
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new"),
        # PR catches up; the new head's checks pass.
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)],
                         head_sha="new"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="new"),
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert "Passed: build" in summary


def _lagging_then_green_graphql(fake_gh):
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new"),
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)],
                         head_sha="new"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="new"),
    )


def test_pr_lagging_branch_tip_ignores_stale_conflict(fake_gh):
    fake_gh.queue_get(
        "/repos/o/r/pulls/1",
        _pr_meta(mergeable=False, mergeable_state="dirty", head_sha="old"),
        _pr_meta(head_sha="new"),
        _pr_meta(head_sha="new"),
    )
    _lagging_then_green_graphql(fake_gh)
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0


def test_pr_lagging_branch_tip_ignores_stale_behind(fake_gh):
    fake_gh.queue_get(
        "/repos/o/r/pulls/1",
        _pr_meta(mergeable_state="behind", head_sha="old"),
        _pr_meta(head_sha="new"),
        _pr_meta(head_sha="new"),
    )
    _lagging_then_green_graphql(fake_gh)
    code, _, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0


def test_conflict_held_while_graphql_head_lags_rest(fake_gh):
    fake_gh.queue_get(
        "/repos/o/r/pulls/1",
        _pr_meta(mergeable=False, mergeable_state="dirty", head_sha="new"),
        _pr_meta(head_sha="new"),
        _pr_meta(head_sha="new"),
    )
    _lagging_then_green_graphql(fake_gh)
    code, _, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0


def test_conflict_held_while_rest_head_unknown(fake_gh):
    fake_gh.queue_get(
        "/repos/o/r/pulls/1",
        _pr_meta(mergeable=False, mergeable_state="dirty", head_sha=None),
        _pr_meta(),
        _pr_meta(),
    )
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", conclusion="SUCCESS")]),
        _graphql_payload([_node("build", conclusion="SUCCESS")]),
    )
    code, _, _, clock = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert clock.now() == 5.0


def test_closed_while_lagging_exits_4(fake_gh):
    fake_gh.queue_get("/repos/o/r/pulls/1", _pr_meta(head_sha="old"),
                      _pr_meta(state="closed", head_sha="old"))
    fake_gh.queue_graphql(
        _graphql_payload([], head_sha="old", branch_tip="new"),
        _graphql_payload([], head_sha="old", branch_tip="new"),
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 4
    assert "closed" in summary.lower()


def test_initial_unknown_pr_head_with_known_tip_waits(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta(head_sha=None))
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha=None, branch_tip="new"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="new"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="new"),
    )
    code, _, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert "PR behind its branch" in stderr
    assert "PR synced — now watching SHA new" in stderr
    assert "New push" not in stderr


def test_lag_line_names_both_commits(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    _lagging_then_green_graphql(fake_gh)
    _, _, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert "PR shows old, branch is at new" in stderr


def test_push_after_a_lag_is_a_new_push(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    running = [_node("build", status="IN_PROGRESS", conclusion=None)]
    fake_gh.queue_graphql(
        _graphql_payload(running, head_sha="old", branch_tip="new"),
        _graphql_payload(running, head_sha="old", branch_tip="new"),
        _graphql_payload(running, head_sha="new"),
        _graphql_payload(running, head_sha="newer"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="newer"),
    )
    code, _, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert stderr.count("PR behind its branch") == 1
    assert stderr.count("PR synced — now watching SHA new\n") == 1
    assert stderr.count("New push — now watching SHA newer") == 1


def test_pr_synced_then_no_checks_exits_4_after_window(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new"),
        *[_graphql_payload([], head_sha="new") for _ in range(20)],
    )
    code, summary, _, clock = _run_watch_pr(fake_gh, interval=10.0, stalled_timeout=60.0)
    assert code == 4
    assert "No checks registered for new within 60s" in summary
    # The window starts when the PR synced (t=10), not when watch started.
    assert clock.now() == 80.0


def test_pr_with_deleted_branch_uses_pr_head(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    payload = _graphql_payload([_node("build", conclusion="SUCCESS")])
    payload["repository"]["pullRequest"]["headRef"] = None
    fake_gh.queue_graphql(payload)
    code, _, _, _ = _run_watch_pr(fake_gh)
    assert code == 0


def _job(name, *, status="completed", conclusion="success", run_id=5):
    return {"id": 1, "name": name, "status": status, "conclusion": conclusion,
            "html_url": "u", "run_id": run_id}


_RUNS = "/repos/o/r/actions/workflows/ci.yml/runs"


def _watch_workflow(fake_gh, *, interval=5.0, stalled_timeout=60.0, clock=None):
    clock = clock or FakeClock()
    code, summary = run_watch(
        target=WorkflowTarget(owner="o", repo="r", host="github.com",
                              workflow_path="ci.yml", branch="main"),
        ignore_rules=[], interval=interval, timeout=0.0, stalled_timeout=stalled_timeout,
        clock=clock, stderr=io.StringIO(),
        gh_get=fake_gh.gh_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    return code, summary, clock


def test_workflow_target_waits_for_run_on_branch_tip(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "new"}})
    fake_gh.queue_get(
        f"{_RUNS}?branch=main&head_sha=new&per_page=100",
        {"workflow_runs": []},
        {"workflow_runs": [{"id": 5, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "new"}]},
    )
    fake_gh.set_get("/repos/o/r/actions/runs/5/jobs", {"jobs": [_job("build")]})
    code, summary, _ = _watch_workflow(fake_gh)
    assert code == 0
    assert "Passed: build" in summary


def test_workflow_target_without_run_exits_4_after_window(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "new"}})
    fake_gh.set_get(f"{_RUNS}?branch=main&head_sha=new&per_page=100", {"workflow_runs": []})
    code, summary, clock = _watch_workflow(fake_gh, interval=10.0)
    assert code == 4
    assert "No checks registered for new within 60s" in summary
    assert clock.now() == 70.0


def test_workflow_run_without_jobs_yet_keeps_waiting(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "new"}})
    fake_gh.set_get(f"{_RUNS}?branch=main&head_sha=new&per_page=100",
                    {"workflow_runs": [{"id": 5, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "new",
                                        "status": "queued", "conclusion": None}]})
    fake_gh.queue_get("/repos/o/r/actions/runs/5/jobs",
                      *[{"jobs": []}] * 10, {"jobs": [_job("build")]})
    code, summary, clock = _watch_workflow(fake_gh, interval=10.0)
    assert code == 0
    assert clock.now() == 100.0


def test_workflow_run_startup_failure_exits_3(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "new"}})
    fake_gh.set_get(f"{_RUNS}?branch=main&head_sha=new&per_page=100",
                    {"workflow_runs": [{"id": 5, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "new",
                                        "status": "completed",
                                        "conclusion": "startup_failure"}]})
    fake_gh.set_get("/repos/o/r/actions/runs/5/jobs", {"jobs": []})
    code, summary, clock = _watch_workflow(fake_gh)
    assert code == 3
    assert clock.now() == 0.0


def test_workflow_run_completed_without_jobs_exits_4_immediately(fake_gh):
    fake_gh.set_get("/repos/o/r/branches/main", {"commit": {"sha": "new"}})
    fake_gh.set_get(f"{_RUNS}?branch=main&head_sha=new&per_page=100",
                    {"workflow_runs": [{"id": 5, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "new",
                                        "status": "completed", "conclusion": "success"}]})
    fake_gh.set_get("/repos/o/r/actions/runs/5/jobs", {"jobs": []})
    code, summary, clock = _watch_workflow(fake_gh)
    assert code == 4
    assert "no productive ci" in summary.lower()
    assert clock.now() == 0.0


def test_timeout_while_lagging_omits_stale_head_checks(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new")
        for _ in range(10)
    ])
    code, summary, stderr, _ = _run_watch_pr(fake_gh, interval=5.0, timeout=12.0)
    assert code == 7
    assert "build" not in summary
    assert "Watching run" not in stderr


def test_push_mid_watch_then_timeout_omits_stale_head_checks(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)],
                         head_sha="a"),
        *[_graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)],
                           head_sha="a", branch_tip="b")
          for _ in range(10)],
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0, timeout=12.0)
    assert code == 7
    assert "build" not in summary


def test_null_pr_head_while_lagging_keeps_waiting(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha="old", branch_tip="new"),
        _graphql_payload([_node("build", conclusion="FAILURE")],
                         head_sha=None, branch_tip="new"),
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)],
                         head_sha="new"),
        _graphql_payload([_node("build", conclusion="SUCCESS")], head_sha="new"),
    )
    code, _, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0


def test_completed_run_without_jobs_exits_4_immediately(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1234/jobs", {"jobs": []})
    fake_gh.set_get("/repos/o/r/actions/runs/1234",
                    {"id": 1234, "name": "CI", "status": "completed"})
    clock = FakeClock()
    code, summary = run_watch(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1234),
        ignore_rules=[], interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=clock, stderr=io.StringIO(),
        gh_get=fake_gh.gh_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    assert code == 4
    assert clock.now() == 0.0


def _watch_run(fake_gh, run, *jobs_responses, ignore_rules=()):
    fake_gh.set_get("/repos/o/r/actions/runs/1234", run)
    fake_gh.queue_get("/repos/o/r/actions/runs/1234/jobs", *jobs_responses)
    clock = FakeClock()
    code, summary = run_watch(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1234),
        ignore_rules=list(ignore_rules), interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=clock, stderr=io.StringIO(),
        gh_get=fake_gh.gh_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    return code, summary, clock


def test_run_target_without_jobs_yet_keeps_waiting(fake_gh):
    code, summary, clock = _watch_run(
        fake_gh, {"id": 1234, "name": "CI", "status": "queued", "conclusion": None},
        *[{"jobs": []}] * 10, {"jobs": [_job("build")]},
    )
    assert code == 0
    assert "Passed: build" in summary
    assert clock.now() == 100.0


def test_run_target_job_ignore_named_like_workflow_keeps_waiting(fake_gh):
    code, summary, _ = _watch_run(
        fake_gh, {"id": 1234, "name": "CI", "status": "queued", "conclusion": None},
        {"jobs": []}, {"jobs": [_job("CI"), _job("build")]},
        ignore_rules=[IgnoreRule(prefix="job", name="CI")],
    )
    assert code == 0
    assert "Passed: build" in summary


def test_run_target_startup_failure_exits_3(fake_gh):
    code, summary, clock = _watch_run(
        fake_gh, {"id": 1234, "name": "CI", "status": "completed",
                  "conclusion": "startup_failure"},
        {"jobs": []},
    )
    assert code == 3
    assert clock.now() == 0.0
    assert 'workflow "CI" startup_failure' in summary
    assert '--ignore workflow:CI' in summary


def test_only_ignored_checks_exits_4_after_window(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[_graphql_payload([_node("lint", conclusion="SUCCESS")])
                            for _ in range(20)])
    code, summary, _, clock = _run_watch_pr(
        fake_gh, interval=10.0, ignore_rules=[IgnoreRule(prefix="job", name="lint")],
    )
    assert code == 4
    assert "Only ignored checks registered for sha1 within 60s" in summary
    assert clock.now() == 70.0


def test_workflow_target_push_mid_watch_restarts_registration_wait(fake_gh):
    fake_gh.set_get(f"{_RUNS}?branch=main&head_sha=a&per_page=100",
                    {"workflow_runs": [{"id": 4, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "a"}]})
    fake_gh.queue_get("/repos/o/r/branches/main",
                      *[{"commit": {"sha": "a"}}] * 9, *[{"commit": {"sha": "b"}}] * 2)
    fake_gh.queue_get(
        f"{_RUNS}?branch=main&head_sha=b&per_page=100",
        {"workflow_runs": []},
        {"workflow_runs": [{"id": 5, "name": "CI", "head_repository": {"full_name": "o/r"}, "head_sha": "b"}]},
    )
    fake_gh.set_get("/repos/o/r/actions/runs/4/jobs",
                    {"jobs": [_job("build", status="in_progress", conclusion=None, run_id=4)]})
    fake_gh.set_get("/repos/o/r/actions/runs/5/jobs", {"jobs": [_job("build")]})
    code, summary = run_watch(
        target=WorkflowTarget(owner="o", repo="r", host="github.com",
                              workflow_path="ci.yml", branch="main"),
        ignore_rules=[], interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=FakeClock(), stderr=io.StringIO(),
        gh_get=fake_gh.gh_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    assert code == 0
    assert "Passed: build" in summary


# Looping =====


def test_loop_red_after_one_tick(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        # initial: in progress
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)]),
        # tick 1: failed
        _graphql_payload([_node("build", status="COMPLETED", conclusion="FAILURE")]),
    )
    clock = FakeClock()
    code, summary, stderr, _ = _run_watch_pr(fake_gh, interval=5.0, clock=clock)
    assert code == 3
    assert "Failed: build" in summary
    assert 'Job "build" failed' in stderr


def test_loop_green_after_one_tick(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)]),
        _graphql_payload([_node("build", status="COMPLETED", conclusion="SUCCESS")]),
    )
    code, summary, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert 'Job "build" green' in stderr


def test_timeout_exits_7(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # Always returns in-progress so we never exit naturally.
    fake_gh.queue_graphql(*[
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)])
        for _ in range(100)
    ])
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0, timeout=12.0, clock=clock)
    assert code == 7
    assert "In progress" in summary or "still" in summary.lower()


def test_required_check_stalls(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # Always returns the same expected required check.
    fake_gh.queue_graphql(*[
        _graphql_payload([_status_context("ci/external", state="EXPECTED", required=True)])
        for _ in range(100)
    ])
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, stalled_timeout=30.0, clock=clock,
    )
    assert code == 5
    assert "stalled" in summary.lower() or "not reported" in summary.lower()


def test_required_expected_not_stalled_while_upstream_build_runs(fake_gh):
    # Reported false positive, end to end: a needs:-gated required check
    # surfaces as an EXPECTED StatusContext and sits there for the whole
    # upstream build (slow macOS runners). While the build is in_progress the
    # run is making progress, so we must NOT exit 5 — we keep watching until
    # the gated check reports.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    building = _graphql_payload([
        _status_context("Test hole (darwin/amd64)", state="EXPECTED", required=True),
        _node("Build (darwin/amd64)", status="IN_PROGRESS", conclusion=None, db_id=1),
    ])
    done = _graphql_payload([
        _status_context("Test hole (darwin/amd64)", state="SUCCESS", required=True),
        _node("Build (darwin/amd64)", status="COMPLETED", conclusion="SUCCESS", db_id=1),
    ])
    # Build runs for many polls (well past the 30s stall window), then both the
    # build and the gated check report green.
    fake_gh.queue_graphql(*([building] * 12 + [done] * 6))
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, stalled_timeout=30.0, clock=clock,
    )
    assert code == 0, summary
    assert "stalled" not in summary.lower()
    assert "Passed" in summary


def test_orphan_required_stalls_after_run_goes_quiescent(fake_gh):
    # The fix must still catch a genuinely orphaned required check: once the
    # run goes quiescent (build done, nothing in_progress, nothing changing)
    # with the check still unreported, exit 5 fires.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    building = _graphql_payload([
        _status_context("orphan", state="EXPECTED", required=True),
        _node("build", status="IN_PROGRESS", conclusion=None, db_id=1),
    ])
    quiescent = _graphql_payload([
        _status_context("orphan", state="EXPECTED", required=True),
        _node("build", status="COMPLETED", conclusion="SUCCESS", db_id=1),
    ])
    fake_gh.queue_graphql(*([building] * 2 + [quiescent] * 40))
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, stalled_timeout=30.0, clock=clock,
    )
    assert code == 5, summary
    assert "Not reported (stalled): orphan" in summary
    assert "Passed: build" in summary


def test_ignored_failure_does_not_exit_3(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([
        _node("ok", conclusion="SUCCESS", db_id=1),
        _node("flaky", conclusion="FAILURE", db_id=2),
    ]))
    code, summary, _, _ = _run_watch_pr(
        fake_gh, ignore_rules=[IgnoreRule("job", "flaky")],
    )
    assert code == 0
    assert "Failed (ignored by --ignore): flaky" in summary


def test_initial_head_sha_falls_back_to_rest_when_graphql_null(fake_gh):
    # Regression: if the GraphQL rollup returns headRefOid: None on the
    # initial fetch, the loop must seed state.head_sha from the REST
    # head.sha (always present for an open PR). Otherwise a subsequent real
    # tick with the same SHA would either be missed as a push or
    # falsely flagged as one.
    rest_sha = "restsha1234567"
    fake_gh.set_get(
        "/repos/o/r/pulls/1",
        {
            "state": "open",
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"sha": rest_sha},
        },
    )
    fake_gh.queue_graphql(
        # Initial: GraphQL returns headRefOid: None (and an in-progress job
        # so we proceed into the loop).
        _graphql_payload(
            [_node("build", status="IN_PROGRESS", conclusion=None)],
            head_sha=None,
        ),
        # Tick 1: GraphQL surfaces the real SHA (matches REST). Job completes
        # green. This must NOT be reported as a push, because state
        # was seeded from REST at init.
        _graphql_payload(
            [_node("build", status="COMPLETED", conclusion="SUCCESS")],
            head_sha=rest_sha,
        ),
    )
    code, summary, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    # The regression's real assertion: no spurious push line was
    # emitted on tick 1, because state.head_sha was seeded from REST at
    # init time. (The resolution line now leads with the workflow run id
    # so the head SHA is not necessarily in stderr.)
    assert "New push" not in stderr


def test_push_event_emitted(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload(
            [_node("build", status="IN_PROGRESS", conclusion=None)],
            head_sha="oldsha1",
        ),
        # tick 1: same job, different head_sha → push
        _graphql_payload(
            [_node("build", status="IN_PROGRESS", conclusion=None)],
            head_sha="newsha2",
        ),
        # tick 2: now green
        _graphql_payload(
            [_node("build", status="COMPLETED", conclusion="SUCCESS")],
            head_sha="newsha2",
        ),
    )
    code, summary, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert "New push — now watching SHA" in stderr
    assert "force" not in stderr.lower()
    assert "newsha2"[:7] in stderr


# PR-target wording and summary groups =====


# Resolution line wording for PR targets
def test_s1_resolution_line_includes_run_id_when_actions_present(fake_gh):
    # PR has at least one actions check → resolution line includes the run id.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # Need to proceed into loop, then exit green. Single in-flight then green.
    fake_gh.queue_graphql(
        _graphql_payload(
            [_node("build", status="IN_PROGRESS", conclusion=None, db_id=1)],
            head_sha="abcdef0123456",
        ),
        _graphql_payload(
            [_node("build", status="COMPLETED", conclusion="SUCCESS", db_id=1)],
            head_sha="abcdef0123456",
        ),
    )
    code, _, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    # "Watching run 100 (in progress) on PR #1 in o/r"
    # (run id 100 comes from _node default workflowRun.databaseId=100;
    # status "in progress" comes from first CheckItem at resolution time.)
    assert "Watching run 100 (in progress) on PR #1 in o/r" in stderr


def test_s1_resolution_line_aggregates_status_across_jobs_in_same_run(fake_gh):
    # Two jobs in the SAME run: the first (by rollup order) is completed,
    # the second is still in_progress. The resolution line must report the
    # run as "(in progress)" — taking just the first item's status would
    # incorrectly say "(completed)".
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([
            _node("lint", status="COMPLETED", conclusion="SUCCESS", db_id=1),
            _node("test", status="IN_PROGRESS", conclusion=None, db_id=2),
        ]),
        # Tick 1: second job finishes green so we exit cleanly with code 0.
        _graphql_payload([
            _node("lint", status="COMPLETED", conclusion="SUCCESS", db_id=1),
            _node("test", status="COMPLETED", conclusion="SUCCESS", db_id=2),
        ]),
    )
    code, _, stderr, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0
    assert "Watching run 100 (in progress) on PR #1 in o/r" in stderr


def test_s1_resolution_line_uses_status_not_conclusion_when_completed(fake_gh):
    # The parenthesized text is the CheckItem's *status* (queued /
    # in_progress / completed), not its terminal conclusion. A completed
    # Actions check must render as "(completed)" — not "(success)".
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload(
            [_node("build", status="COMPLETED", conclusion="SUCCESS", db_id=1)],
            head_sha="abcdef0123456",
        ),
    )
    code, _, stderr, _ = _run_watch_pr(fake_gh)
    assert code == 0
    assert "Watching run 100 (completed) on PR #1 in o/r" in stderr
    assert "(success)" not in stderr


def test_s1_resolution_line_falls_back_to_sha_when_no_actions(fake_gh):
    # PR has no actions-kind check (e.g. only status contexts) →
    # fall back to the SHA-style line.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # Use a status context only (no actions); make it failed so we exit
    # quickly without needing more snapshots.
    sc_node = {
        "__typename": "StatusContext",
        "context": "external/ci",
        "state": "FAILURE",
        "targetUrl": None,
        "isRequired": False,
    }
    fake_gh.queue_graphql(_graphql_payload([sc_node], head_sha="deadbee1234567"))
    code, _, stderr, _ = _run_watch_pr(fake_gh)
    assert code == 3
    # Falls back to PR # + SHA (no run id available).
    assert "Watching PR #1 in o/r (head deadbee)" in stderr


# Stalled-check message format
def test_s2_stalled_message_quotes_name_and_uses_plan_wording(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[
        _graphql_payload([_status_context("ci/external", state="EXPECTED", required=True)])
        for _ in range(100)
    ])
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, stalled_timeout=60.0, clock=clock,
    )
    assert code == 5
    # The message must describe the actual trigger: the run went idle for the
    # window with the check still unreported (not "this check hasn't reported
    # in 60s" — it may have been unreported far longer).
    assert (
        'Required check "ci/external" still unreported after 60s with no CI '
        'progress — likely misconfigured.'
        in summary
    )
    # Result line is the short label, not the long one.
    assert "Result: required check stalled" in summary


# Include In progress group on red and stalled exits
def test_s5_red_exit_includes_in_progress_group(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # First snapshot already has a red and an in-flight non-ignored job.
    fake_gh.queue_graphql(_graphql_payload([
        _node("bad", status="COMPLETED", conclusion="FAILURE", db_id=1),
        _node("still-running", status="IN_PROGRESS", conclusion=None, db_id=2),
    ]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 3
    assert "Failed: bad" in summary
    assert "In progress: still-running" in summary


def test_s5_stalled_exit_includes_in_progress_group(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # Required EXPECTED context that will stall once the run is quiescent, plus
    # a separate non-required job still QUEUED — not the stalled check, and not
    # in_progress (a running job would keep the run live and correctly suppress
    # the stall). It must still surface under the in-flight "In progress" group.
    nodes = [
        _status_context("ci/external", state="EXPECTED", required=True),
        _node("other-job", status="QUEUED", conclusion=None, required=False, db_id=99),
    ]
    fake_gh.queue_graphql(*[_graphql_payload(nodes) for _ in range(100)])
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, stalled_timeout=60.0, clock=clock,
    )
    assert code == 5
    assert "In progress: other-job" in summary


# Items with status=completed conclusion=None get an Unknown group
def test_s6_completed_without_conclusion_grouped_as_unknown(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    # A passing job (so we hit exit 0) plus a pathological completed/no-
    # conclusion item. Both completed → exit 0 path; the second must appear
    # in an "Unknown:" group rather than vanishing from the summary.
    fake_gh.queue_graphql(_graphql_payload([
        _node("ok", status="COMPLETED", conclusion="SUCCESS", db_id=1),
        _node("weird", status="COMPLETED", conclusion=None, db_id=2),
    ]))
    code, summary, _, _ = _run_watch_pr(fake_gh)
    assert code == 0
    assert "Passed: ok" in summary
    assert "Unknown: weird" in summary


# Non-PR target — runs without PR meta check =====


def test_run_target_does_not_call_pr_meta(fake_gh):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1234/jobs",
        {"jobs": [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success",
             "html_url": "u", "run_id": 1234},
        ]},
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1234",
        {"id": 1234, "name": "CI Build"},
    )
    stderr = io.StringIO()
    code, summary = run_watch(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1234),
        ignore_rules=[],
        interval=10.0,
        timeout=0.0,
        stalled_timeout=60.0,
        clock=FakeClock(),
        stderr=stderr,
        gh_get=fake_gh.gh_get,
        gh_graphql_fn=fake_gh.gh_graphql,
    )
    assert code == 0
    assert "Passed: lint" in summary
    # No /pulls/ call.
    assert not any("/pulls/" in c["path"] for c in fake_gh.get_calls)


# Color-aware tests =====


from ghci.colors import Palette


def _run_watch_pr_colored(fake_gh, palette, *, interval=10.0, timeout=0.0,
                          stalled_timeout=60.0, ignore_rules=None, clock=None):
    clock = clock or FakeClock()
    stderr = io.StringIO()
    code, summary = run_watch(
        target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
        ignore_rules=ignore_rules or [],
        interval=interval,
        timeout=timeout,
        stalled_timeout=stalled_timeout,
        clock=clock,
        stderr=stderr,
        gh_get=fake_gh.gh_get,
        gh_graphql_fn=fake_gh.gh_graphql,
        palette=palette,
    )
    return code, summary, stderr.getvalue(), clock


def test_watch_summary_green_colored_when_palette_enabled(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([_node("lint", conclusion="SUCCESS")]))
    code, summary, _, _ = _run_watch_pr_colored(fake_gh, Palette(True))
    assert code == 0
    first_line = summary.splitlines()[0]
    assert "\033[1m\033[32m" in first_line
    assert "Result: green" in first_line


def test_watch_summary_red_colored_only_first_line_when_palette_enabled(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([
        _node("ok", conclusion="SUCCESS", db_id=1),
        _node("bad", conclusion="FAILURE", db_id=2),
    ]))
    code, summary, _, _ = _run_watch_pr_colored(fake_gh, Palette(True))
    assert code == 3
    lines = summary.splitlines()
    # First line colored red+bold.
    assert "\033[1m\033[31m" in lines[0]
    # Advice line plain.
    assert lines[1].startswith("To continue watching")
    assert "\033[" not in lines[1]


def test_watch_resolution_line_dimmed_when_palette_enabled(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(_graphql_payload([_node("lint", conclusion="SUCCESS")]))
    code, summary, stderr_output, _ = _run_watch_pr_colored(fake_gh, Palette(True))
    # The resolution line is printed to stderr and dimmed.
    assert "\033[2m" in stderr_output
    assert "Watching" in stderr_output


# Pending check-suite gate (false green) =====


def test_watch_does_not_green_while_actions_suite_queued(fake_gh):
    # Initial snapshot: fast check passed, CI run queued with no jobs (suite
    # only). Must NOT exit green on the initial snapshot; must keep watching
    # until CI's jobs report and complete.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    queued = _graphql_payload(
        [_node("Validate PR title", conclusion="SUCCESS", db_id=1)],
        suites=[
            _suite(status="COMPLETED", conclusion="SUCCESS", run_db_id=100,
                   workflow="Semantic PR Title", runs=1),
            _suite(status="QUEUED", run_db_id=200, workflow="CI", runs=0),
        ],
    )
    done = _graphql_payload(
        [
            _node("Validate PR title", conclusion="SUCCESS", db_id=1),
            _node("Build", conclusion="SUCCESS", db_id=2),
        ],
        suites=[
            _suite(status="COMPLETED", conclusion="SUCCESS", run_db_id=100,
                   workflow="Semantic PR Title", runs=1),
            _suite(status="COMPLETED", conclusion="SUCCESS", run_db_id=200,
                   workflow="CI", runs=1),
        ],
    )
    fake_gh.queue_graphql(queued, done)
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=5.0)
    assert code == 0, summary
    # Proves it did NOT exit on the initial snapshot — it looped to the second.
    assert len(fake_gh.graphql_calls) == 2


def test_watch_times_out_while_only_queued_suite(fake_gh):
    # CI stays queued forever (no jobs). gh-ci must hold at "in progress" and
    # hit the timeout (exit 7) — never a false green.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    queued = _graphql_payload(
        [_node("Validate PR title", conclusion="SUCCESS", db_id=1)],
        suites=[_suite(status="QUEUED", run_db_id=200, workflow="CI", runs=0)],
    )
    fake_gh.queue_graphql(*[queued for _ in range(100)])
    clock = FakeClock()
    code, summary, _, _ = _run_watch_pr(
        fake_gh, interval=5.0, timeout=20.0, clock=clock,
    )
    assert code == 7
    assert "In progress (no jobs reported yet): CI" in summary


def test_watch_resolution_line_names_placeholder_run_when_only_suite(fake_gh):
    # Rollup empty, only a queued CI suite → the resolution line should name
    # the placeholder's run id (200) rather than falling back to a SHA.
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    queued = _graphql_payload(
        [], suites=[_suite(status="QUEUED", run_db_id=200, workflow="CI", runs=0)],
    )
    fake_gh.queue_graphql(*[queued for _ in range(100)])
    clock = FakeClock()
    code, _, stderr, _ = _run_watch_pr(
        fake_gh, interval=5.0, timeout=20.0, clock=clock,
    )
    assert code == 7
    assert "Watching run 200 (queued) on PR #1 in o/r" in stderr


# Queued required checks =====


def test_queued_required_check_is_waited_for(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    queued = _graphql_payload([_node("Test (macos-latest)", status="QUEUED", conclusion=None, required=True)])
    done = _graphql_payload([_node("Test (macos-latest)", required=True)])
    fake_gh.queue_graphql(*[queued] * 40, done)
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=10.0, stalled_timeout=60.0)
    assert code == 0, summary


# The deadline =====


@pytest.mark.parametrize("conclusion, expected", [("SUCCESS", 0), ("FAILURE", 3)])
def test_verdict_found_at_the_deadline_wins_over_timeout(fake_gh, conclusion, expected):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)]),
        _graphql_payload([_node("build", conclusion=conclusion)]),
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=10.0, timeout=5.0)
    assert code == expected, summary


@pytest.mark.parametrize("conclusion, expected", [("SUCCESS", 0), ("FAILURE", 3), (None, 7)])
def test_verdict_on_a_push_seen_at_the_deadline_wins_over_timeout(fake_gh, conclusion, expected):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    status = "COMPLETED" if conclusion else "IN_PROGRESS"
    fake_gh.queue_graphql(
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)], head_sha="old1"),
        _graphql_payload([_node("build", status=status, conclusion=conclusion)], head_sha="new2"),
    )
    code, summary, _, _ = _run_watch_pr(fake_gh, interval=10.0, timeout=5.0)
    assert code == expected, summary


def test_conflict_that_stays_held_ends_at_the_deadline(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta(mergeable=False, mergeable_state="dirty", head_sha="other"))
    fake_gh.queue_graphql(*[_graphql_payload([])] * 10)
    code, _, _, clock = _run_watch_pr(fake_gh, interval=10.0, timeout=25.0)
    assert code == 7
    assert clock.now() == 25.0


def test_watch_ends_at_the_deadline_not_a_poll_later(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[
        _graphql_payload([_node("build", status="IN_PROGRESS", conclusion=None)])] * 5)
    code, _, _, clock = _run_watch_pr(fake_gh, interval=600.0, timeout=60.0)
    assert code == 7
    assert clock.now() == 60.0


# Transient errors =====


def _failing(fn, *outcomes):
    """fn, except that call n raises outcomes[n] when that is an exception."""
    left = list(outcomes)

    def call(*args, **kwargs):
        outcome = left.pop(0) if left else None
        if outcome is not None:
            raise outcome
        return fn(*args, **kwargs)
    return call


_RUNNING_RUN = {"id": 1, "name": "CI", "status": "in_progress"}


def _watch_one_run(gh_get, *, timeout=0.0):
    clock, err = FakeClock(), io.StringIO()
    code, summary = run_watch(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1),
        ignore_rules=[], interval=10.0, timeout=timeout, stalled_timeout=60.0,
        clock=clock, stderr=err, gh_get=gh_get,
    )
    return code, summary, err.getvalue(), clock


def test_transient_refetch_errors_do_not_end_the_watch(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1", _RUNNING_RUN)
    fake_gh.queue_get("/repos/o/r/actions/runs/1/jobs",
                      {"jobs": [_job("build", status="in_progress", conclusion=None)]},
                      {"jobs": [_job("build")]})
    lost = GitHubTransientError('Post "https://api.github.com/graphql": net/http: TLS handshake timeout')
    code, summary, stderr, clock = _watch_one_run(_failing(fake_gh.gh_get, None, None, lost, lost, lost))
    assert code == 0, summary
    assert clock.now() == 40.0
    assert stderr.count("TLS handshake timeout") == 3
    assert "retrying in 10s" in stderr


def test_transient_errors_are_retried_only_until_the_deadline(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1", _RUNNING_RUN)
    fake_gh.set_get("/repos/o/r/actions/runs/1/jobs",
                    {"jobs": [_job("build", status="in_progress", conclusion=None)]})
    lost = GitHubTransientError("error connecting to api.github.com")
    code, summary, _, clock = _watch_one_run(_failing(fake_gh.gh_get, None, None, *[lost] * 50), timeout=35.0)
    assert code == 7
    assert clock.now() == 35.0
    assert "build" in summary


def test_permanent_refetch_error_ends_the_watch(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1", _RUNNING_RUN)
    fake_gh.set_get("/repos/o/r/actions/runs/1/jobs",
                    {"jobs": [_job("build", status="in_progress", conclusion=None)]})
    with pytest.raises(GitHubError, match="404"):
        _watch_one_run(_failing(fake_gh.gh_get, None, None, GitHubError("Not Found (HTTP 404)", status=404)))


def test_transient_error_of_the_first_fetch_is_retried(fake_gh):
    fake_gh.set_get("/repos/o/r/actions/runs/1", _RUNNING_RUN)
    fake_gh.set_get("/repos/o/r/actions/runs/1/jobs", {"jobs": [_job("build")]})
    lost = GitHubTransientError("error connecting to api.github.com")
    code, summary, stderr, clock = _watch_one_run(_failing(fake_gh.gh_get, lost, lost))
    assert code == 0, summary
    assert clock.now() == 20.0
    assert stderr.count("retrying in 10s") == 2


def test_github_unreachable_from_the_start_ends_at_the_deadline(fake_gh):
    lost = GitHubTransientError("error connecting to api.github.com")
    clock, err = FakeClock(), io.StringIO()
    with pytest.raises(DeadlineReached):
        run_watch(
            target=RunTarget(owner="o", repo="r", host="github.com", run_id=1),
            ignore_rules=[], interval=10.0, timeout=35.0, stalled_timeout=60.0,
            clock=clock, stderr=err, gh_get=_failing(fake_gh.gh_get, *[lost] * 50),
        )
    assert clock.now() == 35.0
    assert err.getvalue().count("error connecting to api.github.com") == 5  # at 0, 10, 20, 30 and 35
    assert "giving up" in err.getvalue().splitlines()[-1]


@pytest.mark.parametrize("timeout, ends_at", [(35.0, 35.0), (5.0, 10.0)])
def test_calls_that_hang_do_not_outlast_the_deadline(timeout, ends_at):
    # Every try may use the time left, and never less than 10s, so that the last one can succeed.
    clock, err = FakeClock(), io.StringIO()

    def hangs(path, *, time_limit, **kwargs):
        clock.advance(min(time_limit, 60.0))
        raise GitHubTransientError("no answer from gh")

    with pytest.raises(DeadlineReached):
        run_watch(
            target=RunTarget(owner="o", repo="r", host="github.com", run_id=1),
            ignore_rules=[], interval=10.0, timeout=timeout, stalled_timeout=60.0,
            clock=clock, stderr=err, gh_get=hangs,
        )
    assert clock.now() == ends_at
    assert "no answer from gh" in err.getvalue()


@pytest.mark.parametrize("nodes, code_without_progress", [
    ([], 4),
    ([_status_context("ci/external")], 5),
])
def test_time_without_an_answer_does_not_count_as_time_without_progress(fake_gh, nodes, code_without_progress):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    clock = FakeClock()
    calls = 0

    def gh_get(path, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:  # the second refetch hangs until its time limit
            clock.advance(60.0)
            raise GitHubTransientError("no answer from gh within 60s")
        return fake_gh.gh_get(path, **kwargs)

    fake_gh.queue_graphql(*[_graphql_payload(nodes)] * 40)
    code, summary = run_watch(
        target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
        ignore_rules=[], interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=clock, stderr=io.StringIO(), gh_get=gh_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    assert code == code_without_progress, summary
    # More than 60s of answers, besides the 70s from the hung call to the next answer.
    assert clock.now() > 130.0


def test_hanging_graphql_call_does_not_outlast_the_deadline(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    clock = FakeClock()

    def hangs(query, *, time_limit, **kwargs):
        clock.advance(min(time_limit, 60.0))
        raise GitHubTransientError("no answer")

    with pytest.raises(DeadlineReached):
        run_watch(
            target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
            ignore_rules=[], interval=10.0, timeout=35.0, stalled_timeout=60.0,
            clock=clock, stderr=io.StringIO(), gh_get=fake_gh.gh_get, gh_graphql_fn=hangs,
        )
    assert clock.now() == 35.0


def test_poll_out_of_time_leaves_none_for_its_next_request(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    clock, limits = FakeClock(), []

    def graphql(query, *, time_limit, **kwargs):
        limits.append(time_limit)
        raise GitHubTransientError("no time left")  # as GitHub.graphql does then

    def slow_get(path, *, time_limit, **kwargs):
        clock.advance(time_limit)
        return fake_gh.gh_get(path, **kwargs)

    with pytest.raises(DeadlineReached):
        run_watch(
            target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
            ignore_rules=[], interval=10.0, timeout=35.0, stalled_timeout=60.0,
            clock=clock, stderr=io.StringIO(), gh_get=slow_get, gh_graphql_fn=graphql,
        )
    assert limits and all(limit <= 0 for limit in limits)


def test_slow_answers_do_not_delay_the_stall_verdict(fake_gh):
    fake_gh.set_get("/repos/o/r/pulls/1", _pr_meta())
    fake_gh.queue_graphql(*[_graphql_payload([_status_context("ci/external")])] * 40)
    clock = FakeClock()

    def slow_get(path, **kwargs):
        clock.advance(20.0)
        return fake_gh.gh_get(path, **kwargs)

    code, _ = run_watch(
        target=PrTarget(owner="o", repo="r", host="github.com", pr_number=1),
        ignore_rules=[], interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=clock, stderr=io.StringIO(), gh_get=slow_get, gh_graphql_fn=fake_gh.gh_graphql,
    )
    assert code == 5
    # The first snapshot ends at 20; polls end every 30s after it. The timer starts at 50 and passes 60s at 140.
    assert clock.now() == 140.0


def test_run_with_only_ignored_jobs_ends_at_once(fake_gh):
    # Unlike a PR's, a run's jobs cannot register late.
    fake_gh.set_get("/repos/o/r/actions/runs/1", {"id": 1, "name": "CI", "status": "in_progress"})
    fake_gh.set_get("/repos/o/r/actions/runs/1/jobs",
                    {"jobs": [{"id": 1, "name": "build", "status": "in_progress", "conclusion": None}]})
    clock = FakeClock()
    code, _ = run_watch(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1),
        ignore_rules=[IgnoreRule("job", "build")], interval=10.0, timeout=0.0, stalled_timeout=60.0,
        clock=clock, stderr=io.StringIO(), gh_get=fake_gh.gh_get,
    )
    assert (code, clock.now()) == (4, 0.0)
