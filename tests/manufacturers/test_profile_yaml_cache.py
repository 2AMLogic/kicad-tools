"""Each manufacturer profile YAML file is parsed once per process (Issue #11824)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from kicad_tools.manufacturers import base

_SHIPPED_PROFILES = sorted(p.name for p in base._DATA_DIR.glob("*.yaml"))

_COUNTING_IMPORT = """
    import collections
    import json
    import pathlib
    import sys

    import yaml

    import kicad_tools

    data_dir = pathlib.Path(sys.argv[1])
    by_text = {p.read_text(encoding="utf-8"): p.name for p in data_dir.glob("*.yaml")}
    parsed = collections.Counter()
    load = yaml.load

    def counting(stream, *args, **kwargs):
        parsed[by_text.get(stream, getattr(stream, "name", "<unknown>"))] += 1
        return load(stream, *args, **kwargs)

    yaml.load = counting
    import kicad_tools.manufacturers

    print(json.dumps(parsed))
"""


def test_import_parses_each_profile_file_at_most_once():
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_COUNTING_IMPORT), str(base._DATA_DIR)],
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(proc.stdout)
    assert set(parsed) <= set(_SHIPPED_PROFILES)
    assert max(parsed.values(), default=0) <= 1
    assert parsed.get("jlcpcb.yaml") == 1
    assert parsed.get("oshpark.yaml") == 1


def test_rewritten_profile_file_is_seen_by_the_next_load(tmp_path: Path, monkeypatch):
    shipped = base._DATA_DIR / "jlcpcb.yaml"
    assert "design_rules" in base._load_yaml(shipped)

    monkeypatch.setattr(base, "_DATA_DIR", tmp_path)
    same_name = tmp_path / "jlcpcb.yaml"
    same_name.write_text("capabilities:\n  via_in_pad: 0\n")
    assert base._load_yaml(same_name) == {"capabilities": {"via_in_pad": 0}}

    same_name.write_text("capabilities:\n  via_in_pad: 1\n")
    assert base._load_yaml(same_name) == {"capabilities": {"via_in_pad": 1}}


@pytest.mark.parametrize("profile", _SHIPPED_PROFILES)
def test_profile_parses_the_same_with_and_without_libyaml(profile, monkeypatch):
    path = base._DATA_DIR / profile
    expected = yaml.safe_load(path.read_text(encoding="utf-8"))

    base._parse_yaml.cache_clear()
    assert base._load_yaml(path) == expected

    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    base._parse_yaml.cache_clear()
    assert base._load_yaml(path) == expected


def test_load_yaml_without_pyyaml_names_the_dependency(monkeypatch):
    base._parse_yaml.cache_clear()
    monkeypatch.setitem(sys.modules, "yaml", None)
    with pytest.raises(ImportError, match="PyYAML is required"):
        base._load_yaml(base._DATA_DIR / "jlcpcb.yaml")


def test_rotation_corrections_handed_out_are_not_the_cached_table():
    first = base.load_rotation_corrections("jlcpcb")
    assert first
    first[next(iter(first))] = 999.0
    assert 999.0 not in base.load_rotation_corrections("jlcpcb").values()


def test_capability_flags_handed_out_are_a_deep_copy(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(base, "_DATA_DIR", tmp_path)
    (tmp_path / "fab.yaml").write_text("capabilities:\n  layers:\n    - 2\n    - 4\n")
    first = base.load_capability_flags("fab")
    first["layers"].append(6)
    assert base.load_capability_flags("fab") == {"layers": [2, 4]}
