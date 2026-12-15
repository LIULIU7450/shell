# SPDX-License-Identifier: Apache-2.0
"""L2 eviction must pull an overshooting adapter back to the band floor in one pass.

A fixed ``eviction_ratio`` per 1 Hz pass caps reclaim at ratio x capacity per second,
so an adapter written faster than that climbs past capacity and keeps climbing.
"""

# Standard
from pathlib import Path
import time

# First Party
from lmcache.v1.distributed.api import ObjectKey
from lmcache.v1.distributed.config import EvictionConfig
from lmcache.v1.distributed.l2_adapters.fs_l2_adapter import (
    FSL2Adapter,
    FSL2AdapterConfig,
    _object_key_to_filename,
)
from lmcache.v1.distributed.storage_controllers.eviction_controller import (
    L2AdapterEvictionState,
    L2EvictionController,
)

MiB = 1 << 20


def _fill(base: Path, n: int, size: int) -> None:
    now = time.time()
    for i in range(n):
        key = ObjectKey(chunk_hash=i.to_bytes(4, "big"), model_name="m", kv_rank=0)
        path = base / _object_key_to_filename(key)
        path.write_bytes(b"\1" * size)
        import os

        os.utime(path, (now - n + i, now - n + i))  # older first


def _usage_after_one_pass(tmp_path: Path, watermark: float, ratio: float) -> float:
    # capacity 100 MiB, 150 files of 1 MiB on disk -> usage 1.5 (recovered at start)
    _fill(tmp_path, 150, MiB)
    adapter = FSL2Adapter(
        FSL2AdapterConfig.from_dict(
            {"base_path": str(tmp_path), "max_capacity_gb": 100 * MiB / (1 << 30)}
        )
    )
    try:
        cfg = EvictionConfig(
            eviction_policy="LRU", trigger_watermark=watermark, eviction_ratio=ratio
        )
        state = L2AdapterEvictionState(0, adapter, cfg)
        assert adapter.get_usage().usage_fraction > 1.4
        L2EvictionController([state])._check_and_evict_global(state)
        return adapter.get_usage().usage_fraction
    finally:
        adapter.close()


def test_small_ratio_still_reaches_band_floor_in_one_pass(tmp_path: Path) -> None:
    usage = _usage_after_one_pass(tmp_path, 0.97, 0.03)
    # floor = 0.97 * 0.97 = 0.9409; a fixed 3% pass would leave ~1.455
    assert usage <= 0.95


def test_pass_below_overshoot_keeps_configured_ratio(tmp_path: Path) -> None:
    """Just over the watermark, the pass is the configured slice, not more."""
    _fill(tmp_path, 92, MiB)  # usage 0.92 of a 100 MiB capacity
    adapter = FSL2Adapter(
        FSL2AdapterConfig.from_dict(
            {"base_path": str(tmp_path), "max_capacity_gb": 100 * MiB / (1 << 30)}
        )
    )
    try:
        cfg = EvictionConfig(
            eviction_policy="LRU", trigger_watermark=0.9, eviction_ratio=0.1
        )
        state = L2AdapterEvictionState(0, adapter, cfg)
        L2EvictionController([state])._check_and_evict_global(state)
        usage = adapter.get_usage().usage_fraction
        # 10% of 92 keys ~ 9 removed -> ~0.83; must not collapse far below the floor
        assert 0.78 <= usage <= 0.84
    finally:
        adapter.close()
