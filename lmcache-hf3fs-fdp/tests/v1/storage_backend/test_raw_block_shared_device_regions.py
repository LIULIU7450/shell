# SPDX-License-Identifier: Apache-2.0
"""Several raw_block instances sharing one device, each in its own byte range.

The FDP workload planner runs 15 independent instances on one namespace and gives each one a
metadata region and a data region via meta_base_offset / data_base_offset in the adapter JSON.
These tests build the cores through RawBlockL2AdapterConfig.from_dict -- the path those JSON
files take -- because that is where the offsets used to be dropped: every instance then laid
out its data from meta_total_bytes and its checkpoints at 0, and the instances overwrote one
another's slots and checkpoints.
"""

# Future
from __future__ import annotations

# Third Party
import pytest

# First Party
from lmcache.v1.distributed.l2_adapters.raw_block_l2_adapter import (
    RawBlockL2AdapterConfig,
)
from lmcache.v1.storage_backend.raw_block import RawBlockCore, encode_object_key
from tests.v1.storage_backend.raw_block_test_utils import (
    RAW_BLOCK_CI_SLOT_BYTES,
    make_empty_memory_obj,
    make_memory_obj,
    make_object_key,
    make_raw_block_file,
    memory_obj_bytes,
)

pytest.importorskip("lmcache_rust_raw_block_io")

MiB = 1024 * 1024
META = 1 * MiB              # per-instance metadata region
SLOTS = 32                  # data slots per instance
SPAN = SLOTS * RAW_BLOCK_CI_SLOT_BYTES
N = 3                       # instances
DEVICE = N * META + N * SPAN


def _planner_dict(path, i: int, **extra) -> dict:
    """Mirror bench/fdp_workload.py: metadata regions first, then data regions in order."""
    data_off = N * META + i * SPAN
    d = {
        "type": "raw_block",
        "device_path": str(path),
        "slot_bytes": RAW_BLOCK_CI_SLOT_BYTES,
        "use_odirect": False,
        "enable_zero_copy": False,
        "block_align": 4096,
        "header_bytes": 4096,
        "meta_total_bytes": META,
        "meta_base_offset": i * META,
        "data_base_offset": data_off,
        "capacity_bytes": data_off + SPAN,
        "meta_magic": "WL%06d" % i,
        "meta_enable_periodic": False,
        "load_checkpoint_on_init": True,
        "meta_idle_quiet_ms": 0,
        "io_engine": "posix",
    }
    d.update(extra)
    return d


def _core(path, i: int) -> RawBlockCore:
    cfg = RawBlockL2AdapterConfig.from_dict(_planner_dict(path, i)).to_core_config()
    return RawBlockCore(cfg, key_namespace="object")


def _payload(i: int, k: int) -> bytes:
    return bytes([16 * i + k + 1]) * (2048 + 512 * k)


def test_planner_offsets_reach_the_core(tmp_path):
    path = make_raw_block_file(tmp_path, DEVICE)
    for i in range(N):
        cfg = RawBlockL2AdapterConfig.from_dict(_planner_dict(path, i)).to_core_config()
        assert cfg.meta_base_offset == i * META
        assert cfg.data_base_offset == N * META + i * SPAN
        core = RawBlockCore(cfg, key_namespace="object")
        try:
            # the layout is computed lazily; a put forces it
            spec = encode_object_key(make_object_key(1000 + i))
            assert core.put_many([spec], [make_memory_obj(b"x" * 100)]).results == [True]
            assert core.data_base_offset() == N * META + i * SPAN
            assert core.metadata_container_offsets() == [i * META, i * META + META // 2]
            assert core.report_status()["usable_capacity_bytes"] == SPAN
        finally:
            core.close()


def test_instances_sharing_a_device_do_not_overwrite_each_other(tmp_path):
    path = make_raw_block_file(tmp_path, DEVICE)
    cores = [_core(path, i) for i in range(N)]
    specs = {i: [encode_object_key(make_object_key(100 * i + k)) for k in range(SLOTS)]
             for i in range(N)}
    try:
        # interleave the writers, filling every slot of every instance
        for k in range(SLOTS):
            for i in range(N):
                r = cores[i].put_many([specs[i][k]], [make_memory_obj(_payload(i, k % 8))])
                assert r.results == [True]
        for i in range(N):
            lo, hi = N * META + i * SPAN, N * META + (i + 1) * SPAN
            for k in range(SLOTS):
                off = cores[i].entry_offset(specs[i][k].encoded)
                assert lo <= off < hi, "instance %d slot outside its region" % i
                want = _payload(i, k % 8)
                got = make_empty_memory_obj(len(want))
                assert cores[i].load_many_into([specs[i][k].encoded], [got]) == [True]
                assert memory_obj_bytes(got) == want, "instance %d key %d corrupted" % (i, k)
        for c in cores:
            c.checkpoint_now()
    finally:
        for c in cores:
            c.close()

    # each instance recovers its own checkpoint, and only its own keys
    for i in range(N):
        c = _core(path, i)
        try:
            assert c.indexed_key_count() == SLOTS
            for j in range(N):
                assert c.contains_key(specs[j][0].encoded) is (i == j)
            want = _payload(i, 3)
            got = make_empty_memory_obj(len(want))
            assert c.load_many_into([specs[i][3].encoded], [got]) == [True]
            assert memory_obj_bytes(got) == want
        finally:
            c.close()


def test_default_layout_is_unchanged(tmp_path):
    path = make_raw_block_file(tmp_path, 8 * MiB)
    d = _planner_dict(path, 0)
    for k in ("meta_base_offset", "data_base_offset"):
        d.pop(k)
    d["capacity_bytes"] = 0
    core = RawBlockCore(RawBlockL2AdapterConfig.from_dict(d).to_core_config(),
                        key_namespace="object")
    try:
        spec = encode_object_key(make_object_key(7))
        assert core.put_many([spec], [make_memory_obj(b"y" * 10)]).results == [True]
        assert core.data_base_offset() == META
        assert core.metadata_container_offsets() == [0, META // 2]
    finally:
        core.close()


@pytest.mark.parametrize("meta_base,data_base", [(N * META, N * META), (4096 + 1, 0), (0, 123)])
def test_overlapping_or_misaligned_regions_are_rejected(tmp_path, meta_base, data_base):
    path = make_raw_block_file(tmp_path, DEVICE)
    d = _planner_dict(path, 0, meta_base_offset=meta_base, data_base_offset=data_base)
    with pytest.raises(ValueError):
        RawBlockL2AdapterConfig.from_dict(d)


def test_checkpoint_from_a_different_data_layout_is_ignored(tmp_path):
    path = make_raw_block_file(tmp_path, DEVICE)
    spec = encode_object_key(make_object_key(55))
    c = _core(path, 0)
    try:
        assert c.put_many([spec], [make_memory_obj(b"z" * 64)]).results == [True]
        c.checkpoint_now()
    finally:
        c.close()
    # same metadata region and magic, data moved by one instance span
    d = _planner_dict(path, 0, data_base_offset=N * META + SPAN, capacity_bytes=N * META + 2 * SPAN)
    moved = RawBlockCore(RawBlockL2AdapterConfig.from_dict(d).to_core_config(),
                         key_namespace="object")
    try:
        assert moved.indexed_key_count() == 0
    finally:
        moved.close()
