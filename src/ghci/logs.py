from __future__ import annotations

import json
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

import platformdirs

from ghci.colors import Palette, ensure_palette
from ghci.github import BrokenDownloadError, Client, GitHubError
from ghci.ignore import IgnoreRule, ignored
from ghci.snapshot import Check, State, fetch
from ghci.target import (
    EmptyTargetError,
    JobTarget,
    PrTarget,
    ResolvedTarget,
    RunTarget,
    WorkflowTarget,
)


_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def run_logs(
    target: ResolvedTarget,
    *,
    failed_only: bool,
    ignore_rules: list[IgnoreRule],
    output_dir: Path | None,
    stderr: TextIO | None = None,
    client: Client,
    now: datetime | None = None,
    palette: Palette | None = None,
) -> int:
    err = stderr or sys.stderr
    p = ensure_palette(palette)
    nowdt = now or datetime.now(timezone.utc)

    out_dir = _resolve_output_dir(output_dir, err=err, palette=p)
    if out_dir is None:
        return 2

    snapshot = fetch(target, client)
    if isinstance(target, WorkflowTarget) and not snapshot.runs:
        raise EmptyTargetError(
            f"Workflow {target.workflow_path!r} in {target.owner}/{target.repo} has no run yet for "
            f"branch {target.branch!r} at {snapshot.commit[:7]}. `gh-ci watch` waits for it.")
    jobs = [check for check in snapshot.checks if check.run is not None]
    # Of a PR's many runs, those without jobs have nothing to download.
    runs = list(dict.fromkeys([job.run for job in jobs] + ([] if isinstance(target, PrTarget) else [*snapshot.runs])))

    if not runs:
        print(p.style("No matching runs to download logs for.", color="yellow"), file=err)
        return 0

    resolved = (
        f"Resolved target to "
        f"{'run' if len(runs) == 1 else 'runs'} "
        f"{', '.join(str(run.id) for run in runs)} "
        f"({len(jobs)} job{'s' if len(jobs) != 1 else ''}) "
        f"in {target.owner}/{target.repo}"
    )
    print(p.style(resolved, dim=True), file=err)

    any_gh_error = False
    summary_counts = {"written": 0, "partial": 0, "truncated": 0, "skipped": 0}

    for run in runs:
        wanted = [job for job in jobs if job.run == run and not ignored(job, ignore_rules)
                  and (not failed_only or job.state in (State.FAILED, State.CANCELLED, State.UNKNOWN))]

        run_dir = _make_run_dir(out_dir / _run_subdir_name(run.id, nowdt))

        manifest_jobs: list[dict] = []
        for job in wanted:
            entry, gh_err = _download_one_job(target, job, run_dir, client)
            manifest_jobs.append(entry)
            if entry["log_file"]:
                # Any log file counts toward 'written'; 'partial' is a subset
                # of 'written' (partial files are still files we wrote).
                summary_counts["written"] += 1
                if entry["partial"]:
                    summary_counts["partial"] += 1
                if entry["truncated"]:
                    summary_counts["truncated"] += 1
                abs_path = (run_dir / entry["log_file"]).resolve()
                print(str(abs_path), file=err)
            else:
                summary_counts["skipped"] += 1
            if gh_err:
                any_gh_error = True

        manifest = {
            "schema_version": 1,
            "target": _target_to_str(target),
            "target_kind": _target_kind(target),
            "filter": "failed" if failed_only else None,
            "run_id": run.id,
            "run_url": run.url,
            "fetched_at_utc": _format_utc(nowdt),
            "jobs": manifest_jobs,
        }
        manifest_path = run_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2))
        print(p.style(f"manifest: {manifest_path.resolve()}", dim=True), file=err)

    written = summary_counts["written"]
    leading = f"Wrote {written} logs"
    if any_gh_error:
        leading = p.style(leading, color="red")
    elif written > 0:
        leading = p.style(leading, color="green")
    else:
        leading = p.style(leading, color="yellow")
    summary_line = (
        f"{leading} "
        f"({summary_counts['partial']} partial, "
        f"{summary_counts['truncated']} truncated, "
        f"{summary_counts['skipped']} with no logs available)"
    )
    print(summary_line, file=err)

    return 6 if any_gh_error else 0


# Per-job download =====


def _download_one_job(target: ResolvedTarget, job: Check, run_dir: Path, client: Client) -> tuple[dict, bool]:
    """Download one job's log. Returns (manifest_entry, was_real_gh_error)."""
    is_partial = job.status != "completed"
    suffix = ".partial.log" if is_partial else ".log"
    dest = run_dir / f"{job.id}-{_SAFE_FILENAME_RE.sub('_', job.name)}{suffix}"
    log_path = f"/repos/{target.owner}/{target.repo}/actions/jobs/{job.id}/logs"

    entry = {
        "job_id": job.id,
        "name": job.name,
        "status": job.status,
        "conclusion": job.conclusion,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "url": job.url,
        "log_file": None,
        "partial": False,
        "truncated": False,
        "bytes_written": None,
        "error": None,
    }

    try:
        bytes_written = client.download(log_path, dest, host=target.host)
        entry["log_file"] = dest.name
        entry["partial"] = is_partial
        entry["bytes_written"] = bytes_written
        return entry, False
    except BrokenDownloadError as e:
        entry["log_file"] = e.tmp_path.name
        entry["truncated"] = True
        entry["partial"] = is_partial
        entry["bytes_written"] = e.bytes_written
        entry["error"] = str(e)
        return entry, True
    except GitHubError as e:
        if e.status == 404:
            entry["error"] = "no logs available yet (HTTP 404)"
            return entry, False
        entry["bytes_written"] = 0
        entry["error"] = str(e)
        return entry, True


# Output-dir resolution =====


def _resolve_output_dir(
    custom: Path | None,
    *,
    err: TextIO,
    palette: Palette | None = None,
) -> Path | None:
    p = ensure_palette(palette)
    if custom is not None:
        try:
            custom.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(
                p.style(f"--output-dir: cannot create {custom}: {e}", color="red"),
                file=err,
            )
            return None
        return custom
    default = Path(platformdirs.user_downloads_dir())
    if default.exists() and default.is_dir():
        return default
    fallback = Path(tempfile.gettempdir())
    print(
        p.style(
            f"Default Downloads dir not available; falling back to {fallback}",
            color="yellow",
        ),
        file=err,
    )
    return fallback


def _to_utc(when: datetime) -> datetime:
    """`when` in UTC; a naive one is taken to be UTC already."""
    when_utc = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return when_utc.astimezone(timezone.utc)


def _format_utc(when: datetime) -> str:
    """Format `when` as an ISO-8601 UTC string with a trailing 'Z'."""
    return _to_utc(when).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_run_dir(wanted: Path) -> Path:
    """A new directory: another download of the same run may have started in the same second."""
    path, copy = wanted, 1
    while True:
        try:
            path.mkdir()
            return path
        except FileExistsError:
            copy += 1
            path = wanted.with_name(f"{wanted.name}-{copy}")


def _run_subdir_name(run_id: int, when: datetime) -> str:
    ts = _to_utc(when).strftime("%Y-%m-%dT%H-%M-%SZ")
    return f"gh-ci-{run_id}-{ts}"


def _target_to_str(target: ResolvedTarget) -> str:
    if isinstance(target, PrTarget):
        return f"https://{target.host}/{target.owner}/{target.repo}/pull/{target.pr_number}"
    if isinstance(target, RunTarget):
        return f"https://{target.host}/{target.owner}/{target.repo}/actions/runs/{target.run_id}" + (
            f"/attempts/{target.attempt}" if target.attempt is not None else "")
    if isinstance(target, JobTarget):
        return (
            f"https://{target.host}/{target.owner}/{target.repo}/"
            f"actions/runs/{target.run_id}/job/{target.job_id}"
        )
    assert isinstance(target, WorkflowTarget)
    return (
        f"https://{target.host}/{target.owner}/{target.repo}/"
        f"actions/workflows/{target.workflow_path}"
    )


def _target_kind(target: ResolvedTarget) -> str:
    if isinstance(target, PrTarget):
        return "pr"
    if isinstance(target, RunTarget):
        return "run"
    if isinstance(target, JobTarget):
        return "job"
    return "workflow"
