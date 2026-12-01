"""Select one CI bulk shard and keep xdist load groups on the same runner."""

import hashlib

import pytest


def pytest_addoption(parser):
    parser.addoption("--bulk-shard", type=int, choices=(1, 2), help="Run bulk shard 1 or 2")


def _shard(item: pytest.Item) -> int:
    groups = {
        str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
        for mark in item.iter_markers("xdist_group")
    }
    # xdist treats a combination of marks as one load group, even across modules.
    # Unmarked tests stay with their module's fixtures.
    key = "group:" + "_".join(sorted(groups)) if groups else item.nodeid.partition("::")[0]
    return 1 + hashlib.sha256(key.encode()).digest()[0] % 2


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--bulk-shard")
    if shard is None:
        return
    kept = []
    deselected = []
    for item in items:
        if _shard(item) == shard:
            kept.append(item)
        else:
            deselected.append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=deselected)
