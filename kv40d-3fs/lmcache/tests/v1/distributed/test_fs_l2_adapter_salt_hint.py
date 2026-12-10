# SPDX-License-Identifier: Apache-2.0
"""FSL2Adapter ``fdp_hint_source="cache_salt"``: per-key, direct salt -> stream.

Each distinct ``cache_salt`` gets the next stream of the adapter's range in
first-seen (round-robin) order and keeps it; an unsalted key gets no stream
directive.  Placement is per key, so a store batch mixing several owners --
and whatever controller-wide request_id happens to be set -- does not matter.
"""

# Standard
from pathlib import Path
import time

# Third Party
import pytest

# First Party
from lmcache.v1.distributed.api import ObjectKey
from lmcache.v1.distributed.l2_adapters import fs_l2_adapter as fsmod
from lmcache.v1.distributed.l2_adapters.fs_l2_adapter import (
    FSL2Adapter,
    FSL2AdapterConfig,
)


class _Buf:
    def __init__(self, data: bytes) -> None:
        self._data = bytearray(data)

    @property
    def byte_array(self) -> memoryview:
        return memoryview(self._data)


def _key(i: int, salt: str) -> ObjectKey:
    return ObjectKey(
        chunk_hash=i.to_bytes(4, "big"),
        model_name="org/model",
        kv_rank=0x01000100,
        object_group_id=0,
        cache_salt=salt,
    )


def _wait(adapter: FSL2Adapter, task_id: int) -> None:
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if task_id in adapter.pop_completed_store_tasks():
            return
        time.sleep(0.01)
    raise AssertionError("store task did not complete")


def _adapter(tmp_path: Path, n: int, start: int) -> FSL2Adapter:
    return FSL2Adapter(
        FSL2AdapterConfig.from_dict(
            {
                "base_path": str(tmp_path),
                "use_odirect": False,
                "use_fdp": True,
                "fdp_stream_number": n,
                "start_fdp_stream_id": start,
                "fdp_hint_source": "cache_salt",
                "max_capacity_gb": 1,
            }
        )
    )


def _record_streams(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    seen: dict[str, int] = {}

    def fake_set_stream(fd: int, stream_id: int) -> bool:
        seen[Path(f"/proc/self/fd/{fd}").resolve().name] = stream_id
        return True

    monkeypatch.setattr(fsmod, "set_fdp_stream", fake_set_stream)
    return seen


def test_cache_salt_is_the_default_and_unknown_is_rejected(tmp_path: Path) -> None:
    cfg = FSL2AdapterConfig.from_dict({"base_path": str(tmp_path)})
    assert cfg.fdp_hint_source == "cache_salt"
    with pytest.raises(ValueError):
        FSL2AdapterConfig.from_dict(
            {"base_path": str(tmp_path), "fdp_hint_source": "object_group_id"}
        )


def test_mixed_batch_round_robin_per_salt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    n, start = 7, 40
    seen = _record_streams(monkeypatch)
    adapter = _adapter(tmp_path, n, start)
    try:
        salts = ["a05u%04d" % t for t in range(24)]
        keys = [_key(i, salts[i % len(salts)]) for i in range(96)]
        # One batch, one (misleading) request_id: placement must ignore it.
        _wait(
            adapter,
            adapter.submit_store_task(
                keys,
                [_Buf(b"k" * 4096) for _ in keys],  # type: ignore[list-item]
                request_id="whoever-set-the-hint-last",
            ),
        )
        owner_stream: dict[str, int] = {}
        for key in keys:
            got = seen[adapter._key_to_file_and_tmp_path(key)[1].name]
            assert start <= got < start + n
            # every key of one owner on one stream
            assert owner_stream.setdefault(key.cache_salt, got) == got
        # first-seen round robin: 24 owners over 7 streams -> 4 or 3 owners each
        per_stream: dict[int, int] = {}
        for s in owner_stream.values():
            per_stream[s] = per_stream.get(s, 0) + 1
        assert len(per_stream) == n
        assert sorted(set(per_stream.values())) == [3, 4]
        assert [owner_stream[s] for s in salts[:n]] == list(range(start, start + n))
    finally:
        adapter.close()


def test_unsalted_key_gets_no_directive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """How a replay reproduces raw_block's "bucket beyond the registered
    placement ids" fallback: an empty salt is written without a stream."""
    calls: list[int] = []
    monkeypatch.setattr(
        fsmod, "set_fdp_stream", lambda fd, sid: calls.append(sid) or True
    )
    adapter = _adapter(tmp_path, 4, 1)
    try:
        keys = [_key(1, ""), _key(2, "a00u0001")]
        _wait(
            adapter,
            adapter.submit_store_task(
                keys,
                [_Buf(b"k" * 4096) for _ in keys],  # type: ignore[list-item]
                request_id="r",
            ),
        )
        assert calls == [1]
        assert len(list(tmp_path.glob("*.data"))) == 2
    finally:
        adapter.close()


def test_bucket_named_salt_pins_its_stream_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``b<app>_<bucket>`` salt maps to ``start + bucket`` in every process.

    The benchmark names each salt after the bucket it stands for, and an
    instance is relaunched many times over a long arm. Under first-seen
    round-robin a restart hands the same bucket a different stream, so the
    bucket's new data lands in reclaim units still holding another bucket's
    data. Pinning the offset keeps one bucket on one stream for the whole run.
    """
    seen: list[tuple[int, int]] = []
    monkeypatch.setattr(
        fsmod,
        "set_fdp_stream",
        lambda fd, sid: seen.append((fd, sid)) or True,
    )
    n, start = 28, 6
    # generation 1 stores the buckets in one order, generation 2 in another
    orders = (list(range(n)), list(reversed(range(n))))
    mappings: list[dict[str, int]] = []
    for order in orders:
        adapter = _adapter(tmp_path, n, start)
        try:
            seen.clear()
            keys = [_key(i, "b005_%02d:t" % b) for i, b in enumerate(order)]
            _wait(
                adapter,
                adapter.submit_store_task(
                    keys,
                    [_Buf(b"v" * 4096) for _ in keys],  # type: ignore[list-item]
                    request_id="r",
                ),
            )
            mappings.append(dict(adapter._fdp_salt_to_stream))
        finally:
            adapter.close()

    assert mappings[0] == mappings[1], "restart reshuffled the bucket -> stream map"
    assert mappings[0] == {"b005_%02d:t" % b: start + b for b in range(n)}
    assert sorted(mappings[0].values()) == list(range(start, start + n))


def test_bucket_index_beyond_the_range_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bucket index the instance has no stream for must stay inside its range."""
    monkeypatch.setattr(fsmod, "set_fdp_stream", lambda fd, sid: True)
    n, start = 4, 10
    adapter = _adapter(tmp_path, n, start)
    try:
        keys = [_key(i, "b005_%02d:t" % b) for i, b in enumerate((0, 9, 2, 17))]
        _wait(
            adapter,
            adapter.submit_store_task(
                keys,
                [_Buf(b"v" * 4096) for _ in keys],  # type: ignore[list-item]
                request_id="r",
            ),
        )
        m = adapter._fdp_salt_to_stream
        assert m["b005_00:t"] == start      # in range: pinned
        assert m["b005_02:t"] == start + 2  # in range: pinned
        for salt in ("b005_09:t", "b005_17:t"):
            assert start <= m[salt] < start + n  # out of range: round-robin, still inside
    finally:
        adapter.close()
