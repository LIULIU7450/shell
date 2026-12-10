#!/usr/bin/env python3
"""Replay the RECORDED lookups (submit_prefetch_task) as real reads (2026-11-24).

The recordings carry one lookup per request (keys = the request's prefix chunks) and no read
completions, because the recording cache (1 GiB L1, no eviction) never hit. Replayed through the
stock handler they either fail (the recorded args predate PrefetchRequestSpec) or, on a cache that
does hit, leave every found key read-locked in L1 until the store pipeline stalls -- which is why
the planner used to build traces with --drop-prefetch.

This handler does what the serving engine does with a lookup: submit it (L1 hits are returned at
once, L2 hits are loaded from the drive into L1), wait for the load, then release the read locks.
Hit or miss is decided by the replay's OWN cache (L1 size, regions, eviction), so the device read
volume follows the configuration under test. A miss needs no action here: every looked-up key is
stored by a later recorded reserve/finish (keys looked up but never stored = 0 in all 15 traces),
so a miss is followed by the store the engine would issue after recomputing, and a hit makes that
later store a duplicate that the cache skips. Payloads of recorded objects are not deterministic,
so nothing is verified; fresh-KV reads keep their own verified path.

Counters (added to FreshStats.values, so they appear in the fresh_kv summary):
  rec_lookups, rec_keys, rec_l1_hits, rec_l2_hits, rec_misses, rec_seconds, rec_failed
"""
import time

from lmcache.v1.distributed.api import PrefetchRequestSpec, TrimPolicy
from fresh_kv_reads import PendingRead, ReadAfterWriteError, ReadAfterWriteTimeout, cleanup_pending_read

PROGRESS_EVERY_S = 60   # the replay is stopped by SIGTERM, so the final summary never prints

COUNTERS = dict(rec_lookups=0, rec_keys=0, rec_l1_hits=0, rec_l2_hits=0, rec_misses=0,
                rec_seconds=0.0, rec_failed=0)


def build_spec(args):
    """PrefetchRequestSpec from a recorded lookup: the new form carries it, the old one does not."""
    spec = args.get("spec")
    if isinstance(spec, PrefetchRequestSpec):
        return spec
    keys = list(args.get("keys") or [])
    layout = args.get("layout_desc")
    if not keys or layout is None:
        return None
    groups = {0, *(k.object_group_id for k in keys)}
    # PREFIX = the engine's lookup semantics: the longest contiguous found run is retained.
    return PrefetchRequestSpec(keys=keys, group_layout_descs={g: layout for g in groups},
                               policy=TrimPolicy.PREFIX)


def make_handler(fresh_stats):
    with fresh_stats.lock:
        for k, v in COUNTERS.items():
            fresh_stats.values.setdefault(k, v)
    last = [time.monotonic()]

    def progress():
        now = time.monotonic()
        if now - last[0] < PROGRESS_EVERY_S:
            return
        last[0] = now
        with fresh_stats.lock:
            v = dict(fresh_stats.values)
        print("[%s] RECREAD lookups=%d keys=%d l1_hits=%d l2_hits=%d misses=%d failed=%d seconds=%.1f"
              % (time.strftime("%H:%M:%S"), v['rec_lookups'], v['rec_keys'], v['rec_l1_hits'],
                 v['rec_l2_hits'], v['rec_misses'], v['rec_failed'], v['rec_seconds']), flush=True)

    def recorded_lookup(ctx, args):
        spec = build_spec(args)
        if spec is None:
            return
        sm = ctx.sm
        started = time.monotonic()
        pending = None
        try:
            handle = sm.submit_prefetch_task(spec)
            pending = PendingRead(spec.keys[0], handle, keys=tuple(spec.keys))
            if not sm.wait_prefetch_status(handle, timeout=fresh_stats.read_timeout):
                raise ReadAfterWriteTimeout('recorded lookup timed out; handle kept for the drain',
                                            pending=pending)
            found = sm.query_prefetch_status(handle)
            if found is None:
                raise ReadAfterWriteError('recorded lookup completed without a result', pending=pending)
            pending.found = found
            pending.consumed = True
            n_found = len(found.gather(list(spec.keys)))
            n_l1 = min(n_found, len(handle.l1_found_indices))
            cleanup_pending_read(sm, pending, 0)       # release exactly once
            with fresh_stats.lock:
                v = fresh_stats.values
                v['rec_lookups'] += 1
                v['rec_keys'] += len(spec.keys)
                v['rec_l1_hits'] += n_l1
                v['rec_l2_hits'] += n_found - n_l1
                v['rec_misses'] += len(spec.keys) - n_found
                v['rec_seconds'] += time.monotonic() - started
            progress()
        except Exception as exc:
            fresh_stats.stopped.set()
            with fresh_stats.lock:
                fresh_stats.values['rec_failed'] += 1
                if isinstance(exc, ReadAfterWriteError) and exc.pending is not None:
                    fresh_stats.pending_reads.append(exc.pending)
                elif pending is not None and not pending.released:
                    fresh_stats.pending_reads.append(pending)
            raise

    return recorded_lookup
