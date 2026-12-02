"""Tests for ``scripts/ci/report_main_ci_failure.py`` (issue #11361).

``.github/workflows/main-ci-notify.yml`` runs the script after every completed
``CI`` run. The script decides whether a red main verification run needs a new
tracker issue, a comment on the open one, or nothing at all, so every state
transition is pinned here against an in-memory fake of the ``gh api`` surface:
first red run, repeat red run with the same jobs (silent inside 24 h, a
heartbeat after it), a changed failing job set, the green recovery (one note,
tracker left open) and the ignored cases (cancelled, PR / merge-queue /
non-main runs). The workflow's own trigger gate and read/write token split are
pinned too, by evaluating its expressions rather than matching their text.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "report_main_ci_failure.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "main-ci-notify.yml"


def _load_module():
    spec = importlib.util.spec_from_file_location("report_main_ci_failure", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["report_main_ci_failure"] = module
    spec.loader.exec_module(module)
    return module


rm = _load_module()

READ_TOKEN = "gh-read-token"
APP_TOKEN = "app-token"
RUN_ID = 46578004390
SHA = "3218542799cc76981c424a9112619e2bf897b48d"
RUN_URL = f"https://github.com/o/r/actions/runs/{RUN_ID}"
FAILING = ("Routed PCB DRC Check", "Test (bulk 1/2)")
PASSING = ("Lint & Format", "Type Check")
NOW = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
HOUR = dt.timedelta(hours=1)


def _iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_payload(
    *,
    conclusion: str | None = "failure",
    event: str = "schedule",
    head_branch: str = "main",
    path: str = ".github/workflows/ci.yml",
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "id": RUN_ID,
        "name": "CI",
        "path": path,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "head_branch": head_branch,
        "head_sha": SHA,
        "html_url": RUN_URL,
    }


def _job(name: str, conclusion: str = "failure") -> dict[str, Any]:
    return {"id": len(name), "name": name, "status": "completed", "conclusion": conclusion}


def _jobs_payload(
    *, failing: tuple[str, ...] = FAILING, passing: tuple[str, ...] = PASSING
) -> list[dict[str, Any]]:
    return [_job(name) for name in failing] + [_job(name, "success") for name in passing]


def _report_body(failing: tuple[str, ...]) -> str:
    return f"red run\n{rm.jobs_marker(rm.fingerprint(failing))}\n"


# --- an in-memory fake of the ``gh api`` surface ---------------------------------
#
# The real ``Forge`` runs unchanged; only ``subprocess.run`` is replaced. Every
# call is routed like the REST endpoint it names and recorded with the token
# it carried, so the read/write split is asserted from the outside.


class FakeGitHub:
    def __init__(self) -> None:
        self.run = _run_payload()
        self.jobs: list[dict[str, Any]] = _jobs_payload()
        self.issues: list[dict[str, Any]] = []  # every open issue, tracker included
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, str, str]] = []  # (method, path without query, token)
        self.write_bodies: list[Any] = []
        self.next_id = 5000
        self.fail_method: str | None = None  # every call with this method fails

    # fixtures
    def add_tracker(
        self, *, failing: tuple[str, ...] | None, at: dt.datetime, number: int = 900
    ) -> dict[str, Any]:
        body = "" if failing is None else _report_body(failing)
        issue = {
            "number": number,
            "title": rm.TRACKING_ISSUE_TITLE,
            "body": body,
            "created_at": _iso(at),
            "labels": [{"name": rm.TRACKING_LABEL}],
        }
        self.issues.append(issue)
        self.comments[number] = []
        return issue

    def add_comment(self, number: int, body: str, at: dt.datetime) -> dict[str, Any]:
        comment = {"id": self.next_id, "body": body, "created_at": _iso(at)}
        self.next_id += 1
        self.comments[number].append(comment)
        return comment

    @property
    def writes(self) -> list[tuple[str, str, str]]:
        return [call for call in self.calls if call[0] != "GET"]

    # the subprocess.run stand-in
    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["gh", "api", "-X"], cmd
        method, target = cmd[3], cmd[4]
        parts = urlsplit(target)
        token = (kwargs.get("env") or {}).get("GH_TOKEN", "")
        self.calls.append((method, parts.path, token))
        if method == self.fail_method:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=f"gh: simulated {method} failure (HTTP 500)"
            )
        body = json.loads(kwargs["input"]) if kwargs.get("input") else None
        if method != "GET":
            self.write_bodies.append(body)
        payload = self._route(method, parts.path, parse_qs(parts.query), body)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    def _route(self, method: str, path: str, query: dict[str, list[str]], body: Any) -> Any:
        page = int(query.get("page", ["1"])[0])
        per_page = int(query.get("per_page", ["30"])[0])
        rest = [s for s in path.split("/") if s]
        assert rest[:3] == ["repos", "o", "r"], path
        rest = rest[3:]
        if rest[:2] == ["actions", "runs"] and len(rest) == 3:
            assert method == "GET", path
            return self.run
        if rest[:2] == ["actions", "runs"] and rest[3:] == ["jobs"]:
            assert method == "GET", path
            assert query.get("filter") == ["latest"], path
            return {"total_count": len(self.jobs), "jobs": self._page(self.jobs, page, per_page)}
        if rest == ["issues"] and method == "GET":
            assert query.get("state") == ["open"], path
            return self._page(self.issues, page, per_page)
        if len(rest) == 3 and rest[0] == "issues" and rest[2] == "comments":
            number = int(rest[1])
            if method == "GET":
                return self._page(self.comments[number], page, per_page)
            assert method == "POST", path
            comment = {"id": self.next_id, "body": body["body"], "created_at": _iso(NOW)}
            self.next_id += 1
            self.comments[number].append(comment)
            return comment
        if rest == ["issues"] and method == "POST":
            issue = {
                "number": self.next_id,
                "title": body["title"],
                "body": body["body"],
                "labels": [{"name": name} for name in body.get("labels", [])],
                "created_at": _iso(NOW),
            }
            self.next_id += 1
            self.issues.append(issue)
            self.comments[issue["number"]] = []
            return issue
        raise AssertionError(f"unexpected call: {method} {path}")

    def _page(self, items: list[dict[str, Any]], page: int, per_page: int) -> list[dict[str, Any]]:
        start = (page - 1) * per_page
        return items[start : start + per_page]


def _process(
    gh: FakeGitHub,
    *,
    run_id: int = RUN_ID,
    dry_run: bool = False,
    now: dt.datetime = NOW,
) -> Any:
    forge = rm.Forge("o/r", write_token=APP_TOKEN, runner=gh)
    return rm.process(forge, run_id, dry_run=dry_run, now=now)


# --- first red run ----------------------------------------------------------------


def test_first_red_run_creates_the_tracker() -> None:
    gh = FakeGitHub()
    decision = _process(gh)

    assert decision.action == "create"
    assert decision.failing_jobs == tuple(sorted(FAILING))
    [(method, path, token)] = gh.writes
    assert (method, path, token) == ("POST", "repos/o/r/issues", APP_TOKEN)
    issue = gh.issues[0]
    assert issue["title"] == rm.TRACKING_ISSUE_TITLE
    assert [label["name"] for label in issue["labels"]] == [rm.TRACKING_LABEL]
    body = issue["body"]
    assert rm.TRACKER_MARKER in body
    assert rm.jobs_marker(decision.fingerprint) in body
    for name in FAILING:
        assert f"- {name}" in body
    for name in PASSING:
        assert name not in body
    assert SHA in body
    assert RUN_URL in body
    assert "`schedule`" in body
    assert decision.number == issue["number"]
    assert len(body) < rm.GITHUB_BODY_LIMIT


def test_workflow_dispatch_run_is_reported_too() -> None:
    gh = FakeGitHub()
    gh.run = _run_payload(event="workflow_dispatch")
    decision = _process(gh)
    assert decision.action == "create"
    assert "`workflow_dispatch`" in gh.issues[0]["body"]


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_red_conclusions_are_reported(conclusion: str) -> None:
    gh = FakeGitHub()
    gh.run = _run_payload(conclusion=conclusion)
    assert _process(gh).action == "create"


def test_failing_jobs_exclude_passed_and_skipped_ones() -> None:
    gh = FakeGitHub()
    gh.jobs = _jobs_payload() + [_job("Detect Changes", "skipped"), _job("X", "neutral")]
    decision = _process(gh)
    assert decision.failing_jobs == tuple(sorted(FAILING))


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_jobs_cancelled_or_timed_out_in_a_red_run_are_listed(conclusion: str) -> None:
    gh = FakeGitHub()
    gh.jobs = [_job("Board 03 End-to-End (LVS-only)", conclusion), _job("Test", "success")]
    assert _process(gh).failing_jobs == ("Board 03 End-to-End (LVS-only)",)


def test_jobs_are_read_from_every_page() -> None:
    gh = FakeGitHub()
    gh.jobs = [_job(f"ok {i}", "success") for i in range(rm.PER_PAGE)] + [_job("Late failure")]
    assert _process(gh).failing_jobs == ("Late failure",)
    jobs_calls = [path for _, path, _ in gh.calls if path.endswith("/jobs")]
    assert len(jobs_calls) == 2


# --- repeat red runs ----------------------------------------------------------------


def test_repeat_red_run_with_the_same_jobs_within_24h_is_a_noop() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 2 * HOUR)
    decision = _process(gh)

    assert decision.action == "noop"
    assert gh.writes == []
    assert gh.comments[900] == []


def test_repeat_red_run_at_exactly_24h_heartbeats() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - rm.HEARTBEAT)
    decision = _process(gh)
    assert decision.action == "comment"
    assert "24 h" in decision.body
    [(method, path, token)] = gh.writes
    assert (method, path, token) == ("POST", "repos/o/r/issues/900/comments", APP_TOKEN)
    [comment] = gh.comments[900]
    assert rm.jobs_marker(decision.fingerprint) in comment["body"]
    assert RUN_URL in comment["body"]


def test_repeat_red_run_just_inside_24h_is_a_noop() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - rm.HEARTBEAT + dt.timedelta(minutes=1))
    assert _process(gh).action == "noop"


def test_heartbeat_clock_restarts_at_the_latest_report_comment() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 30 * HOUR)
    gh.add_comment(900, _report_body(FAILING), NOW - 3 * HOUR)
    assert _process(gh).action == "noop"


def test_heartbeat_comments_daily_while_the_job_set_is_unchanged() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 30 * HOUR)
    gh.add_comment(900, _report_body(FAILING), NOW - 25 * HOUR)
    decision = _process(gh)
    assert decision.action == "comment"
    assert "24 h" in decision.body


def test_repeat_red_run_with_changed_jobs_comments_immediately() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=("Test (bulk 1/2)",), at=NOW - dt.timedelta(minutes=10))
    decision = _process(gh)

    assert decision.action == "comment"
    assert decision.reason.startswith("failing job set changed")
    [comment] = gh.comments[900]
    assert "- Routed PCB DRC Check" in comment["body"]
    assert rm.jobs_marker(rm.fingerprint(FAILING)) in comment["body"]


def test_a_shrinking_job_set_comments_immediately_too() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING + ("Board 02 End-to-End",), at=NOW - HOUR)
    decision = _process(gh)
    assert decision.action == "comment"
    assert "Board 02 End-to-End" not in decision.body


def test_tracker_without_any_report_is_commented_on() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=None, at=NOW - HOUR)
    assert _process(gh).action == "comment"


def test_non_report_comments_do_not_count_as_reports() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 30 * HOUR)
    gh.add_comment(900, "Looking into the DRC failure.", NOW - HOUR)
    assert _process(gh).action == "comment"


# --- green runs --------------------------------------------------------------------


def test_green_run_with_an_open_tracker_posts_one_recovery_note() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 3 * HOUR)
    gh.run = _run_payload(conclusion="success")
    decision = _process(gh)

    assert decision.action == "recover"
    [(method, path, token)] = gh.writes
    assert (method, path, token) == ("POST", "repos/o/r/issues/900/comments", APP_TOKEN)
    [comment] = gh.comments[900]
    assert rm.RECOVERED_MARKER in comment["body"]
    assert RUN_URL in comment["body"]
    assert SHA in comment["body"]
    # No auto-close: nothing but the comment was written (curator note).
    assert gh.write_bodies == [{"body": comment["body"]}]


def test_recovery_note_is_not_repeated_by_later_green_runs() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 30 * HOUR)
    gh.add_comment(900, f"green\n{rm.RECOVERED_MARKER}", NOW - HOUR)
    gh.run = _run_payload(conclusion="success")
    decision = _process(gh)
    assert decision.action == "noop"
    assert gh.writes == []
    assert len(gh.comments[900]) == 1


def test_green_run_with_no_open_tracker_is_a_noop() -> None:
    gh = FakeGitHub()
    gh.run = _run_payload(conclusion="success")
    decision = _process(gh)
    assert decision.action == "noop"
    assert gh.writes == []


def test_green_run_reads_no_jobs() -> None:
    gh = FakeGitHub()
    gh.run = _run_payload(conclusion="success")
    _process(gh)
    assert not any(path.endswith("/jobs") for _, path, _ in gh.calls)


def test_red_again_after_a_recovery_note_comments() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 30 * HOUR)
    gh.add_comment(900, f"green\n{rm.RECOVERED_MARKER}", NOW - HOUR)
    decision = _process(gh)
    assert decision.action == "comment"
    assert decision.reason.startswith("main went red again")


# --- ignored runs ------------------------------------------------------------------


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "action_required", None])
def test_cancelled_and_other_conclusions_are_ignored(conclusion: str | None) -> None:
    gh = FakeGitHub()
    gh.run = _run_payload(conclusion=conclusion)
    decision = _process(gh)
    assert decision.action == "ignore"
    assert gh.writes == []
    assert len(gh.calls) == 1  # the run lookup only


@pytest.mark.parametrize(
    "payload",
    [
        _run_payload(event="pull_request", head_branch="feature/x"),
        _run_payload(event="merge_group"),
        _run_payload(event="push"),
        _run_payload(head_branch="release/v1.2.3"),
        _run_payload(path=".github/workflows/slow-tests.yml"),
        _run_payload(status="in_progress", conclusion=None),
    ],
    ids=lambda p: f"{p['event']}-{p['head_branch']}-{Path(p['path']).stem}-{p['status']}",
)
def test_non_main_verification_runs_are_ignored(payload: dict[str, Any]) -> None:
    gh = FakeGitHub()
    gh.run = payload
    decision = _process(gh)
    assert decision.action == "ignore"
    assert gh.writes == []
    assert len(gh.calls) == 1


# --- tracker selection --------------------------------------------------------------


def test_tracker_is_matched_by_exact_title_among_open_issues() -> None:
    gh = FakeGitHub()
    gh.issues = [
        {
            "number": 10,
            "title": "Main verification CI is red again?",
            "body": "",
            "created_at": _iso(NOW),
        },
        {
            "number": 11,
            "title": rm.TRACKING_ISSUE_TITLE,
            "body": "",
            "created_at": _iso(NOW),
            "pull_request": {"url": "u"},
        },
    ]
    gh.run = _run_payload(conclusion="success")
    # Neither the look-alike title nor the same-title PR is the tracker.
    assert _process(gh).action == "noop"
    assert gh.writes == []


def test_oldest_tracker_wins_when_more_than_one_is_open() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=None, at=NOW - 3 * HOUR, number=901)
    gh.add_tracker(failing=None, at=NOW - HOUR, number=902)
    decision = _process(gh)
    assert decision.number == 901
    assert [path for _, path, _ in gh.writes] == ["repos/o/r/issues/901/comments"]


def test_open_issues_are_read_from_every_page() -> None:
    gh = FakeGitHub()
    # A full first page of unrelated issues: the tracker sits on page two.
    gh.issues = [
        {"number": i, "title": f"unrelated {i}", "body": "", "created_at": _iso(NOW)}
        for i in range(rm.PER_PAGE)
    ]
    gh.add_tracker(failing=FAILING, at=NOW - HOUR, number=77)
    assert _process(gh).number == 77
    list_calls = [path for _, path, _ in gh.calls if path == "repos/o/r/issues"]
    assert len(list_calls) == 2


def test_tracker_comments_are_read_from_every_page() -> None:
    gh = FakeGitHub()
    gh.add_tracker(failing=FAILING, at=NOW - 40 * HOUR)
    for i in range(rm.PER_PAGE):
        gh.add_comment(900, f"chatter {i}", NOW - 50 * HOUR)
    # A fresh report on page two reset the 24 h clock an hour ago; read alone,
    # the tracker body (40 h old) would call for a heartbeat.
    gh.add_comment(900, _report_body(FAILING), NOW - HOUR)
    assert _process(gh).action == "noop"
    comment_calls = [path for _, path, _ in gh.calls if path.endswith("/comments")]
    assert len(comment_calls) == 2


# --- fingerprints and markers -------------------------------------------------------


def test_fingerprint_is_order_insensitive_and_set_sensitive() -> None:
    assert rm.fingerprint(["b", "a"]) == rm.fingerprint(["a", "b"])
    assert rm.fingerprint(["a"]) != rm.fingerprint(["a", "b"])
    assert re.fullmatch(r"[0-9a-f]{12}", rm.fingerprint(FAILING))


def test_jobs_marker_round_trips_through_a_body() -> None:
    fp = rm.fingerprint(FAILING)
    body = f"header\n\n{rm.jobs_marker(fp)}\nfooter"
    assert rm.parse_jobs_marker(body) == fp
    assert rm.parse_jobs_marker("no marker here") is None


def test_reports_come_from_the_tracker_body_and_marked_comments_oldest_first() -> None:
    tracker = {"body": _report_body(("a",)), "created_at": _iso(NOW - 3 * HOUR)}
    comments = [
        {"body": f"green\n{rm.RECOVERED_MARKER}", "created_at": _iso(NOW - 2 * HOUR)},
        {"body": "human chatter", "created_at": _iso(NOW - 90 * dt.timedelta(minutes=1))},
        {"body": _report_body(("a", "b")), "created_at": _iso(NOW - HOUR)},
    ]
    reports = rm.reports(tracker, comments)
    assert [(r.fingerprint, r.recovered, r.at) for r in reports] == [
        (rm.fingerprint(("a",)), False, NOW - 3 * HOUR),
        (None, True, NOW - 2 * HOUR),
        (rm.fingerprint(("a", "b")), False, NOW - HOUR),
    ]


def test_reports_without_any_marker_are_empty() -> None:
    assert rm.reports({"body": None, "created_at": _iso(NOW)}, []) == []


def test_process_defaults_now_to_the_wall_clock() -> None:
    real_now = dt.datetime.now(dt.timezone.utc)
    fresh = FakeGitHub()
    fresh.add_tracker(failing=FAILING, at=real_now - 2 * HOUR)
    assert _process(fresh, now=None).action == "noop"
    stale = FakeGitHub()
    stale.add_tracker(failing=FAILING, at=real_now - 25 * HOUR)
    assert _process(stale, now=None).action == "comment"


def test_timestamps_with_offset_or_fraction_parse_to_utc() -> None:
    parsed = rm.parse_time("2026-12-01T17:08:33.375914203+00:00")
    assert parsed == NOW.replace(hour=17, minute=8, second=33, microsecond=375914)
    assert parsed.tzinfo == dt.timezone.utc
    assert rm.parse_time("2026-12-01T17:08:33").tzinfo == dt.timezone.utc


# --- tokens, errors, CLI -----------------------------------------------------------


def test_reads_use_gh_token_and_writes_use_the_app_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", READ_TOKEN)
    gh = FakeGitHub()
    _process(gh)
    assert gh.calls[0] == ("GET", f"repos/o/r/actions/runs/{RUN_ID}", READ_TOKEN)
    assert {token for method, _, token in gh.calls if method == "GET"} == {READ_TOKEN}
    assert {token for method, _, token in gh.calls if method == "POST"} == {APP_TOKEN}


def test_writes_refuse_without_an_app_token() -> None:
    gh = FakeGitHub()
    forge = rm.Forge("o/r", runner=gh)
    with pytest.raises(rm.NotifyError, match="no NOTIFY_TOKEN"):
        rm.process(forge, RUN_ID, now=NOW)
    assert gh.writes == []


def test_dry_run_needs_no_app_token_and_writes_nothing() -> None:
    gh = FakeGitHub()
    forge = rm.Forge("o/r", runner=gh)
    decision = rm.process(forge, RUN_ID, dry_run=True, now=NOW)
    assert decision.action == "create"
    assert gh.writes == []
    assert gh.issues == []


def test_api_failure_surfaces_as_an_error() -> None:
    gh = FakeGitHub()
    gh.fail_method = "POST"
    with pytest.raises(rm.NotifyError, match="POST repos/o/r/issues failed"):
        _process(gh)


def test_read_failure_surfaces_as_an_error() -> None:
    gh = FakeGitHub()
    gh.fail_method = "GET"
    with pytest.raises(rm.NotifyError, match="GET repos/o/r/actions/runs"):
        _process(gh)


def _main_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the workflow's step provides, minus a step summary file."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("NOTIFY_TOKEN", APP_TOKEN)


def test_main_returns_zero_and_prints_the_outcome(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _main_env(monkeypatch)
    gh = FakeGitHub()
    code = rm.main(["--run-id", str(RUN_ID), "--repo", "o/r"], runner=gh, now=NOW)
    assert code == 0
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "create" in out
    assert str(gh.issues[0]["number"]) in out


def test_main_reports_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _main_env(monkeypatch)
    gh = FakeGitHub()
    argv = ["--run-id", str(RUN_ID), "--repo", "o/r", "--json"]
    assert rm.main(argv, runner=gh, now=NOW) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "create"
    assert payload["failing_jobs"] == sorted(FAILING)


def test_main_dry_run_says_what_it_would_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _main_env(monkeypatch)
    monkeypatch.delenv("NOTIFY_TOKEN")  # a dry run must not need the App token
    gh = FakeGitHub()
    argv = ["--run-id", str(RUN_ID), "--repo", "o/r", "--dry-run"]
    assert rm.main(argv, runner=gh, now=NOW) == 0
    out = capsys.readouterr().out
    assert "would file a new tracker" in out
    assert "#None" not in out
    assert "--- would post ---" in out
    assert rm.TRACKER_MARKER in out
    assert gh.writes == []


def test_main_exit_is_nonzero_on_an_api_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _main_env(monkeypatch)
    gh = FakeGitHub()
    gh.fail_method = "GET"
    argv = ["--run-id", str(RUN_ID), "--repo", "o/r"]
    assert rm.main(argv, runner=gh, now=NOW) == 1
    assert "simulated GET failure" in capsys.readouterr().err


def test_main_writes_a_step_summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _main_env(monkeypatch)
    gh = FakeGitHub()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    argv = ["--run-id", str(RUN_ID), "--repo", "o/r"]
    assert rm.main(argv, runner=gh, now=NOW) == 0
    text = summary.read_text()
    assert rm.TRACKING_ISSUE_TITLE in text
    assert RUN_URL in text
    for name in FAILING:
        assert name in text


def test_repo_defaults_to_the_actions_repository(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _main_env(monkeypatch)
    monkeypatch.setenv("GITHUB_REPOSITORY", "2AMLogic/kicad-tools")
    seen: list[str] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd[4])
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="nope")

    assert rm.main(["--run-id", str(RUN_ID)], runner=runner, now=NOW) == 1
    assert seen == [f"repos/2AMLogic/kicad-tools/actions/runs/{RUN_ID}"]
    assert "nope" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["--run-id", "0"], ["--run-id", "abc"]])
def test_run_id_is_required_and_positive(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        rm.main(argv)
    assert exc.value.code == 2


# --- the workflow ------------------------------------------------------------------

# Enough of the GitHub expression language for the job gate: `&&` / `||` with
# JS-style short-circuiting, `==` / `!=`, parentheses, single-quoted strings and
# dotted context paths (a missing path is null). Anything else is a hard error,
# so syntax this cannot parse fails the test loudly instead of silently passing.

_EXPR_TOKEN = re.compile(
    r"\s*(?:(?P<op>&&|\|\||!=|==|\(|\))"
    r"|(?P<str>'(?:[^']|'')*')"
    r"|(?P<path>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*))"
)


def _evaluate(expression: str, context: dict[str, Any]) -> Any:
    tokens: list[str] = []
    pos = 0
    while pos < len(expression):
        match = _EXPR_TOKEN.match(expression, pos)
        assert match is not None, f"cannot tokenize: {expression[pos:]!r}"
        token = match.group("op") or match.group("str") or match.group("path")
        if token:
            tokens.append(token)
        pos = match.end()
    index = 0

    def peek() -> str | None:
        return tokens[index] if index < len(tokens) else None

    def take() -> str:
        nonlocal index
        token = tokens[index]
        index += 1
        return token

    def atom() -> Any:
        token = take()
        if token == "(":
            value = or_expr()
            assert take() == ")"
            return value
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        value: Any = context
        for part in token.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return value

    def comparison() -> Any:
        left = atom()
        while peek() in ("==", "!="):
            operator = take()
            right = atom()
            left = left == right if operator == "==" else left != right
        return left

    def and_expr() -> Any:
        left = comparison()
        while peek() == "&&":
            take()
            right = comparison()
            left = right if left else left
        return left

    def or_expr() -> Any:
        left = and_expr()
        while peek() == "||":
            take()
            right = and_expr()
            left = left if left else right
        return left

    result = or_expr()
    assert peek() is None, f"trailing tokens in {expression!r}"
    return result


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def _trigger(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML loads the bare `on` key as the boolean True.
    return workflow.get("on", workflow.get(True))


def _gate_verdict(**workflow_run: Any) -> bool:
    gate = _workflow()["jobs"]["report"]["if"]
    context = {"github": {"event": {"workflow_run": workflow_run}}}
    verdict = _evaluate(gate, context)
    assert verdict in (True, False), verdict
    return verdict


@pytest.mark.parametrize(
    "workflow_run",
    [
        {"head_branch": "main", "event": "schedule", "conclusion": "failure"},
        {"head_branch": "main", "event": "workflow_dispatch", "conclusion": "failure"},
        {"head_branch": "main", "event": "schedule", "conclusion": "success"},
    ],
)
def test_gate_admits_main_verification_runs(workflow_run: dict[str, Any]) -> None:
    assert _gate_verdict(**workflow_run) is True


@pytest.mark.parametrize(
    "workflow_run",
    [
        {"head_branch": "feature/x", "event": "pull_request", "conclusion": "failure"},
        {"head_branch": "main", "event": "pull_request", "conclusion": "failure"},
        {
            "head_branch": "gh-readonly-queue/main/pr-1",
            "event": "merge_group",
            "conclusion": "failure",
        },
        {"head_branch": "main", "event": "merge_group", "conclusion": "failure"},
        {"head_branch": "main", "event": "push", "conclusion": "failure"},
        {"head_branch": "release/v1.0.0", "event": "workflow_dispatch", "conclusion": "failure"},
        {"head_branch": "main", "event": "schedule", "conclusion": "cancelled"},
    ],
    ids=lambda w: f"{w['event']}-{w['head_branch']}-{w['conclusion']}",
)
def test_gate_rejects_everything_else(workflow_run: dict[str, Any]) -> None:
    assert _gate_verdict(**workflow_run) is False


def test_workflow_triggers_only_on_completed_main_ci_runs() -> None:
    trigger = _trigger(_workflow())
    assert trigger == {
        "workflow_run": {"workflows": ["CI"], "types": ["completed"], "branches": ["main"]}
    }
    # The upstream workflow is really called CI and is verified on a schedule.
    ci = yaml.safe_load((WORKFLOW_PATH.parent / "ci.yml").read_text())
    assert ci["name"] == "CI"
    assert {"schedule", "workflow_dispatch"} <= set(_trigger(ci))


def test_trigger_keeps_pr_runs_out_of_the_concurrency_group() -> None:
    """Only main-branch CI runs start a notify run (#11390).

    ``ci.yml`` also runs on ``pull_request``, so an unfiltered ``workflow_run``
    trigger started a notify run for every completed PR run. The job gate
    skipped it, but for the one to eight seconds it existed the run held the
    ``main-ci-notify`` group, and with ``cancel-in-progress: false`` a
    *pending* run is cancelled when a further run queues: a scheduled-run
    report queued behind a gate-skipped PR run could be dropped. The trigger
    filters on the gate's own head branch, so no such run is created at all.
    """
    trigger = _trigger(_workflow())["workflow_run"]
    assert trigger["branches"] == ["main"]
    # The filter is the gate's head_branch clause applied at trigger time: it
    # lets through exactly the branches the gate reports -- never one the gate
    # would skip, and (with test_gate_admits_main_verification_runs pinning
    # that set to `main`) never fewer.
    for branch in trigger["branches"]:
        assert _gate_verdict(head_branch=branch, event="schedule", conclusion="failure")


def test_workflow_reads_with_github_token_and_writes_with_the_app_token() -> None:
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read", "actions": "read", "issues": "read"}
    steps = workflow["jobs"]["report"]["steps"]
    mints = [
        s for s in steps if str(s.get("uses", "")).startswith("actions/create-github-app-token@")
    ]
    assert len(mints) == 1
    mint = mints[0]
    pin = mint["uses"].split("@")[1].split()[0]
    assert re.fullmatch(r"[0-9a-f]{40}", pin)  # pinned by SHA
    assert "LOOM_FLEET_DISPATCH_APP_ID" in mint["with"]["app-id"]
    assert mint["with"]["permission-issues"] == "write"
    assert "permission-actions" not in mint["with"]
    # Same pin as release-pr.yml (bump both together).
    assert pin in (WORKFLOW_PATH.parent / "release-pr.yml").read_text()
    report = next(s for s in steps if "report_main_ci_failure.py" in s.get("run", ""))
    env = report["env"]
    assert env["GH_TOKEN"] == "${{ github.token }}"
    assert env["NOTIFY_TOKEN"] == f"${{{{ steps.{mint['id']}.outputs.token }}}}"
    assert "github.token" not in env["NOTIFY_TOKEN"]
    assert steps.index(mint) < steps.index(report)
    assert env["RUN_ID"] == "${{ github.event.workflow_run.id }}"
    assert '--run-id "$RUN_ID"' in report["run"]


def test_workflow_checkout_persists_no_credential() -> None:
    checkout = next(
        s
        for s in _workflow()["jobs"]["report"]["steps"]
        if "actions/checkout" in str(s.get("uses"))
    )
    assert checkout["with"]["persist-credentials"] is False
    assert "app-token" not in checkout["with"].get("token", "")


def test_workflow_serialises_runs_so_trackers_cannot_race() -> None:
    concurrency = _workflow()["concurrency"]
    assert concurrency["group"] == "main-ci-notify"
    assert concurrency["cancel-in-progress"] is False


def test_notifier_stays_out_of_ci_yml() -> None:
    """A `notify` job inside ci.yml was rejected (#11361): App secrets next to a
    ``pull_request`` trigger, a hand-kept ``needs:`` list, and a notification
    failure turning a green CI run red."""
    ci = (WORKFLOW_PATH.parent / "ci.yml").read_text()
    assert "main-ci-notify" not in ci
    assert "report_main_ci_failure" not in ci
    assert "LOOM_FLEET_DISPATCH_APP" not in ci


def test_workflow_passes_actionlint() -> None:
    actionlint = shutil.which("actionlint")
    if actionlint is None:
        # Mirrors tests/install/test_install_kct.py: CI installs a pinned
        # actionlint and sets KCT_REQUIRE_ACTIONLINT=1, so a missing binary
        # there is a failure, never a skip that reads as a pass.
        if os.environ.get("KCT_REQUIRE_ACTIONLINT") == "1":
            pytest.fail("KCT_REQUIRE_ACTIONLINT=1 but actionlint is not on PATH")
        pytest.skip("actionlint not installed")
    lint = subprocess.run(
        [actionlint, str(WORKFLOW_PATH)], capture_output=True, text=True, check=False
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr
