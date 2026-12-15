# SPDX-License-Identifier: Apache-2.0
"""Tests for FSL2Adapter recovering files a previous process left on disk.

A restarted adapter must account for existing files and hand them to its
listeners; otherwise stores skip them (the file exists), eviction never
selects them (no listener knows about them), and they occupy disk forever.
"""

# Standard
from pathlib import Path
import os
import time

# Third Party
import pytest

# First Party
from lmcache.v1.distributed.api import ObjectKey
from lmcache.v1.distributed.l2_adapters.fs_l2_adapter import (
    FSL2Adapter,
    FSL2AdapterConfig,
    _object_key_to_filename,
)


class _RecordingListener:
    def __init__(self) -> None:
        self.stored: list[tuple[ObjectKey, int]] = []

    def on_l2_keys_stored(self, keys: list[ObjectKey], sizes: list[int]) -> None:
        self.stored.extend(zip(keys, sizes, strict=True))

    def on_l2_keys_accessed(self, keys: list[ObjectKey]) -> None:
        pass

    def on_l2_keys_deleted(self, keys: list[ObjectKey]) -> None:
        pass


def _key(i: int, salt: str = "") -> ObjectKey:
    return ObjectKey(
        chunk_hash=bytes([i]) * 4,
        model_name="org/model",
        kv_rank=0x01000100,
        object_group_id=i,
        cache_salt=salt,
    )


def _write(base: Path, key: ObjectKey, size: int, mtime: float) -> None:
    path = base / _object_key_to_filename(key)
    path.write_bytes(b"\0" * size)
    os.utime(path, (mtime, mtime))


def _adapter(base: Path, **extra) -> FSL2Adapter:
    cfg = {"base_path": str(base), "max_capacity_gb": 1}
    cfg.update(extra)
    return FSL2Adapter(FSL2AdapterConfig.from_dict(cfg))


def test_existing_files_are_accounted_and_seeded_oldest_first(tmp_path: Path) -> None:
    now = time.time()
    newer, older, salted = _key(1), _key(2), _key(3, "b001:t")
    _write(tmp_path, newer, 4096, now)
    _write(tmp_path, older, 8192, now - 100)
    _write(tmp_path, salted, 12288, now - 50)

    adapter = _adapter(tmp_path)
    try:
        usage = adapter.get_usage()
        assert usage.total_bytes_used == 4096 + 8192 + 12288
        assert usage.bytes_by_cache_salt == {"": 4096 + 8192, "b001:t": 12288}
        assert adapter.report_status()["recovered_files_count"] == 3

        listener = _RecordingListener()
        adapter.register_listener(listener)  # type: ignore[arg-type]
        assert listener.stored == [(older, 8192), (salted, 12288), (newer, 4096)]
    finally:
        adapter.close()


def test_stale_temp_files_removed_and_foreign_files_ignored(tmp_path: Path) -> None:
    key = _key(1)
    _write(tmp_path, key, 4096, time.time())
    (tmp_path / (_object_key_to_filename(_key(2))[: -len(".data")] + ".tmp")).write_bytes(b"x")
    (tmp_path / "not-ours.txt").write_bytes(b"y")

    adapter = _adapter(tmp_path)
    try:
        assert adapter.get_usage().total_bytes_used == 4096
        assert not list(tmp_path.glob("*.tmp"))
        assert (tmp_path / "not-ours.txt").exists()
    finally:
        adapter.close()


def test_relative_tmp_dir_contents_are_cleared(tmp_path: Path) -> None:
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    (tmp_dir / _object_key_to_filename(_key(9))).write_bytes(b"partial")

    adapter = _adapter(tmp_path, relative_tmp_dir="tmp")
    try:
        assert not any(tmp_dir.iterdir())
        assert adapter.get_usage().total_bytes_used == 0
    finally:
        adapter.close()


def test_recovery_can_be_disabled(tmp_path: Path) -> None:
    _write(tmp_path, _key(1), 4096, time.time())
    adapter = _adapter(tmp_path, recover_existing_files=False)
    try:
        assert adapter.get_usage().total_bytes_used == 0
        listener = _RecordingListener()
        adapter.register_listener(listener)  # type: ignore[arg-type]
        assert listener.stored == []
    finally:
        adapter.close()


def test_recover_existing_files_must_be_bool(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        FSL2AdapterConfig.from_dict(
            {"base_path": str(tmp_path), "recover_existing_files": "yes"}
        )


# ---------------------------------------------------------------------------
# Accounting must match disk when the same key is stored repeatedly/concurrently
# ---------------------------------------------------------------------------


class _Buf:
    def __init__(self, data: bytes) -> None:
        self._data = bytearray(data)

    @property
    def byte_array(self) -> memoryview:
        return memoryview(self._data)


def _wait_tasks(adapter: FSL2Adapter, task_ids: list[int]) -> None:
    pending = set(task_ids)
    deadline = time.monotonic() + 10.0
    while pending and time.monotonic() < deadline:
        pending -= set(adapter.pop_completed_store_tasks())
        time.sleep(0.01)
    assert not pending, "store tasks did not complete"


def _disk_bytes(base: Path) -> int:
    return sum(p.stat().st_size for p in base.glob("*.data"))


def test_repeated_concurrent_stores_of_one_key_account_once(tmp_path: Path) -> None:
    """A hot key re-finished while its store is in flight must not double-count.

    Before the fix, concurrent tasks for one key both passed the existence check,
    both wrote the same temp path and both added the size -- on a rewrite-heavy app
    accounting drifted ~10% above disk within seconds.
    """
    adapter = _adapter(tmp_path, max_capacity_gb=1)
    try:
        key = _key(7)
        payload = b"z" * (1 << 20)
        task_ids = [
            adapter.submit_store_task([key], [_Buf(payload)])  # type: ignore[list-item]
            for _ in range(32)
        ]
        _wait_tasks(adapter, task_ids)
        assert _disk_bytes(tmp_path) == len(payload)
        assert adapter.get_usage().total_bytes_used == len(payload)
        assert not list(tmp_path.glob("*.tmp"))
    finally:
        adapter.close()


def test_delete_then_restore_keeps_accounting_equal_to_disk(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, max_capacity_gb=1)
    try:
        keys = [_key(i) for i in range(1, 9)]
        payload = b"q" * 4096
        for _ in range(3):  # store, delete, store again
            _wait_tasks(adapter, [adapter.submit_store_task(keys, [_Buf(payload) for _ in keys])])  # type: ignore[list-item]
            assert adapter.get_usage().total_bytes_used == _disk_bytes(tmp_path) == 8 * 4096
            adapter.delete(keys[:4])
            assert adapter.get_usage().total_bytes_used == _disk_bytes(tmp_path) == 4 * 4096
            adapter.delete(keys[:4])  # deleting absent keys subtracts nothing
            assert adapter.get_usage().total_bytes_used == 4 * 4096
    finally:
        adapter.close()


def test_recovered_file_deleted_subtracts_its_recovered_size(tmp_path: Path) -> None:
    key = _key(5)
    _write(tmp_path, key, 8192, time.time())
    adapter = _adapter(tmp_path)
    try:
        assert adapter.get_usage().total_bytes_used == 8192
        adapter.delete([key])
        assert adapter.get_usage().total_bytes_used == 0
    finally:
        adapter.close()
