"""Split the collected suite into disjoint shards for parallel CI jobs (#30).

``ICESHELF_CAPTURE_TEST_SHARD=<index>/<total>`` keeps the tests whose node ID hashes to that
shard and deselects the rest. The hash is CRC-32 of the node ID, so every process (each xdist
worker and each CI job) computes the same split without a shared durations file, and the shards
``1/n`` to ``n/n`` together hold every collected test exactly once. Unset, the whole suite runs.
"""

import zlib

ENVIRONMENT = "ICESHELF_CAPTURE_TEST_SHARD"


def parse(value: str) -> tuple[int, int]:
    """``"2/4"`` -> ``(2, 4)``; anything else is a usage error, never a silent full run."""
    index, separator, total = value.partition("/")
    if not (separator and index.isdigit() and total.isdigit()):
        raise ValueError(f"{ENVIRONMENT} must be <index>/<total>, got {value!r}")
    shard = (int(index), int(total))
    if not 1 <= shard[0] <= shard[1]:
        raise ValueError(f"{ENVIRONMENT} needs 1 <= index <= total, got {value!r}")
    return shard


def shard_of(nodeid: str, total: int) -> int:
    """The 1-based shard a node ID belongs to."""
    return zlib.crc32(nodeid.encode("utf-8")) % total + 1


def split(nodeids: list[str], index: int, total: int) -> tuple[list[str], list[str]]:
    """``(kept, deselected)`` for one shard, each in collection order."""
    kept = [nodeid for nodeid in nodeids if shard_of(nodeid, total) == index]
    deselected = [nodeid for nodeid in nodeids if shard_of(nodeid, total) != index]
    return kept, deselected
