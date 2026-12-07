"""Opt-in wiring preserves the existing CI workload rather than replacing it."""

import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts/ci/run_observed.py"
WORKFLOW_TEXT = (ROOT / ".github/workflows/ci.yml").read_text()
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)
JOB = WORKFLOW["jobs"]["test"]
GROUPS = {
    "board05": "Run Board05 manufacturing regression",
    "board06": "Run Board06 pad-departure regression",
    "mask-copper": "Run native mask-to-copper gate",
    "stitch": "Run native physical-stitch acceptance",
    "zones": "Run native zone acceptance",
    "bulk": "Run tests",
}


def test_opt_in_and_resources_and_artifact_retention():
    assert JOB["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "4"
    # Issue #9120: the opt-in is no longer a job-level substring test of the PR
    # body (a PR that merely quoted the marker opted itself in). A step runs the
    # line-anchored script and writes KCT_NATIVE_DIAGNOSTICS to $GITHUB_ENV.
    assert "KCT_NATIVE_DIAGNOSTICS" not in JOB["env"]
    assert "contains(github.event.pull_request.body" not in WORKFLOW_TEXT
    optin = {s.get("name"): s for s in JOB["steps"]}["Resolve native diagnostics opt-in"]
    assert optin["run"].strip() == "python3 scripts/ci/native_diagnostics_optin.py"
    assert "github.event.pull_request.body" not in optin["run"]
    names = [s.get("name") for s in JOB["steps"]]
    assert names.index("Resolve native diagnostics opt-in") < names.index("Run tests")
    # Issue #6013: one runner (GitHub-hosted) for every event, so one budget.
    # The fork-routing predicate and its split 45/90 budget (#5747) are gone
    # with the self-hosted branch they selected.
    assert JOB["runs-on"] == "ubuntu-latest"
    # #5240 stopgap (operator ruling Q28 = 1): 75 -> 120 until sharding lands.
    assert JOB["timeout-minutes"] == 120
    # The 80%-of-limit warning step must read the same limit (#7327).
    budget = {s.get("name"): s for s in JOB["steps"]}["Report job time budget"]
    assert int(budget["env"]["TIMEOUT_MINUTES"]) == JOB["timeout-minutes"]
    # #5682: the KiCad image is pinned by digest at the workflow level.
    # container.image cannot reference the env context (GitHub allows only
    # github/inputs/matrix/needs/strategy/vars there), so the kicad_pin
    # bridge job republishes the single KICAD_IMAGE literal into the needs
    # context every container job references.
    assert JOB["container"]["image"] == "${{ needs.kicad_pin.outputs.image }}"
    pinned = WORKFLOW["env"]["KICAD_IMAGE"]
    assert re.fullmatch(r"kicad/kicad@sha256:[0-9a-f]{64}", pinned), pinned
    bridge = WORKFLOW["jobs"]["kicad_pin"]
    assert bridge["outputs"]["image"] == "${{ steps.pin.outputs.image }}"
    # Issue #11384: what the bridge republishes is the DERIVED image
    # (KICAD_CI_IMAGE, FROM the KICAD_IMAGE pin above), pinned by digest next
    # to the upstream pin it is checked against, and pulled with no
    # credentials: the package is public, so a fork PR needs no secret.
    derived = WORKFLOW["env"]["KICAD_CI_IMAGE"]
    assert re.fullmatch(r"ghcr\.io/2amlogic/kicad-tools-ci@sha256:[0-9a-f]{64}", derived), derived
    pin = next(step for step in bridge["steps"] if step.get("id") == "pin")
    assert 'echo "image=${KICAD_CI_IMAGE}" >> "$GITHUB_OUTPUT"' in pin["run"]
    assert "credentials" not in JOB["container"]
    assert "--memory 12g" in JOB["container"]["options"]
    steps = {s.get("name"): s for s in JOB["steps"]}
    for name in GROUPS.values():
        step = steps[name]
        assert not step.get("continue-on-error", False)
        assert "github.event.pull_request.body" not in step["run"]
        assert step["env"]["KCT_OBSERVER_CONTAINER_ID"] == "${{ job.container.id }}"
    artifact = steps["Retain native workload observations"]
    assert artifact["if"] == "${{ always() && env.KCT_NATIVE_DIAGNOSTICS == 'true' }}"
    assert artifact["uses"] == "actions/upload-artifact@v7"
    assert artifact["with"]["path"] == "${{ runner.temp }}/native-observer/"


def test_bulk_shards_retain_timings_and_gate_the_release_check():
    assert JOB["name"] == "Test (bulk ${{ matrix.shard }}/4)"
    assert JOB["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2, 3, 4]}}
    assert JOB["env"]["KCT_BULK_SHARD"] == "${{ matrix.shard }}"
    assert JOB["env"]["KCT_BULK_SHARD_COUNT"] == "4"
    steps = {s.get("name"): s for s in JOB["steps"]}
    assert "if" not in steps["Run tests"]
    serial_steps = {"Run clearance conformance corpus", *GROUPS.values()} - {"Run tests"}
    valid_gates = {f"matrix.shard == {i}" for i in (1, 2, 3, 4)}
    assigned_gates = {}
    for name in serial_steps:
        gate_expr = steps[name]["if"]
        assert gate_expr in valid_gates, (name, gate_expr)
        assigned_gates[name] = gate_expr
    # All four shards carry serial native suites, and each paired diagnostics
    # retention step stays pinned to the same shard as its runner step.
    assert set(assigned_gates.values()) == valid_gates
    paired_retention = {
        "Run clearance conformance corpus": "Retain clearance conformance evidence",
        "Run Board06 pad-departure regression": "Retain Board06 pad-departure diagnostics",
        "Run native mask-to-copper gate": "Retain native mask diagnostics",
        "Run native physical-stitch acceptance": "Retain native physical-stitch diagnostics",
        "Run native zone acceptance": "Retain native zone diagnostics",
    }
    for run_name, retain_name in paired_retention.items():
        assert assigned_gates[run_name] in steps[retain_name]["if"], (
            run_name,
            retain_name,
            steps[retain_name]["if"],
        )
    for name in ("Retain test timings", "Retain native workload observations"):
        assert "${{ matrix.shard }}" in steps[name]["with"]["name"]
    assert steps["Retain test timings"]["if"] == "${{ always() }}"
    gate = WORKFLOW["jobs"]["test-result"]
    assert gate["name"] == "Test"
    assert set(gate["needs"]) == {"lint", "typecheck", "test"}
    assert "always()" in gate["if"]  # evaluate the job even if a dependency failed or was cancelled


@pytest.mark.parametrize("shard_count", [None, 1, 2, 4])
def test_bulk_shards_partition_the_collection_and_preserve_cross_module_groups(
    tmp_path, shard_count
):
    module_count = 24
    for index in range(module_count):
        (tmp_path / f"test_module_{index}.py").write_text(
            "import pytest\n"
            "def test_first(): pass\n"
            "def test_second(): pass\n"
            "@pytest.mark.xdist_group(name='shared_fixture')\n"
            "def test_shared(): pass\n"
        )
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\nmarkers = xdist_group(name)\n")

    def collect(*args):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "tests.ci_bulk_shard",
                "-c",
                str(config),
                "--collect-only",
                "-q",
                *args,
                str(tmp_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return {line for line in result.stdout.splitlines() if "::test_" in line}

    effective_count = 2 if shard_count is None else shard_count
    count_args = () if shard_count is None else ("--bulk-shard-count", str(shard_count))

    full = collect()
    shards = [collect("--bulk-shard", str(i), *count_args) for i in range(1, effective_count + 1)]
    assert len(full) == module_count * 3
    assert all(shards), f"expected every shard to be non-empty: {[len(s) for s in shards]}"
    for i, left in enumerate(shards):
        for right in shards[i + 1 :]:
            assert left.isdisjoint(right)
    assert set().union(*shards) == full

    shared = {node for node in full if node.endswith("::test_shared")}
    assert len(shared) == module_count
    assert sum(shared <= s for s in shards) == 1
    for node in full:
        if node.endswith("::test_first"):
            sibling = node.replace("::test_first", "::test_second")
            owners = [idx for idx, s in enumerate(shards) if node in s]
            sibling_owners = [idx for idx, s in enumerate(shards) if sibling in s]
            assert owners == sibling_owners and len(owners) == 1


@pytest.mark.parametrize(
    "args",
    [
        ("--bulk-shard", "0"),
        ("--bulk-shard", "3"),
        ("--bulk-shard", "5", "--bulk-shard-count", "4"),
        ("--bulk-shard", "0", "--bulk-shard-count", "4"),
        ("--bulk-shard-count", "0"),
        ("--bulk-shard-count", "-1"),
    ],
)
def test_bulk_shard_rejects_invalid_shard_or_count(tmp_path, args):
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.ci_bulk_shard",
            "-c",
            str(config),
            "--collect-only",
            "-q",
            *args,
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr


def test_board05_recipe_staging_group_and_timeout():
    from tests import test_board05_recipe_dru_reproduces_8357 as recipe

    for name, case in inspect.getmembers(recipe, inspect.isfunction):
        if not name.startswith("test_"):
            continue
        marks = {mark.name: mark.args for mark in getattr(case, "pytestmark", ())}
        if "staged" in inspect.signature(case).parameters:
            assert marks.get("xdist_group") == ("board05_recipe_staged",), name
            assert marks.get("timeout") == (180,), name
        elif name in {
            "test_committed_dru_carries_the_attach_zone_block",
            "test_export_replays_committed_rules_and_respects_a_designer_clearance",
            "test_mask_standoff_preserves_fiducial_geometry",
        }:
            assert "xdist_group" not in marks and "timeout" not in marks, name


def test_board05_staged_cases_reach_one_worker(tmp_path):
    # Exercise the installed scheduler. pytest 9.2.0 and xdist 3.8 can collect
    # the right marks while sending the seven cases to four separate workers.
    (tmp_path / "record_staged_worker.py").write_text(
        "from pathlib import Path\n"
        "def pytest_runtest_setup(item):\n"
        "    if 'staged' in item.fixturenames:\n"
        "        worker = item.config.workerinput['workerid']\n"
        "        Path(__file__).with_suffix('.' + worker).touch()\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "2",
            "--dist",
            "loadgroup",
            "--setup-plan",
            "-o",
            "addopts=",
            "-p",
            "record_staged_worker",
            "tests/test_board05_recipe_dru_reproduces_8357.py",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(list(tmp_path.glob("record_staged_worker.gw*"))) == 1


def test_kelvin_replay_cache_consumers_reach_one_worker(tmp_path):
    # Under --dist loadgroup, all consumers of test_access_witness_replay_5508._CACHE
    # (_routed_kelvin / _stranding_kelvin / stranding_witness) across both 5508 and
    # 6292 must land on one worker while bulk selection still excludes ci_extended.
    # Supply a controlled timing list so routine refreshes of tests/ci_extended.txt
    # cannot change which cases belong to bulk vs extended here.
    extended_ids = {
        "tests/router/test_access_witness_replay_5508.py::"
        "TestStrandedTerminals::test_witness_is_memoized_per_router",
        "tests/router/test_access_witness_replay_5508.py::"
        "TestReplayOnTheKelvinFixture::test_comp_closes_u3_at_iteration_zero_of_the_initial_pass",
    }
    (tmp_path / "ci_extended.txt").write_text("\n".join(sorted(extended_ids)) + "\n")
    (tmp_path / "record_kelvin_worker.py").write_text(
        "import inspect, json\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "def _canonical_nodeid(nodeid):\n"
        "    return nodeid.rsplit('@', 1)[0] if nodeid.rfind('@') > nodeid.rfind(']') else nodeid\n"
        "def _consumer_flags(item):\n"
        "    src = ''\n"
        "    try:\n"
        "        src = inspect.getsource(item.obj)\n"
        "    except OSError:\n"
        "        pass\n"
        "    uses_stranding = 'stranding_witness' in item.fixturenames or '_stranding_kelvin(' in src\n"
        "    uses_routed = '_routed_kelvin(' in src\n"
        "    return uses_stranding, uses_routed\n"
        "def pytest_plugin_registered(plugin):\n"
        "    if hasattr(plugin, '_CI_EXTENDED_LIST'):\n"
        "        plugin._CI_EXTENDED_LIST = Path(__file__).with_name('ci_extended.txt')\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_collection_modifyitems(config, items):\n"
        "    if not hasattr(config, 'workerinput') or config.workerinput['workerid'] != 'gw0':\n"
        "        return\n"
        "    collected = [\n"
        "        _canonical_nodeid(item.nodeid)\n"
        "        for item in items\n"
        "        if item.get_closest_marker('slow') is None and any(_consumer_flags(item))\n"
        "    ]\n"
        "    Path(__file__).with_suffix('.collected.json').write_text(json.dumps(collected))\n"
        "def pytest_runtest_setup(item):\n"
        "    uses_stranding, uses_routed = _consumer_flags(item)\n"
        "    if uses_stranding or uses_routed:\n"
        "        worker = item.config.workerinput['workerid']\n"
        "        entry = {\n"
        "            'worker': worker,\n"
        "            'nodeid': _canonical_nodeid(item.nodeid),\n"
        "            'stranding': uses_stranding,\n"
        "            'routed': uses_routed,\n"
        "        }\n"
        "        with Path(__file__).with_suffix('.' + worker + '.jsonl').open('a') as f:\n"
        "            f.write(json.dumps(entry) + '\\n')\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "4",
            "--dist",
            "loadgroup",
            "--setup-plan",
            "-o",
            "addopts=",
            "-m",
            "not slow and not ci_extended",
            "-p",
            "record_kelvin_worker",
            "tests/router/test_access_witness_replay_5508.py",
            "tests/router/test_access_witness_replay_6292.py",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    all_consumers = set(json.loads((tmp_path / "record_kelvin_worker.collected.json").read_text()))
    worker_files = sorted(tmp_path.glob("record_kelvin_worker.gw*.jsonl"))
    entries = [json.loads(line) for path in worker_files for line in path.read_text().splitlines()]
    workers = {entry["worker"] for entry in entries}
    nodeids = {entry["nodeid"] for entry in entries}
    assert extended_ids < all_consumers
    assert extended_ids.isdisjoint(nodeids)
    assert nodeids == all_consumers - extended_ids
    assert {nid.split("::", 1)[0] for nid in nodeids} == {
        "tests/router/test_access_witness_replay_5508.py",
        "tests/router/test_access_witness_replay_6292.py",
    }
    assert len(workers) == 1, entries


@pytest.mark.parametrize("group", [*GROUPS, "extended"])
@pytest.mark.parametrize("board07", ["true", "false"])
# Issue #11355: the step's ``KCT_BULK_EXTRA`` is a workflow expression (not
# evaluated when the bash body is run here), so pin it explicitly: ``""`` is the
# merge_group/push/schedule value, ``--maxfail=10`` the pull_request one. Without
# this the test inherits whatever the *outer* CI step exported.
@pytest.mark.parametrize("bulk_extra", ["", "--maxfail=10"])
def test_existing_workflow_command_and_failure_propagation(tmp_path, group, board07, bulk_extra):
    # Execute the actual YAML bash body, substituting ONLY the uv executable.
    # Since issue #9340 the step delegates the check to the shared job script
    # (scripts/ci/jobs/test.sh), so the body first runs the script's
    # `kct build-native` (exit 0 through the fake) and then the group's
    # check command, whose exit 7 must survive the wrapper and the serial
    # tee pipelines.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "argv.jsonl"
    uv = bin_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import sys, json\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"Path({str(argv_log)!r}).open('a').write(json.dumps(args) + chr(10))\n"
        "# The per-job script's native-backend build succeeds; every check\n"
        "# command fails with the sentinel exit the test asserts on.\n"
        "raise SystemExit(0 if 'build-native' in args else 7)\n"
    )
    uv.chmod(0o755)
    if group == "extended":
        steps, step_name = WORKFLOW["jobs"]["test-extended"]["steps"], "Run ci_extended tests"
    else:
        steps, step_name = JOB["steps"], GROUPS[group]
    step = next(s for s in steps if s.get("name") == step_name)
    env = dict(
        os.environ,
        PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
        RUNNER_TEMP=str(tmp_path),
        KCT_NATIVE_DIAGNOSTICS="false",
        BOARD_07_CI_ENABLED=board07,
        KCT_BULK_SHARD="2",
        KCT_BULK_SHARD_COUNT="4",
        KCT_BULK_EXTRA=bulk_extra,
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 7, result.stdout + result.stderr
    recorded = [json.loads(line) for line in argv_log.read_text().splitlines()]
    # First the shared script's native-backend build, then the check itself.
    assert recorded[0][:3] == ["run", "kct", "build-native"], recorded
    actual = recorded[-1]
    common = ["-o", "addopts=", "--benchmark-disable", "--timeout=60", "-m", "not slow"]
    expected = {
        "board05": ["run", "pytest", "tests/test_board_05_drc_allowlist.py", *common],
        # Issue #10125: pin the serial lane's 120 s budget. Permitted
        # clock width reached the bulk pool's 60 s deadline.
        "board06": [
            "run",
            "pytest",
            "tests/test_board06_pad_departures.py",
            "-o",
            "addopts=",
            "--benchmark-disable",
            "--timeout=120",
            "-m",
            "not slow",
            "--basetemp",
            str(tmp_path / "board06-native/pytest"),
            "--junitxml",
            str(tmp_path / "board06-native/junit.xml"),
        ],
        "mask-copper": [
            "run",
            "--frozen",
            "python",
            "scripts/ci/check_mask_copper_native.py",
            "--artifacts",
            str(tmp_path / "mask-copper-native"),
        ],
        "stitch": [
            "run",
            "pytest",
            "tests/test_stitch_physical_completion.py",
            "tests/test_stitch_plane_bonded_pads_10136.py",
            *common,
            "--basetemp",
            str(tmp_path / "stitch-physical-native/pytest"),
            "--junitxml",
            str(tmp_path / "stitch-physical-native/junit.xml"),
        ],
        "zones": [
            "run",
            "pytest",
            "tests/test_zones_cmd.py",
            "tests/test_zones_hv_keepout.py",
            "tests/test_zones_fill_probe_timeout_9938.py",
            *common,
            "--basetemp",
            str(tmp_path / "zone-native/pytest"),
            "--junitxml",
            str(tmp_path / "zone-native/junit.xml"),
        ],
        "bulk": [
            "run",
            "python",
            "-m",
            "pytest",
            "-p",
            "tests.ci_bulk_shard",
            "-n",
            "auto",
            "--dist",
            "loadgroup",
            # Issue #7214: list skip/xfail reasons in the short summary.
            "-rfEsx",
            # Issue #6013: the ci_extended slow tail runs in "Test (extended)",
            # and the bulk pool's timings are kept for update_ci_extended.py.
            "-o",
            "addopts=",
            "--benchmark-disable",
            "--timeout=60",
            "-m",
            "not slow and not ci_extended",
            # Issue #7327: slowest-test visibility for the time-budget step.
            "--durations=30",
            *[
                "--ignore=tests/" + name
                for name in [
                    "test_board_05_drc_allowlist.py",
                    # Issue #10125: the real rule-area cases run in the
                    # serial board06 lane above; without this the suite runs
                    # twice and the refill transaction competes with the
                    # pool for the two native slots again.
                    "test_board06_pad_departures.py",
                    "test_mask_copper_native.py",
                    "test_board_04_mask_copper_gate_10740.py",
                    "test_stitch_physical_completion.py",
                    "test_stitch_plane_bonded_pads_10136.py",
                    "test_zones_cmd.py",
                    "test_zones_hv_keepout.py",
                    "test_zones_fill_probe_timeout_9938.py",
                    # Epic #5509 Phase 1c (#5515): a whole directory rather
                    # than a file, and the only entry here whose ignore is
                    # load-bearing for *correctness* rather than only for
                    # resource contention -- ``tests/conformance`` has its own
                    # dedicated step, so without this the suite runs twice and
                    # the dedicated step is pure added wall time.
                    "conformance",
                ]
            ],
            # Issue #9340: the shared script owns the selection; the workflow
            # step forwards the artifact path, which lands last.
            "--bulk-shard",
            "2",
            "--bulk-shard-count",
            "4",
            "--junitxml",
            str(tmp_path / "junit/bulk-2.xml"),
        ],
        "extended": [
            "run",
            "pytest",
            "-n",
            "auto",
            "--dist",
            "loadgroup",
            "-rfEsx",
            "-o",
            "addopts=",
            "--benchmark-disable",
            "--timeout=60",
            "-m",
            "ci_extended and not slow",
            "--junitxml",
            str(tmp_path / "junit/extended.xml"),
        ],
    }[group]
    if group == "bulk" and board07 != "true":
        # The conditional ignore sits with the script's own ignore list,
        # before the workflow-forwarded shard and JUnit arguments.
        expected.insert(
            expected.index("--bulk-shard"), "--ignore=tests/test_board_07_matchgroup_test.py"
        )
    if group == "bulk" and bulk_extra:
        # Forwarded unquoted after the JUnit argument (word-split, not one arg).
        expected.append(bulk_extra)
    assert actual == expected
    assert not (tmp_path / "native-observer").exists()


def test_enabled_identity_redacts_and_forwards_exact_command(tmp_path):
    # The reviewed observer is independently runtime-tested; intercept just
    # its entry point here to verify activation and argv without Linux /proc.
    wrapper = tmp_path / "run_observed.py"
    shutil.copyfile(WRAPPER, wrapper)
    output = tmp_path / "received.json"
    (tmp_path / "native_observer.py").write_text(
        f"import sys,json\nfrom pathlib import Path\nPath({str(output)!r}).write_text(json.dumps(sys.argv[1:]))\nraise SystemExit(7)\n"
    )
    env = dict(
        os.environ,
        RUNNER_TEMP=str(tmp_path),
        KCT_NATIVE_DIAGNOSTICS="true",
        KCT_OBSERVER_CONTAINER_ID="a" * 64,
        KCT_OBSERVER_PR_HEAD="b" * 40,
        GITHUB_RUN_ID="123",
        GITHUB_RUN_ATTEMPT="2",
        KICAD_IMAGE="kicad/kicad@sha256:" + "c" * 64,
        SECRET="do-not-record",
    )
    command = ["fake-workload", "--secret", "do-not-record", "space argument"]
    result = subprocess.run(
        [sys.executable, str(wrapper), "bulk", "--", *command], cwd=ROOT, env=env
    )
    assert result.returncode == 7
    received = json.loads(output.read_text())
    assert received == ["--output", str(tmp_path / "native-observer/bulk"), "--", *command]
    identity_text = (tmp_path / "native-observer/bulk-identity.json").read_text()
    identity = json.loads(identity_text)
    assert "do-not-record" not in identity_text and "--secret" not in identity_text
    assert (
        identity["source_sha"]
        == subprocess.check_output(
            ["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True,
        ).strip()
    )
    assert identity["container_id"] == "a" * 64
    assert identity["image_digest"] is None
    assert identity["configured_image"] == "kicad/kicad@sha256:" + "c" * 64
    assert identity["run_id"] == "123"
    assert len(identity["argv_sha256"]) == 64


def test_absent_opt_in_executes_without_ci_environment(tmp_path):
    env = dict(os.environ)
    for name in ("KCT_NATIVE_DIAGNOSTICS", "RUNNER_TEMP"):
        env.pop(name, None)
    result = subprocess.run(
        [sys.executable, str(WRAPPER), "bulk", "--", sys.executable, "-c", "raise SystemExit(7)"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 7
    assert list(tmp_path.iterdir()) == []


def test_foreign_owned_checkout_identity_uses_only_invocation_scoped_trust(tmp_path):
    repo = tmp_path / "foreign-checkout"
    repo.mkdir()
    config = tmp_path / "global.gitconfig"
    config.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n")
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(config))
    subprocess.run(["git", "init", "-q", str(repo)], env=env, check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        env=env,
        check=True,
    )
    expected = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], env=env, text=True
    ).strip()
    baseline_config = config.read_bytes()
    (repo / ".github/workflows").mkdir(parents=True)
    (repo / ".github/workflows/ci.yml").write_text("fixture workflow")
    wrapper = repo / "run_observed.py"
    shutil.copyfile(WRAPPER, wrapper)
    (repo / "native_observer.py").write_text("raise SystemExit(7)\n")
    env.update(
        GIT_TEST_ASSUME_DIFFERENT_OWNER="1",
        RUNNER_TEMP=str(tmp_path),
        KCT_NATIVE_DIAGNOSTICS="true",
        GITHUB_WORKSPACE=str(repo),
    )
    baseline = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True
    )
    assert baseline.returncode == 128 and "dubious ownership" in baseline.stderr
    successor = subprocess.run(
        [sys.executable, str(wrapper), "bulk", "--", "unused-workload"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert successor.returncode == 7, successor.stderr
    identity = json.loads((tmp_path / "native-observer/bulk-identity.json").read_text())
    assert identity["source_sha"] == expected
    assert config.read_bytes() == baseline_config
    # Trust was not persisted: the same ordinary Git invocation still fails.
    after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True
    )
    assert after.returncode == 128 and "dubious ownership" in after.stderr
    # A different directory cannot borrow the workflow's checkout trust.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    wrong = subprocess.run(
        [sys.executable, str(wrapper), "other", "--", "unused-workload"],
        cwd=elsewhere,
        env=env,
        capture_output=True,
        text=True,
    )
    assert wrong.returncode != 0
    assert not (tmp_path / "native-observer/other-identity.json").exists()


# --- Issue #9120: line-anchored opt-in ------------------------------------

OPTIN = ROOT / "scripts/ci/native_diagnostics_optin.py"
MARKER = "<!-- kct:native-diagnostics -->"


def _optin(tmp_path, event_name, body, *, raw_event=None):
    event = tmp_path / "event.json"
    if raw_event is not None:
        event.write_text(raw_event)
    else:
        event.write_text(json.dumps({"pull_request": {"body": body}}))
    github_env = tmp_path / "github_env"
    github_env.write_text("")
    env = dict(
        os.environ,
        GITHUB_EVENT_NAME=event_name,
        GITHUB_EVENT_PATH=str(event),
        GITHUB_ENV=str(github_env),
    )
    result = subprocess.run(
        [sys.executable, "-I", str(OPTIN)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    # The body is never echoed: only the verdict is written, to both sinks.
    assert result.stdout.strip() == github_env.read_text().strip()
    return github_env.read_text().strip()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Alone on a line -> opted in (LF, CRLF, trailing blanks, surrounded).
        (MARKER, "true"),
        (f"Summary\n\n{MARKER}\n\nMore", "true"),
        (f"Summary\r\n{MARKER}\r\nMore", "true"),
        (f"{MARKER}   \t", "true"),
        # The exact sentence that tripped PR #9109: inline in prose -> inert.
        (
            f"`KCT_NATIVE_DIAGNOSTICS` is only 'true' when the PR body carries {MARKER} (ci.yml)",
            "false",
        ),
        (f"see {MARKER}", "false"),
        (f"{MARKER} trailing words", "false"),
        (f"`{MARKER}`", "false"),
        (f"> {MARKER}", "false"),
        (f"- {MARKER}", "false"),
        # A fenced block is how a body quotes the marker verbatim -> inert.
        (f"Example:\n```\n{MARKER}\n```\n", "false"),
        (f"Example:\n~~~md\n{MARKER}\n~~~\n", "false"),
        # ... but a fence that has closed no longer protects a later line.
        (f"```\ncode\n```\n{MARKER}\n", "true"),
        # A longer fence is not closed by a shorter run of the same character.
        (f"````\n```\n{MARKER}\n```\n````\n", "false"),
        ("", "false"),
        ("no marker here", "false"),
    ],
)
def test_optin_marker_must_be_alone_on_its_own_line(tmp_path, body, expected):
    assert _optin(tmp_path, "pull_request", body) == f"KCT_NATIVE_DIAGNOSTICS={expected}"


def test_optin_is_inert_for_null_body_missing_event_and_push(tmp_path):
    assert _optin(tmp_path, "pull_request", None) == "KCT_NATIVE_DIAGNOSTICS=false"
    assert _optin(tmp_path, "pull_request", None, raw_event="{}") == "KCT_NATIVE_DIAGNOSTICS=false"
    assert _optin(tmp_path, "pull_request", None, raw_event="not json") == (
        "KCT_NATIVE_DIAGNOSTICS=false"
    )
    # push payloads carry no pull_request body; even a marker line is ignored.
    assert _optin(tmp_path, "push", MARKER) == "KCT_NATIVE_DIAGNOSTICS=false"
    assert _optin(tmp_path, "workflow_dispatch", MARKER) == "KCT_NATIVE_DIAGNOSTICS=false"


def test_optin_without_event_file_is_false(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    result = subprocess.run(
        [sys.executable, "-I", str(OPTIN)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "KCT_NATIVE_DIAGNOSTICS=false"
