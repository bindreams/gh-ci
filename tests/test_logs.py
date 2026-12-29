from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from answers import check_node, commit_json, job_json, run_json, status_node, suite_node

from ghci.ignore import IgnoreRule
from ghci.logs import run_logs
from ghci.target import JobTarget, PrTarget, RunTarget


# Helpers =====


NOW = datetime(2026, 5, 25, 14, 30, 0)


# Single job target =====


def test_job_target_downloads_one_log(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/jobs/55",
        {"id": 55, "name": "Build", "status": "completed", "conclusion": "success",
         "started_at": "2026-05-25T14:00:00Z", "completed_at": "2026-05-25T14:25:00Z",
         "html_url": "u", "run_id": 1000, "run_attempt": 1},
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1",
        run_json(),
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/55/logs", b"log content")

    code = run_logs(
        target=JobTarget(owner="o", repo="r", host="github.com",
                         run_id=1000, job_id=55),
        failed_only=False,
        ignore_rules=[],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=NOW,
    )
    assert code == 0
    subdirs = list(tmp_path.iterdir())
    assert len(subdirs) == 1
    subdir = subdirs[0]
    assert subdir.name == "gh-ci-1000-2026-05-25T14-30-00Z"
    files = sorted(p.name for p in subdir.iterdir())
    assert "55-Build.log" in files
    assert "manifest.json" in files
    assert (subdir / "55-Build.log").read_bytes() == b"log content"


# Manifest schema =====


def test_manifest_schema(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/jobs/55",
        {"id": 55, "name": "Build", "status": "completed", "conclusion": "success",
         "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1",
        run_json(),
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/55/logs", b"x" * 200)

    run_logs(
        target=JobTarget(owner="o", repo="r", host="github.com",
                         run_id=1000, job_id=55),
        failed_only=False,
        ignore_rules=[],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=NOW,
    )
    subdir = next(tmp_path.iterdir())
    manifest = json.loads((subdir / "manifest.json").read_text())
    assert manifest["schema_version"] == 1
    assert manifest["target_kind"] == "job"
    assert manifest["run_id"] == 1000
    # NOW is a naive datetime (2026-05-25 14:30:00).
    # naive datetimes are assumed to be UTC, so the formatted value must
    # match exactly — not just "contain 'Z'".
    assert manifest["fetched_at_utc"] == "2026-05-25T14:30:00Z"
    j = manifest["jobs"][0]
    assert j["job_id"] == 55
    assert j["name"] == "Build"
    assert j["status"] == "completed"
    assert j["conclusion"] == "success"
    assert (j["started_at"], j["completed_at"], j["url"]) == ("S", "E", "u")
    assert manifest["run_url"] == "https://github.com/o/r/actions/runs/1000/attempts/1"
    assert j["log_file"] == "55-Build.log"
    assert j["partial"] is False
    assert j["truncated"] is False
    assert j["bytes_written"] == 200
    assert j["error"] is None
    assert manifest["filter"] is None


# Manifest fetched_at_utc handles tz-aware input =====


def test_manifest_fetched_at_utc_converts_aware_datetime(fake_gh, tmp_path):
    """A tz-aware `now` (e.g. Berlin UTC+2) must be
    converted to UTC before being formatted into `fetched_at_utc`. A naive
    `nowdt.strftime("%Y-%m-%dT%H:%M:%SZ")` would have silently labeled the
    local wall-clock time as UTC, which is incorrect."""
    fake_gh.set_get(
        "/repos/o/r/actions/jobs/55",
        {"id": 55, "name": "Build", "status": "completed", "conclusion": "success",
         "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1",
        run_json(),
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/55/logs", b"x")

    berlin = timezone(timedelta(hours=2))
    now_berlin = datetime(2026, 5, 25, 14, 30, 0, tzinfo=berlin)

    run_logs(
        target=JobTarget(owner="o", repo="r", host="github.com",
                         run_id=1000, job_id=55),
        failed_only=False,
        ignore_rules=[],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=now_berlin,
    )
    subdir = next(tmp_path.iterdir())
    manifest = json.loads((subdir / "manifest.json").read_text())
    # 14:30 Berlin (UTC+2) == 12:30 UTC.
    assert manifest["fetched_at_utc"] == "2026-05-25T12:30:00Z"
    # The subdir name uses the same UTC normalization.
    assert subdir.name == "gh-ci-1000-2026-05-25T12-30-00Z"


# Run target with multiple jobs + --failed =====


def test_run_target_failed_only(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
            {"id": 2, "name": "build", "status": "completed", "conclusion": "failure",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/2/logs", b"build log")

    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=True,
        ignore_rules=[],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=NOW,
    )
    assert code == 0
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    assert "2-build.log" in files
    assert "1-lint.log" not in files
    manifest = json.loads((subdir / "manifest.json").read_text())
    assert manifest["filter"] == "failed"
    assert len(manifest["jobs"]) == 1


# In-progress → .partial.log =====


def test_in_progress_job_writes_partial(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 99, "name": "build", "status": "in_progress", "conclusion": None,
             "started_at": "S", "completed_at": None, "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/99/logs", b"partial log so far")

    run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path,
        stderr=io.StringIO(), client=fake_gh, now=NOW,
    )
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    assert "99-build.partial.log" in files
    manifest = json.loads((subdir / "manifest.json").read_text())
    assert manifest["jobs"][0]["partial"] is True


# 404 → no file, manifest entry =====


def test_404_records_no_file(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 99, "name": "queued-job", "status": "queued", "conclusion": None,
             "started_at": None, "completed_at": None, "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_error("/repos/o/r/actions/jobs/99/logs",
                 "Not Found (HTTP 404)", status=404)

    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path,
        stderr=io.StringIO(), client=fake_gh, now=NOW,
    )
    # 404 is expected behavior, not an error
    assert code == 0
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    assert "manifest.json" in files
    assert not any(name.endswith(".log") for name in files if name != "manifest.json")
    manifest = json.loads((subdir / "manifest.json").read_text())
    assert manifest["jobs"][0]["log_file"] is None
    assert "404" in manifest["jobs"][0]["error"]


# Truncated → .tmp left + manifest entry =====


def test_truncated_download_leaves_tmp(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 7, "name": "broken", "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_error("/repos/o/r/actions/jobs/7/logs",
                 "connection lost",
                 bytes_written=42)

    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path,
        stderr=io.StringIO(), client=fake_gh, now=NOW,
    )
    # Non-404 gh error → exit 6
    assert code == 6
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    assert "7-broken.log.tmp" in files
    manifest = json.loads((subdir / "manifest.json").read_text())
    j = manifest["jobs"][0]
    assert j["truncated"] is True
    assert j["partial"] is False
    assert j["log_file"] == "7-broken.log.tmp"
    assert j["bytes_written"] == 42


# Ignore =====


def test_ignore_workflow_filters_jobs(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(name="Lint"),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )

    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False,
        ignore_rules=[IgnoreRule("workflow", "Lint")],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=NOW,
    )
    assert code == 0
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir() if not p.name.endswith(".json")}
    assert not files  # everything filtered out


def test_ignore_job_filters_one(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 1, "name": "lint", "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
            {"id": 2, "name": "build", "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/2/logs", b"build log")

    run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False,
        ignore_rules=[IgnoreRule("job", "lint")],
        output_dir=tmp_path,
        stderr=io.StringIO(),
        client=fake_gh,
        now=NOW,
    )
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    assert "2-build.log" in files
    assert "1-lint.log" not in files


# Filename sanitization =====


def test_filename_sanitization(fake_gh, tmp_path):
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 1, "name": "test (3.11, ubuntu-latest)",
             "status": "completed", "conclusion": "success",
             "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"x")

    run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path,
        stderr=io.StringIO(), client=fake_gh, now=NOW,
    )
    subdir = next(tmp_path.iterdir())
    files = {p.name for p in subdir.iterdir()}
    # spaces/commas/parens → _
    assert any(name.startswith("1-test") and name.endswith(".log") for name in files)


# PR target (fork PR) =====


def _pr_with(fake_gh, checks, suites) -> None:
    fake_gh.set_get("/repos/o/r/pulls/42", {"head": {"sha": "a1"}})
    fake_gh.queue_graphql(commit_json(checks, suites))


def _pr_logs(fake_gh, tmp_path, **options) -> int:
    return run_logs(**{
        "target": PrTarget(owner="o", repo="r", host="github.com", pr_number=42), "failed_only": False,
        "ignore_rules": [], "output_dir": tmp_path, "stderr": io.StringIO(), "client": fake_gh, "now": NOW, **options})


def test_pr_logs_are_kept_by_run(fake_gh, tmp_path):
    ci, docs = suite_node(1, 999), suite_node(2, 1001, workflow="Docs")
    _pr_with(fake_gh, [check_node(77, "build", suite=ci), check_node(78, "build", suite=docs, conclusion="FAILURE"),
                       check_node(79, "test", suite=ci)], [ci, docs])
    fake_gh.downloads.set_ok("/repos/o/r/actions/jobs/79/logs", b"test log")
    fake_gh.downloads.set_ok("/repos/o/r/actions/jobs/77/logs", b"ci log")
    fake_gh.downloads.set_ok("/repos/o/r/actions/jobs/78/logs", b"docs log")
    err = io.StringIO()
    assert _pr_logs(fake_gh, tmp_path, stderr=err) == 0
    assert err.getvalue().startswith("Resolved target to runs 999, 1001 (3 jobs) in o/r\n")
    ci_dir, docs_dir = (tmp_path / f"gh-ci-{run}-2026-05-25T14-30-00Z" for run in (999, 1001))
    assert (ci_dir / "77-build.log").read_bytes() == b"ci log"
    assert (docs_dir / "78-build.log").read_bytes() == b"docs log"
    manifest = json.loads((docs_dir / "manifest.json").read_text())
    assert (manifest["target_kind"], manifest["run_id"], manifest["run_url"]) == (
        "pr", 1001, "https://github.com/o/r/actions/runs/1001")
    assert [(j["job_id"], j["name"], j["status"], j["conclusion"]) for j in manifest["jobs"]] == [
        (78, "build", "completed", "failure")]


@pytest.mark.parametrize("rule, names", [
    (IgnoreRule("workflow", "CI"), {"docs"}), (IgnoreRule("job", "docs"), {"build", "test"}),
    (IgnoreRule("check", "build"), {"build", "test", "docs"}),
])
def test_pr_logs_leave_out_ignored_jobs(fake_gh, tmp_path, rule, names):
    ci, docs = suite_node(1, 999), suite_node(2, 1001, workflow="Docs")
    _pr_with(fake_gh, [check_node(1, "build", suite=ci), check_node(2, "test", suite=ci), check_node(3, "docs", suite=docs)],
             [ci, docs])
    for job in (1, 2, 3):
        fake_gh.downloads.set_ok(f"/repos/o/r/actions/jobs/{job}/logs", b"log")
    assert _pr_logs(fake_gh, tmp_path, ignore_rules=[rule]) == 0
    assert {p.stem.split("-", 1)[1] for p in tmp_path.glob("*/*.log")} == names


def test_failed_only_includes_jobs_that_did_not_succeed_for_sure(fake_gh, tmp_path):
    ci = suite_node(1, 999, conclusion="FAILURE")
    _pr_with(fake_gh, [check_node(1, "a", suite=ci), check_node(2, "b", suite=ci, conclusion="CANCELLED"),
                       check_node(3, "c", suite=ci, conclusion="TIMED_OUT"),
                       check_node(4, "d", suite=ci, conclusion="NEW_WORD")], [ci])
    for job in (2, 3, 4):
        fake_gh.downloads.set_ok(f"/repos/o/r/actions/jobs/{job}/logs", b"log")
    assert _pr_logs(fake_gh, tmp_path, failed_only=True) == 0
    assert {p.name for p in tmp_path.glob("*/*.log")} == {"2-b.log", "3-c.log", "4-d.log"}


def test_logs_of_an_earlier_attempt(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1", run_json(conclusion="failure"))
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [job_json(7, conclusion="failure")]})
    fake_gh.downloads.set_ok("/repos/o/r/actions/jobs/7/logs", b"log")
    target = RunTarget(owner="o", repo="r", host="github.com", run_id=1000, attempt=1)
    assert _pr_logs(fake_gh, tmp_path, target=target) == 0
    manifest = json.loads(next(tmp_path.glob("*/manifest.json")).read_text())
    assert manifest["target"] == "https://github.com/o/r/actions/runs/1000/attempts/1"
    assert [j["job_id"] for j in manifest["jobs"]] == [7]


# Final summary line counts partials =====


def test_final_summary_counts_partials_in_written(fake_gh, tmp_path):
    """The final 'Wrote N logs (...)' line should count
    every log file we wrote — including .partial.log files — toward N. The
    partial bucket is a subset breakdown, not a separate disjoint group.

    Setup: 1 completed job (writes .log) + 2 in-progress jobs (each writes
    .partial.log) + 1 queued job (404 → no file). Expected final line:
    'Wrote 3 logs (2 partial, 0 truncated, 1 with no logs available)'."""
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000",
        run_json(),
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1/jobs",
        {"jobs": [
            {"id": 1, "name": "complete-job", "status": "completed",
             "conclusion": "success", "started_at": "S", "completed_at": "E",
             "html_url": "u", "run_id": 1000, "run_attempt": 1},
            {"id": 2, "name": "in-progress-a", "status": "in_progress",
             "conclusion": None, "started_at": "S", "completed_at": None,
             "html_url": "u", "run_id": 1000, "run_attempt": 1},
            {"id": 3, "name": "in-progress-b", "status": "in_progress",
             "conclusion": None, "started_at": "S", "completed_at": None,
             "html_url": "u", "run_id": 1000, "run_attempt": 1},
            {"id": 4, "name": "queued-job", "status": "queued",
             "conclusion": None, "started_at": None, "completed_at": None,
             "html_url": "u", "run_id": 1000, "run_attempt": 1},
        ]},
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"complete log")
    dl.set_ok("/repos/o/r/actions/jobs/2/logs", b"partial a")
    dl.set_ok("/repos/o/r/actions/jobs/3/logs", b"partial b")
    dl.set_error("/repos/o/r/actions/jobs/4/logs",
                 "Not Found (HTTP 404)", status=404)

    err = io.StringIO()
    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path,
        stderr=err, client=fake_gh, now=NOW,
    )
    assert code == 0
    # Final summary line should count all 3 log files (1 complete + 2 partial)
    # toward 'Wrote N', with partial as a subset breakdown.
    lines = err.getvalue().splitlines()
    summary_lines = [ln for ln in lines if ln.startswith("Wrote ")]
    assert len(summary_lines) == 1, f"expected 1 summary line, got: {summary_lines}"
    assert summary_lines[0] == (
        "Wrote 3 logs (2 partial, 0 truncated, 1 with no logs available)"
    ), f"unexpected summary line: {summary_lines[0]!r}"


# Output dir mkdir =====


def test_output_dir_mkdir_p(fake_gh, tmp_path):
    target_dir = tmp_path / "deeply" / "nested" / "dir"
    fake_gh.set_get(
        "/repos/o/r/actions/jobs/1",
        {"id": 1, "name": "Build", "status": "completed", "conclusion": "success",
         "started_at": "S", "completed_at": "E", "html_url": "u", "run_id": 1000, "run_attempt": 1},
    )
    fake_gh.set_get(
        "/repos/o/r/actions/runs/1000/attempts/1",
        run_json(),
    )
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"log")

    code = run_logs(
        target=JobTarget(owner="o", repo="r", host="github.com",
                         run_id=1000, job_id=1),
        failed_only=False, ignore_rules=[], output_dir=target_dir,
        stderr=io.StringIO(), client=fake_gh, now=NOW,
    )
    assert code == 0
    assert target_dir.exists()
    assert next(target_dir.iterdir()).is_dir()


# Color-aware tests =====

from ghci.colors import Palette


def _run_log_job(job_id: int, status="completed", conclusion="success") -> dict:
    return {
        "id": job_id, "name": f"J{job_id}", "status": status,
        "conclusion": conclusion, "started_at": "S", "completed_at": "E",
        "html_url": "u", "run_id": 1000,
    }


def test_logs_summary_green_when_logs_written_no_errors(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000",
                    run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs",
                    {"jobs": [_run_log_job(1)]})
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"log")
    err = io.StringIO()
    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[],
        output_dir=tmp_path, stderr=err,
        client=fake_gh, now=NOW,
        palette=Palette(True),
    )
    assert code == 0
    out = err.getvalue()
    assert "\033[32mWrote 1 logs\033[0m (" in out


def test_logs_summary_yellow_when_zero_logs_written(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000",
                    run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": []})
    err = io.StringIO()
    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[],
        output_dir=tmp_path, stderr=err,
        client=fake_gh, now=NOW,
        palette=Palette(True),
    )
    assert code == 0
    out = err.getvalue()
    assert "\033[33mWrote 0 logs\033[0m (" in out


def test_logs_summary_red_when_gh_error(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000",
                    run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs",
                    {"jobs": [_run_log_job(1)]})
    dl = fake_gh.downloads
    dl.set_error("/repos/o/r/actions/jobs/1/logs", "boom")
    err = io.StringIO()
    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[],
        output_dir=tmp_path, stderr=err,
        client=fake_gh, now=NOW,
        palette=Palette(True),
    )
    assert code == 6
    out = err.getvalue()
    assert "\033[31mWrote " in out


def test_logs_summary_byte_identical_when_palette_disabled(fake_gh, tmp_path):
    """Regression guard for the exact 'Wrote N logs (...)' string."""
    fake_gh.set_get("/repos/o/r/actions/runs/1000",
                    run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs",
                    {"jobs": [_run_log_job(1)]})
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"log")
    err = io.StringIO()
    run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[],
        output_dir=tmp_path, stderr=err,
        client=fake_gh, now=NOW,
    )
    last_line = [l for l in err.getvalue().splitlines() if l.startswith("Wrote ")][0]
    assert last_line == "Wrote 1 logs (0 partial, 0 truncated, 0 with no logs available)"


def test_resolved_target_line_dimmed_when_palette_enabled(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000",
                    run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs",
                    {"jobs": [_run_log_job(1)]})
    dl = fake_gh.downloads
    dl.set_ok("/repos/o/r/actions/jobs/1/logs", b"log")
    err = io.StringIO()
    run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[],
        output_dir=tmp_path, stderr=err,
        client=fake_gh, now=NOW,
        palette=Palette(True),
    )
    assert "\033[2mResolved target to" in err.getvalue()


def test_output_dir_error_red_when_palette_enabled(tmp_path):
    from ghci.logs import _resolve_output_dir
    blocker = tmp_path / "file"
    blocker.write_text("x")
    err = io.StringIO()
    result = _resolve_output_dir(blocker / "sub", err=err, palette=Palette(True))
    assert result is None
    assert err.getvalue().startswith("\033[31m--output-dir: cannot create")


# PR target — suite placeholder exclusion =====


def test_pr_without_jobs_has_no_logs(fake_gh, tmp_path):
    _pr_with(fake_gh, [status_node("ci/x", "SUCCESS")], [suite_node(2, 200, status="QUEUED", conclusion=None)])
    err = io.StringIO()
    assert _pr_logs(fake_gh, tmp_path, stderr=err) == 0
    assert err.getvalue() == "No matching runs to download logs for.\n"
    assert list(tmp_path.iterdir()) == []


def test_downloads_of_one_run_in_the_same_second_keep_apart(fake_gh, tmp_path):
    for attempt in (1, 2, 3):
        run = f"/repos/o/r/actions/runs/1000/attempts/{attempt}"
        fake_gh.set_get(run, run_json(run_attempt=attempt))
        fake_gh.set_get(f"{run}/jobs", {"jobs": [job_json(attempt)]})
        fake_gh.downloads.set_ok(f"/repos/o/r/actions/jobs/{attempt}/logs", b"log")
        target = RunTarget(owner="o", repo="r", host="github.com", run_id=1000, attempt=attempt)
        assert _pr_logs(fake_gh, tmp_path, target=target) == 0
    found = {d.name: [j["job_id"] for j in json.loads((d / "manifest.json").read_text())["jobs"]] for d in tmp_path.iterdir()}
    name = "gh-ci-1000-2026-05-25T14-30-00Z"
    assert found == {name: [1], f"{name}-2": [2], f"{name}-3": [3]}


def test_pr_run_without_jobs_is_left_out(fake_gh, tmp_path):
    ci = suite_node(1, 999)
    _pr_with(fake_gh, [check_node(77, suite=ci)], [ci, suite_node(2, 200, status="QUEUED", conclusion=None)])
    fake_gh.downloads.set_ok("/repos/o/r/actions/jobs/77/logs", b"log")
    assert _pr_logs(fake_gh, tmp_path) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["gh-ci-999-2026-05-25T14-30-00Z"]


def test_broken_off_log_of_a_running_job_is_partial_and_truncated(fake_gh, tmp_path):
    fake_gh.set_get("/repos/o/r/actions/runs/1000", run_json())
    fake_gh.set_get("/repos/o/r/actions/runs/1000/attempts/1/jobs", {"jobs": [_run_log_job(7, status="in_progress", conclusion=None)]})
    dl = fake_gh.downloads
    dl.set_error("/repos/o/r/actions/jobs/7/logs", "connection lost", bytes_written=42)
    code = run_logs(
        target=RunTarget(owner="o", repo="r", host="github.com", run_id=1000),
        failed_only=False, ignore_rules=[], output_dir=tmp_path, stderr=io.StringIO(),
        client=fake_gh, now=NOW,
    )
    assert code == 6
    [entry] = json.loads(next(tmp_path.glob("*/manifest.json")).read_text())["jobs"]
    assert (entry["partial"], entry["truncated"]) == (True, True)
