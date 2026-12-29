"""Release currency is advisory, independent of record drift (issue #11985)."""

import io
import json
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib import request

import pytest

import kicad_tools
from kicad_tools import cli, doctor


@pytest.fixture(autouse=True)
def consumer(monkeypatch, tmp_path):
    def network_forbidden(*args, **kwargs):
        pytest.fail("an ordinary invocation attempted network access")

    monkeypatch.setattr(socket, "socket", network_forbidden)
    monkeypatch.setattr(request, "urlopen", network_forbidden)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(kicad_tools, "__version__", "0.29.0")
    monkeypatch.setattr(
        doctor, "check_environment", lambda **kw: doctor.EnvironmentReport(checks=[])
    )
    root = tmp_path / "consumer"
    (root / ".kct").mkdir(parents=True)
    (root / "design").mkdir()
    return root


def metadata(root, days=1, version="0.29.0"):
    path = root / ".kct/install-metadata.json"
    path.write_text(
        json.dumps(
            {
                "kct_version": version,
                "install_date": (date.today() - timedelta(days=days)).isoformat(),
            }
        )
    )
    return path


def refresh(monkeypatch, root, version="0.39.0", quiet=False):
    def fetch(url, *, timeout):
        assert url == "https://pypi.org/pypi/kicad-tools/json"
        assert 0 < timeout <= 5
        return io.BytesIO(json.dumps({"info": {"version": version}}).encode())

    with monkeypatch.context() as m:
        m.setattr(request, "urlopen", fetch)
        return cli.main(
            [*(["-q"] if quiet else []), "doctor", "--root", str(root), "--check-updates"]
        )


def test_consistent_old_pin_strict_and_json(consumer, monkeypatch, capsys):
    path = metadata(consumer)
    original = path.read_bytes()
    args = ["doctor", "--root", str(consumer), "--strict", "--format", "json"]
    assert cli.main(args) == 0
    before = capsys.readouterr()
    assert not json.loads(before.out)["has_drift"]
    assert not before.err
    assert refresh(monkeypatch, consumer) == 0
    note = capsys.readouterr().err
    assert all(s in note for s in ("WARNING", "0.29.0", "0.39.0", "pin", "validation"))
    assert cli.main(args) == 0
    after = capsys.readouterr()
    assert after.out == before.out
    assert after.err.count("WARNING") == 1
    assert "0.39.0" in after.err and "cached" in after.err
    assert path.read_bytes() == original
    assert cli.main(["--quiet", *args]) == 0
    assert not capsys.readouterr().err
    metadata(consumer, version="0.27.0")
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["has_drift"]


@pytest.mark.parametrize(
    "installed, warn",
    [
        ("0.29.0", True),
        ("0.36.0", True),
        ("v0.37.0", False),
        ("0.38.9", False),
        ("0.39.0", False),
        ("0.40.0", False),
        ("1.0.0", False),
        ("0.29.0rc1", False),
        ("0.0.0.dev", False),
        ("unknown", False),
    ],
)
def test_threshold(consumer, monkeypatch, capsys, installed, warn):
    monkeypatch.setattr(kicad_tools, "__version__", installed)
    assert refresh(monkeypatch, consumer) == 0
    note = capsys.readouterr().err
    assert "0.39.0" in note
    assert ("WARNING" in note) is warn


def test_new_major(consumer, monkeypatch, capsys):
    assert refresh(monkeypatch, consumer, version="1.0.0") == 0
    assert "WARNING" in capsys.readouterr().err


@pytest.mark.parametrize(
    "gate,fmt",
    [
        ("check", "json"),
        ("check", "sarif"),
        ("audit", "json"),
        ("export", "json"),
        ("readiness", "json"),
        ("submit-jlcpcb", "json"),
        ("tapeout-sign-off", "json"),
    ],
)
def test_gate_is_advisory(consumer, monkeypatch, capsys, gate, fmt):
    board = consumer / "design/test.kicad_pcb"
    artifact = consumer / "report"

    def run(args):
        print('{"status":"example"}')
        artifact.write_text(json.dumps(vars(args), sort_keys=True))
        return 2

    metadata(consumer, days=48)
    args = [gate, str(board), "--format", fmt]
    if gate in {"submit-jlcpcb", "tapeout-sign-off"}:
        args = [gate, "bundle", "--board", str(board), "--format", fmt]
        if gate == "submit-jlcpcb":
            args.extend(["--schematic", "test.kicad_sch", "--output", "out"])
        else:
            args.extend(["--reviewer", "test"])
    with monkeypatch.context() as m:
        m.setattr(cli, "_dispatch_command", run)
        assert cli.main(args) == 2
        before = capsys.readouterr()
        original = artifact.read_bytes()
        assert "48 days" in before.err and "behind" not in before.err
        assert "--check-updates" in before.err
    assert refresh(monkeypatch, consumer, quiet=True) == 0
    assert not capsys.readouterr().err
    monkeypatch.setattr(cli, "_dispatch_command", run)
    assert cli.main(args) == 2
    after = capsys.readouterr()
    assert after.out == before.out and artifact.read_bytes() == original
    assert after.err.count("WARNING") == 1 and "0.39.0" in after.err
    assert "48 days" not in after.err
    assert cli.main(["--quiet", *args]) == 2
    assert not capsys.readouterr().err


@pytest.mark.parametrize("response", [None, b"{", b"[]", b'{"info":{"version":"bad"}}'])
def test_failed_refresh_keeps_offline_evidence(consumer, monkeypatch, capsys, response):
    assert refresh(monkeypatch, consumer) == 0
    capsys.readouterr()

    def fail(*a, **kw):
        if response is None:
            raise TimeoutError
        return io.BytesIO(response)

    monkeypatch.setattr(request, "urlopen", fail)
    args = ["doctor", "--root", str(consumer), "--strict"]
    assert cli.main([*args, "--check-updates"]) == 0
    err = capsys.readouterr().err
    assert "unavailable" in err and "cached" in err and "0.39.0" in err
    assert cli.main(args) == 0
    assert "0.39.0" in capsys.readouterr().err


def test_age_and_cache_expiration(consumer, monkeypatch, capsys):
    from kicad_tools.cli.release_check import _cache_path

    args = ["doctor", "--root", str(consumer)]
    metadata(consumer, days=29)
    assert cli.main(args) == 0
    assert not capsys.readouterr().err
    metadata(consumer, days=30)
    assert cli.main(args) == 0
    assert "30 days" in capsys.readouterr().err
    assert refresh(monkeypatch, consumer, version="0.29.0") == 0
    capsys.readouterr()
    assert cli.main(args) == 0
    assert not capsys.readouterr().err
    old = date.today() - timedelta(days=30)
    _cache_path().write_text(json.dumps({"version": "0.29.0", "checked": old.isoformat()}))
    assert cli.main(args) == 0
    assert "30 days" in capsys.readouterr().err


def test_bad_cache_and_metadata_are_optional(consumer, capsys):
    from kicad_tools.cli.release_check import _cache_path

    path = _cache_path()
    path.parent.mkdir(parents=True)
    record = metadata(consumer)
    for invalid in ("{", "[]", '{"kct_version":"0.29.0","install_date":42}', '{"checked":null}'):
        path.write_text(invalid)
        record.write_text(invalid)
        assert cli.main(["doctor", "--root", str(consumer)]) == 0
        assert not capsys.readouterr().err


def test_unwritable_cache(consumer, monkeypatch, capsys, tmp_path):
    (tmp_path / "cache").write_text("regular file")
    assert refresh(monkeypatch, consumer) == 0
    err = capsys.readouterr().err
    assert "Could not save" in err and "0.39.0" in err
    assert "cached" not in err
    assert (tmp_path / "cache").read_text() == "regular file"


@pytest.mark.parametrize("fmt", ["json", "sarif"])
def test_check_report_bytes(consumer, monkeypatch, capsys, fmt):
    board = consumer / "design/test.kicad_pcb"
    board.write_text(
        '(kicad_pcb (version 20241229) (generator "test") '
        '(gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts")))'
    )
    report = consumer / "report.json"
    args = [
        "check",
        str(board),
        "--drc-only",
        "--only",
        "dimensions",
        "--mfr",
        "jlcpcb",
        "--format",
        fmt,
        "--output",
        str(report),
    ]
    status = cli.main(args)
    first = capsys.readouterr()
    expected = report.read_bytes()
    assert json.loads(expected)
    report.unlink()
    assert refresh(monkeypatch, consumer) == 0
    capsys.readouterr()
    assert cli.main(args) == status
    second = capsys.readouterr()
    assert "0.39.0" in second.err and "0.39.0" not in first.err
    assert second.out == first.out
    assert report.read_bytes() == expected


def test_first_refresh_offline(consumer, monkeypatch, capsys):
    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(request, "urlopen", offline)
    metadata(consumer, days=45)
    assert cli.main(["doctor", "--root", str(consumer), "--strict", "--check-updates"]) == 0
    msg = capsys.readouterr().err
    assert "unavailable" in msg and "45 days" in msg
    assert "behind" not in msg and "Traceback" not in msg


def test_lookup_stops_at_repository_boundary(consumer, monkeypatch, capsys):
    metadata(consumer, days=90)
    (consumer / "design/.git").mkdir()
    monkeypatch.setattr(cli, "_dispatch_command", lambda args: 0)
    assert cli.main(["check", str(consumer / "design/board.kicad_pcb")]) == 0
    assert not capsys.readouterr().err


@pytest.mark.parametrize("form", ["directory", "diff", "rev-diff"])
def test_age_uses_the_boards_project(consumer, monkeypatch, capsys, form):
    outer = consumer.parent
    (outer / ".kct").mkdir()
    metadata(outer, days=123)
    metadata(consumer, days=45)
    (consumer / ".git").mkdir()
    board = consumer / "board.kicad_pcb"
    board.write_text("")
    monkeypatch.chdir(consumer if form != "diff" else outer)
    args = {
        "directory": ["check", "."],
        "diff": ["check", "--diff", str(board), str(board)],
        "rev-diff": ["check", "--diff", "HEAD:board.kicad_pcb", "board.kicad_pcb"],
    }[form]
    monkeypatch.setattr(cli, "_dispatch_command", lambda args: 0)
    assert cli.main(args) == 0
    err = capsys.readouterr().err
    assert "45 days" in err and "123 days" not in err


def test_ambiguous_diff_makes_no_age_claim(consumer, monkeypatch, capsys):
    other = consumer.parent / "other"
    (other / ".kct").mkdir(parents=True)
    metadata(other, days=123)
    metadata(consumer, days=45)
    monkeypatch.setattr(cli, "_dispatch_command", lambda args: 0)
    args = ["check", "--diff", str(consumer / "a.kicad_pcb"), str(other / "b.kicad_pcb")]
    assert cli.main(args) == 0
    assert not capsys.readouterr().err


@pytest.mark.parametrize("recorded", ["v0.29.0", "V0.29.0", " 0.29.0 "])
def test_age_accepts_doctor_version_spellings(consumer, capsys, recorded):
    metadata(consumer, days=90, version=recorded)
    assert cli.main(["doctor", "--root", str(consumer)]) == 0
    assert "90 days" in capsys.readouterr().err


def test_concurrent_refreshes_both_save(consumer, monkeypatch):
    from kicad_tools.cli import release_check

    replace = os.replace
    barrier = threading.Barrier(2, timeout=10)

    def both_staged(src, dst):
        barrier.wait()
        replace(src, dst)

    monkeypatch.setattr(release_check, "_fetch", lambda: "0.39.0")
    monkeypatch.setattr(os, "replace", both_staged)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(release_check._release, [True, True]))
    assert [note for *_, note in results] == ["", ""]
    cache = release_check._cache_path()
    assert json.loads(cache.read_text())["version"] == "0.39.0"
    assert list(cache.parent.iterdir()) == [cache]
