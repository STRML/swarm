"""Pytest session configuration: fast Textual pilot idle yields and deterministic `--shard=K/N`."""
import pytest

try:
    from tests.fast_textual import install as _install_fast_textual
except ModuleNotFoundError:
    from fast_textual import install as _install_fast_textual

_install_fast_textual()


def parse_shard(spec: str) -> tuple[int, int]:
    """Parse a 1-based `K/N` shard selector, raising ValueError on malformed inputs."""
    if not isinstance(spec, str) or spec.count("/") != 1:
        raise ValueError(f"invalid --shard value {spec!r}: expected K/N (1-based, e.g. 1/4)")
    left, right = spec.split("/")
    if not (left.isdigit() and right.isdigit()):
        raise ValueError(f"invalid --shard value {spec!r}: K and N must be positive integers")
    index, total = int(left), int(right)
    if total < 1 or not (1 <= index <= total):
        raise ValueError(f"invalid --shard value {spec!r}: require 1 <= K <= N")
    return index, total


def partition_shard(items, index: int, total: int):
    """Deterministically select shard `index` of `total` via interleaved round-robin on sorted keys.

    Interleaving over sorted items splits every test module evenly across all shards without
    hardcoded weights and guarantees union(shards) == items with zero overlap.
    """
    if total < 1 or not (1 <= index <= total):
        raise ValueError(f"invalid shard ({index}, {total})")
    ordered = sorted(items, key=lambda item: getattr(item, "nodeid", str(item)))
    return ordered[index - 1 :: total]


def pytest_addoption(parser):
    parser.addoption(
        "--shard",
        action="store",
        default=None,
        help="Run deterministic shard K/N (1-based, e.g. --shard=1/4) of collected tests.",
    )


def pytest_collection_modifyitems(config, items):
    spec = config.getoption("--shard")
    if not spec:
        return
    try:
        index, total = parse_shard(spec)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from None
    selected = partition_shard(items, index, total)
    selected_set = set(selected)
    deselected = [item for item in items if item not in selected_set]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected
