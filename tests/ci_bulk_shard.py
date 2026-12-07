"""Select one CI bulk shard and keep xdist load groups on the same runner."""

import hashlib

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--bulk-shard",
        type=int,
        default=None,
        help="Run 1-based bulk shard N (1..--bulk-shard-count)",
    )
    parser.addoption(
        "--bulk-shard-count",
        type=int,
        default=2,
        help="Total number of bulk shards (default: 2)",
    )


def pytest_configure(config):
    count = config.getoption("--bulk-shard-count")
    if count < 1:
        raise pytest.UsageError(f"--bulk-shard-count must be >= 1, got {count}")
    shard = config.getoption("--bulk-shard")
    if shard is not None and not 1 <= shard <= count:
        raise pytest.UsageError(f"--bulk-shard must be between 1 and {count}, got {shard}")


def _shard(item: pytest.Item, shard_count: int = 2) -> int:
    groups = {
        str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
        for mark in item.iter_markers("xdist_group")
    }
    # xdist treats a combination of marks as one load group, even across modules.
    # Unmarked tests stay with their module's fixtures.
    key = "group:" + "_".join(sorted(groups)) if groups else item.nodeid.partition("::")[0]
    digest = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big")
    return 1 + digest % shard_count


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--bulk-shard")
    if shard is None:
        return
    shard_count = config.getoption("--bulk-shard-count")
    kept = []
    deselected = []
    for item in items:
        if _shard(item, shard_count) == shard:
            kept.append(item)
        else:
            deselected.append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=deselected)
