#!/usr/bin/env python3
"""Report a red main verification ``CI`` run on one deduplicated tracker issue (issue #11361).

``.github/workflows/main-ci-notify.yml`` runs this script after every completed
``CI`` workflow run.  All the decisions live here so they can be unit-tested;
the workflow YAML only gates the trigger, mints the App token and calls it.

Why it exists
-------------
Main is verified by ``ci.yml``'s hourly / nightly ``schedule`` and by
``workflow_dispatch`` (Issue #5986), not on every merge, so a red main has no
PR to show it.  The scheduled runs stayed red from 2026-11-09 to 2026-12-01
with nothing filed (#11350).  ``release-pr.yml`` comments red release gates on
its own status issue and ``ecosystem-drift.yml`` files one deduplicated issue;
this gives ``ci.yml`` the same treatment.

What one run does
-----------------
1. **Gate.**  Fetch the run and keep only a main verification run: workflow
   path :data:`CI_WORKFLOW_PATH`, ``head_branch == main``, event in
   :data:`MAIN_CI_EVENTS`, ``status == completed``.  Anything else (a
   ``pull_request`` or ``merge_group`` run) is ignored, whatever invoked the
   script.
2. **Conclusion.**  ``failure`` / ``timed_out`` (:data:`RED_CONCLUSIONS`) is
   red and reported (step 3).  ``success`` is green and may recover (step 4).
   Anything else -- ``cancelled`` above all -- is ignored: a cancelled run is
   not a verdict.
3. **Red report.**  The failing jobs are the run's jobs whose conclusion is
   neither success nor skipped (:data:`JOB_OK_CONCLUSIONS`); their sorted
   names are fingerprinted in :data:`JOBS_MARKER_TEMPLATE`.  Then:
   - no open tracker -> **create** it (title :data:`TRACKING_ISSUE_TITLE`, label
     :data:`TRACKING_LABEL`, body = :data:`TRACKER_MARKER` + the first report);
   - open tracker -> **comment** only when the failing job set changed since
     the last report, the last report was a recovery note, or
     :data:`HEARTBEAT` (24 h) elapsed since it.  Otherwise nothing: the hourly
     cron would otherwise add 24 identical comments a day.
4. **Green recovery.**  With an open tracker whose latest report is not already
   a recovery note, post **one** recovery comment (green run URL + SHA).  The
   tracker is left open on purpose (curator decision 2026-12-01): a human or
   the fleet closes it once the follow-up is done.  Later green runs stay
   silent until main goes red again.

"Reports" are the tracker body (the first one) and every comment carrying a
``main-ci-notify`` marker; a comment without a marker is human chatter and
never resets the 24 h clock.  Their time is the forge-assigned ``created_at``.

Tokens
------
Reads (the run, its jobs, open issues, comments) use ``GH_TOKEN`` -- the
workflow's ``GITHUB_TOKEN`` (``actions: read``, ``issues: read``): the
loom-fleet-dispatch App has no ``actions`` permission.  Writes (create the
tracker, comment) use ``NOTIFY_TOKEN`` -- a ``loom-fleet-dispatch`` App token.
Issues must not be created with ``GITHUB_TOKEN``:
``label-external-issues.yml`` trusts only explicit Loom App ids, so a
``github-actions[bot]`` issue would be labeled ``external`` and trip
``assert-no-bot-external.yml``.

Usage
-----
    uv run python scripts/ci/report_main_ci_failure.py --run-id 46578004390
    uv run python scripts/ci/report_main_ci_failure.py --run-id 46578004390 --dry-run

``--repo`` defaults to ``$GITHUB_REPOSITORY``.  ``--dry-run`` decides and
prints but writes nothing (and needs no App token).

Exit codes
----------
    0 -- done (reported, commented, recovered, ignored, no-op or dry-run).
    1 -- a GitHub API call failed, or a write had no App token.
    2 -- usage error.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, TextIO

DEFAULT_REPO_SLUG = "2AMLogic/kicad-tools"
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
BASE_BRANCH = "main"
#: ``ci.yml`` events that verify main itself (Issue #5986): the hourly / nightly
#: schedule and workflow_dispatch.  Same set as ``release_plan.MAIN_CI_EVENTS``
#: minus the pre-#5986 ``push`` runs.
MAIN_CI_EVENTS: tuple[str, ...] = ("schedule", "workflow_dispatch")
TRACKING_ISSUE_TITLE = "Main verification CI is red"
TRACKING_LABEL = "loom:triage"
#: Marks the tracker issue body as filed by this script.
TRACKER_MARKER = "<!-- main-ci-notify:tracker -->"
#: Marks a comment as the (single) recovery note for a green run.
RECOVERED_MARKER = "<!-- main-ci-notify:recovered -->"
#: Embedded in every red report; ``<hash>`` is :func:`fingerprint` of the failing jobs.
JOBS_MARKER_TEMPLATE = "<!-- main-ci-notify:jobs={fingerprint} -->"
#: Run conclusions that mean main is red (``timed_out`` is red in the Actions UI).
RED_CONCLUSIONS: frozenset[str] = frozenset({"failure", "timed_out"})
GREEN_CONCLUSION = "success"
#: A job of a red run is listed as failing unless it passed or was skipped, so a
#: job cancelled by its ``timeout-minutes`` is listed rather than hidden.
JOB_OK_CONCLUSIONS: frozenset[str] = frozenset({"success", "skipped", "neutral"})
#: A red run with an unchanged failing job set comments at most this often.
HEARTBEAT = _dt.timedelta(hours=24)
PER_PAGE = 100
#: Lists longer than this are truncated with a warning instead of paging forever.
MAX_PAGES = 20
#: GitHub rejects an issue/comment body over 65,536 characters (Issue #7561).
GITHUB_BODY_LIMIT = 65_536

_JOBS_MARKER = re.compile(r"<!-- main-ci-notify:jobs=(?P<fingerprint>[0-9a-f]{12}) -->")
_FRACTION = re.compile(r"\.(?P<digits>\d+)")

_TRACKER_FOOTER = (
    "This is the single tracker for red main verification runs (issue #11361), filed by "
    "`.github/workflows/main-ci-notify.yml`. A new comment is added only when the failing job "
    "set changes or once every 24 hours while main stays red. A green run adds a recovery "
    "note and leaves this issue open; close it once the follow-up is done."
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


class NotifyError(RuntimeError):
    """A GitHub API call failed, or a write was attempted without the App token."""


# --- the run -----------------------------------------------------------------------


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    return "" if value is None else str(value)


@dataclass(frozen=True)
class Run:
    """The subset of a workflow run that the gate and the reports read."""

    id: int
    path: str
    event: str
    status: str
    conclusion: str
    head_branch: str
    head_sha: str
    html_url: str

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Run:
        return cls(
            id=int(payload["id"]),
            path=_text(payload, "path"),
            event=_text(payload, "event"),
            status=_text(payload, "status"),
            conclusion=_text(payload, "conclusion"),
            head_branch=_text(payload, "head_branch"),
            head_sha=_text(payload, "head_sha"),
            html_url=_text(payload, "html_url"),
        )

    def is_main_verification(self) -> bool:
        """A completed ``ci.yml`` run on ``main`` from the schedule or a dispatch."""
        return (
            self.path == CI_WORKFLOW_PATH
            and self.head_branch == BASE_BRANCH
            and self.event in MAIN_CI_EVENTS
            and self.status == "completed"
        )


# --- reports -----------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    """One report on the tracker: its body (the first one) or a marked comment."""

    at: _dt.datetime
    fingerprint: str | None  # None: a recovery note

    @property
    def recovered(self) -> bool:
        return self.fingerprint is None


def fingerprint(job_names: Iterable[str]) -> str:
    """A short, order-insensitive digest of the failing job set."""
    return hashlib.sha256("\n".join(sorted(job_names)).encode()).hexdigest()[:12]


def jobs_marker(job_fingerprint: str) -> str:
    return JOBS_MARKER_TEMPLATE.format(fingerprint=job_fingerprint)


def parse_jobs_marker(text: str) -> str | None:
    match = _JOBS_MARKER.search(text)
    return match.group("fingerprint") if match else None


def parse_time(text: str) -> _dt.datetime:
    """Parse a GitHub timestamp (RFC 3339) into an aware UTC datetime."""
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    value = _FRACTION.sub(
        lambda match: "." + match.group("digits")[:6].ljust(6, "0"), value, count=1
    )
    parsed = _dt.datetime.fromisoformat(value)
    return parsed.replace(tzinfo=_dt.timezone.utc) if parsed.tzinfo is None else parsed


def reports(tracker: dict[str, Any], comments: Iterable[dict[str, Any]]) -> list[Report]:
    """Every report on the tracker, oldest first; its body is the first one."""
    found: list[Report] = []
    for entry in (tracker, *comments):
        body = _text(entry, "body")
        marked = parse_jobs_marker(body)
        if marked is not None:
            found.append(Report(parse_time(_text(entry, "created_at")), marked))
        elif RECOVERED_MARKER in body:
            found.append(Report(parse_time(_text(entry, "created_at")), None))
    found.sort(key=lambda report: report.at)
    return found


def failing_jobs(jobs: Iterable[dict[str, Any]]) -> tuple[str, ...]:
    """Sorted names of the jobs that neither passed nor were skipped."""
    return tuple(
        sorted(
            _text(job, "name") for job in jobs if _text(job, "conclusion") not in JOB_OK_CONCLUSIONS
        )
    )


# --- rendering ---------------------------------------------------------------------


def _run_line(run: Run) -> str:
    return f"- Run: {run.html_url} (`{run.event}`, run id {run.id})"


def render_report(
    run: Run,
    failing: Sequence[str],
    job_fingerprint: str,
    *,
    tracker: bool,
    note: str = "",
) -> str:
    """The body of a red report: the tracker's when ``tracker``, else a comment's."""
    lines = [
        (TRACKER_MARKER + "\n" if tracker else "")
        + "The main verification run of `.github/workflows/ci.yml` is **red**.",
    ]
    if note:
        lines += ["", note]
    lines += ["", _run_line(run), f"- Head SHA: `{run.head_sha}`"]
    if failing:
        lines.append(f"- Failing jobs ({len(failing)}):")
        lines += [f"  - {name}" for name in failing]
    else:
        lines.append("- Failing jobs: none reported; see the run.")
    lines += ["", _TRACKER_FOOTER, "", jobs_marker(job_fingerprint)]
    return "\n".join(lines)


def render_recovery(run: Run) -> str:
    return "\n".join(
        [
            "**Recovered.** The main verification run of `.github/workflows/ci.yml` "
            "is green again.",
            "",
            _run_line(run),
            f"- Head SHA: `{run.head_sha}`",
            "",
            "The tracker stays open for the follow-up; close it once the fixes for the "
            "failing jobs above have landed.",
            "",
            RECOVERED_MARKER,
        ]
    )


# --- the decision ------------------------------------------------------------------


@dataclass
class Decision:
    """What one run did (or, with ``--dry-run``, would do) with the tracker."""

    action: str  # ignore | noop | create | comment | recover
    reason: str
    body: str = ""
    fingerprint: str | None = None
    failing_jobs: tuple[str, ...] = ()
    number: int | None = None  # the tracker: found, or created by this run
    run: Run | None = None

    @property
    def writes(self) -> bool:
        return self.action in ("create", "comment", "recover")


def decide(
    run: Run,
    jobs: Sequence[dict[str, Any]],
    tracker: dict[str, Any] | None,
    comments: Sequence[dict[str, Any]],
    *,
    now: _dt.datetime,
) -> Decision:
    """Pure decision for a gated run; ``jobs`` is read for red runs only."""
    if run.conclusion in RED_CONCLUSIONS:
        failing = failing_jobs(jobs)
        marked = fingerprint(failing)
        if tracker is None:
            return Decision(
                "create",
                "first red run: no open tracker",
                render_report(run, failing, marked, tracker=True),
                marked,
                failing,
            )
        history = reports(tracker, comments)
        last = history[-1] if history else None
        if last is None:
            return Decision(
                "comment",
                "tracker has no report yet",
                render_report(run, failing, marked, tracker=False),
                marked,
                failing,
            )
        if last.recovered:
            return Decision(
                "comment",
                "main went red again after a recovery note",
                render_report(
                    run,
                    failing,
                    marked,
                    tracker=False,
                    note="Main went red again after the recovery note below.",
                ),
                marked,
                failing,
            )
        if last.fingerprint != marked:
            return Decision(
                "comment",
                "failing job set changed since the last report",
                render_report(
                    run,
                    failing,
                    marked,
                    tracker=False,
                    note="The failing job set changed since the last report.",
                ),
                marked,
                failing,
            )
        age = now - last.at
        if age >= HEARTBEAT:
            return Decision(
                "comment",
                f"same failing job set, last report {_hours(age)} ago (>= 24 h)",
                render_report(
                    run,
                    failing,
                    marked,
                    tracker=False,
                    note="Same failing job set as the last report; posted because 24 h "
                    "have elapsed.",
                ),
                marked,
                failing,
            )
        return Decision(
            "noop",
            f"same failing job set, last report {_hours(age)} ago (< 24 h)",
            fingerprint=marked,
            failing_jobs=failing,
        )
    if run.conclusion == GREEN_CONCLUSION:
        if tracker is None:
            return Decision("noop", "green run and no open tracker")
        history = reports(tracker, comments)
        if history and history[-1].recovered:
            return Decision("noop", "green run; recovery already noted")
        return Decision("recover", "green run with an open tracker", render_recovery(run))
    return Decision("ignore", f"conclusion {run.conclusion!r} is neither red nor green")


def _hours(delta: _dt.timedelta) -> str:
    return f"{delta.total_seconds() / 3600:.1f} h"


# --- forge (GitHub via gh) ---------------------------------------------------------


class Forge:
    """GitHub access through ``gh api``: reads with GH_TOKEN, writes with NOTIFY_TOKEN."""

    def __init__(
        self,
        slug: str,
        write_token: str | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.slug = slug
        self.write_token = write_token
        self._runner = runner

    def api(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> Any:
        target = path.format(repo=f"repos/{self.slug}")
        env = dict(os.environ)
        if write:
            if not self.write_token:
                raise NotifyError(f"{method} {target}: no NOTIFY_TOKEN for a write")
            env["GH_TOKEN"] = self.write_token
        cmd = ["gh", "api", "-X", method, target]
        if body is not None:
            cmd += ["--input", "-"]
        proc = self._runner(
            cmd,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if proc.returncode != 0:
            raise NotifyError(f"gh api {method} {target} failed: {proc.stderr.strip()}")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _paged(self, path: str, *, key: str | None = None, **query: str) -> list[dict[str, Any]]:
        """Every item of a list endpoint: follow ``page`` until a short page.

        The issues and comments endpoints answer with a bare array; the jobs
        endpoint wraps its array in an object, so ``key`` names the member to
        read from each page.
        """
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            params = urllib.parse.urlencode({**query, "per_page": PER_PAGE, "page": page})
            payload = self.api(f"{path}?{params}")
            chunk = payload[key] if key is not None else payload
            items.extend(chunk)
            if len(chunk) < PER_PAGE:
                return items
        print(
            f"warning: {path} has more than {MAX_PAGES * PER_PAGE} items; the rest were not read",
            file=sys.stderr,
        )
        return items

    # reads
    def run(self, run_id: int) -> Run:
        return Run.from_payload(self.api(f"{{repo}}/actions/runs/{run_id}"))

    def run_jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self._paged(f"{{repo}}/actions/runs/{run_id}/jobs", key="jobs", filter="latest")

    def open_tracker(self) -> dict[str, Any] | None:
        """The oldest open issue with the exact tracker title; a PR never counts."""
        found = [
            issue
            for issue in self._paged("{repo}/issues", state="open")
            if issue.get("title") == TRACKING_ISSUE_TITLE and "pull_request" not in issue
        ]
        if not found:
            return None
        found.sort(key=lambda issue: int(issue["number"]))
        if len(found) > 1:
            numbers = ", ".join(f"#{int(issue['number'])}" for issue in found)
            print(
                f"warning: {len(found)} open trackers titled {TRACKING_ISSUE_TITLE!r} "
                f"({numbers}); using the oldest",
                file=sys.stderr,
            )
        return found[0]

    def comments(self, number: int) -> list[dict[str, Any]]:
        return self._paged(f"{{repo}}/issues/{number}/comments")

    # writes
    def create_tracker(self, body: str) -> int:
        created = self.api(
            "{repo}/issues",
            method="POST",
            body={"title": TRACKING_ISSUE_TITLE, "body": body, "labels": [TRACKING_LABEL]},
            write=True,
        )
        return int(created["number"])

    def comment(self, number: int, body: str) -> None:
        self.api(
            f"{{repo}}/issues/{number}/comments", method="POST", body={"body": body}, write=True
        )


# --- one run -----------------------------------------------------------------------


def process(
    forge: Forge,
    run_id: int,
    *,
    dry_run: bool = False,
    now: _dt.datetime | None = None,
) -> Decision:
    """Inspect ``run_id`` and file / comment on / recover the tracker."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    run = forge.run(run_id)
    if not run.is_main_verification():
        return Decision(
            "ignore",
            f"{run.event!r} run of {run.path} on {run.head_branch!r} ({run.status}) "
            "is not a main verification run",
            run=run,
        )
    if run.conclusion not in RED_CONCLUSIONS and run.conclusion != GREEN_CONCLUSION:
        return Decision(
            "ignore", f"conclusion {run.conclusion!r} is neither red nor green", run=run
        )
    jobs = forge.run_jobs(run_id) if run.conclusion in RED_CONCLUSIONS else []
    tracker = forge.open_tracker()
    comments = forge.comments(int(tracker["number"])) if tracker is not None else []
    decision = decide(run, jobs, tracker, comments, now=now)
    decision.run = run
    if tracker is not None:
        decision.number = int(tracker["number"])
    if dry_run:
        return decision
    if decision.action == "create":
        decision.number = forge.create_tracker(decision.body)
    elif decision.action in ("comment", "recover"):
        assert decision.number is not None  # a comment needs the tracker found above
        forge.comment(decision.number, decision.body)
    return decision


#: (what was done, what a dry run would do) for each writing action.
_OUTCOME = {
    "create": ("filed new tracker #{number}", "would file a new tracker"),
    "comment": (
        "commented on tracker #{number}",
        "would comment on tracker #{number}",
    ),
    "recover": (
        "added the recovery note to tracker #{number}",
        "would add the recovery note to tracker #{number}",
    ),
}


def render_outcome(
    decision: Decision, *, dry_run: bool = False, stream: TextIO | None = None
) -> None:
    """Print the run's outcome: an annotation, the summary and (dry-run) the body."""
    stream = stream or sys.stdout
    done, planned = _OUTCOME.get(decision.action, ("nothing posted", "nothing to post"))
    where = (planned if dry_run else done).format(number=decision.number)
    level = "::warning::" if decision.action in ("create", "comment") else "::notice::"
    run = decision.run
    run_id = run.id if run is not None else "?"
    print(
        f"{level}main verification run {run_id}: {decision.action} ({decision.reason}); {where}",
        file=stream,
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(_summary_markdown(decision))
    if dry_run and decision.writes:
        print(f"--- would post ---\n{decision.body}\n--- end ---", file=stream)


def _summary_markdown(decision: Decision) -> str:
    lines = ["## Main CI notify", ""]
    if decision.run is not None:
        run = decision.run
        lines += [f"- Run: {run.html_url} (`{run.event}`) at `{run.head_sha}`"]
    lines.append(f"- Decision: **{decision.action}** -- {decision.reason}")
    if decision.failing_jobs:
        lines.append("- Failing jobs: " + ", ".join(f"`{name}`" for name in decision.failing_jobs))
    if decision.number is not None:
        lines.append(f'- Tracker: "{TRACKING_ISSUE_TITLE}" #{decision.number}')
    else:
        lines.append("- Tracker: none open")
    return "\n".join(lines) + "\n"


def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive run id")
    return value


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner = subprocess.run,
    now: _dt.datetime | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Report a red main verification CI run on the tracker issue."
    )
    parser.add_argument(
        "--run-id", type=_positive_int, required=True, help="completed CI run to inspect"
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPO_SLUG,
        help="owner/repo (default: $GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="decide and print, but create and comment nothing (no App token needed)",
    )
    parser.add_argument("--json", action="store_true", help="print the decision as JSON")
    args = parser.parse_args(argv)

    forge = Forge(args.repo, write_token=os.environ.get("NOTIFY_TOKEN"), runner=runner)
    try:
        decision = process(forge, args.run_id, dry_run=args.dry_run, now=now)
    except NotifyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(f"::error title=main-ci-notify::reporting CI run {args.run_id} failed: {exc}")
        return 1
    if args.json:
        print(json.dumps(asdict(decision), indent=2))
    else:
        render_outcome(decision, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
