#!/usr/bin/env python3
"""End-to-end LMCache MP storage replay against a raw NVMe namespace, with device counters.

Uses LMCache's own StorageReplayDriver and dispatcher, so the operations really do traverse
StorageManager -> L1 manager -> store controller -> raw-block L2 adapter -> io_uring_cmd NVMe
passthrough. The one thing added on top of `lmcache trace replay` is a DRAIN: the CLI closes the
StorageManager as soon as the last record is dispatched, which cancels in-flight store tasks
("Cleaning up in-flight store task ...") and loses most of the writes. This waits for the store
queue to empty first, so the measured device bytes correspond to the whole replayed workload.
"""
import argparse, json, os, sys, threading, time

os.environ.setdefault("LMCACHE_DISABLE_BANNER", "1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import waf  # noqa: E402
from lmcache.v1.distributed.config import parse_args as parse_sm_args  # noqa: E402
from lmcache.cli.commands.trace._driver import StorageReplayDriver  # noqa: E402
from lmcache.v1.mp_observability.trace.reader import TraceReader  # noqa: E402


def _fresh_modules():
    """Imported only for --fresh-kv, so a plain replay never depends on them."""
    from fresh_kv import FreshKVReader, FreshReuseSchedule, FreshStats, make_dispatcher
    return FreshKVReader, FreshReuseSchedule, FreshStats, make_dispatcher


def build_driver(sm_config, trace_path, a, dispatcher=None):
    """Construct the replay driver, tolerating LMCache builds without the newer knobs.

    ``fdp_hint_mode`` exists only where the replay has been taught to synthesise the FDP hint the
    MP store path normally supplies, and ``reserve_retry_seconds`` only where reserve_write
    back-pressure was added. Falling back keeps one harness usable against both.
    """
    extra = {"dispatcher": dispatcher} if dispatcher is not None else {}
    try:
        return StorageReplayDriver(sm_config, trace_path,
                                   reserve_retry_seconds=a.reserve_retry_secs,
                                   fdp_hint_mode=a.fdp_hint_mode, **extra)
    except TypeError:
        if dispatcher is not None:
            raise SystemExit("--fresh-kv needs an LMCache whose StorageReplayDriver accepts "
                             "dispatcher=, reserve_retry_seconds= and fdp_hint_mode=")
    if a.fdp_hint_mode != "none":
        print("WARNING: this LMCache build has no fdp_hint_mode; if its L2 adapter places by "
              "request id (fs), every write will use the DEFAULT stream", flush=True)
    try:
        return StorageReplayDriver(sm_config, trace_path,
                                   reserve_retry_seconds=a.reserve_retry_secs)
    except TypeError:
        print("WARNING: this LMCache build has no reserve_retry_seconds; a short reserve_write "
              "will DROP the write instead of waiting, so replay_fidelity may be far below 1.0",
              flush=True)
        return StorageReplayDriver(sm_config, trace_path)


def rebind(driver, path):
    """Point an existing driver at the next trace segment without rebuilding the
    StorageManager. LMCache's driver owns one reader per instance and has no public way to swap
    it, so the harness does it here; nothing in LMCache is modified."""
    driver._reader.close()
    driver._reader = TraceReader(path)
    driver._trace_path = path


def find_counts(status):
    """Pull the store-queue depth out of the nested report_status tree."""
    pend = inflight = 0
    stack = [status]
    while stack:
        n = stack.pop()
        if isinstance(n, dict):
            if "pending_keys_count" in n:
                pend += int(n.get("pending_keys_count") or 0)
            if "in_flight_task_count" in n:
                inflight += int(n.get("in_flight_task_count") or 0)
            stack.extend(n.values())
        elif isinstance(n, list):
            stack.extend(n)
    return pend, inflight


_SCALAR_TYPES = (bool, int, float, str, type(None))

# raw_block only: segment field name -> key inside report_status()["l2_adapters"][0]["core"].
# These names are what results/e2e/*/segments.json has always used; keep them byte for byte
# so old raw_block runs stay comparable with new ones.
_RAW_BLOCK_CORE_FIELDS = (
    ("l2_indexed_keys", "indexed_key_count"),
    ("l2_next_slot", "next_slot"),
    ("l2_free_slots", "free_slot_count"),
    ("l2_max_slots", "max_slots"),
)

# Bound the generic flattening so an adapter that reports a 128-entry placement map (or a
# deep nested tree) does not write that map into every segment record.
_MAX_FLATTEN_DEPTH = 2
_MAX_NESTED_DICT_ITEMS = 16
_MAX_INLINE_LIST_ITEMS = 8

_LOGGED_TAGS = set()


def log_once(log, tag, msg):
    """Log `msg` the first time `tag` is seen. Per-segment problems are reported once."""
    if tag in _LOGGED_TAGS:
        return
    _LOGGED_TAGS.add(tag)
    log(msg)


def flatten_status(node, prefix, out, depth=0):
    """Flatten an adapter status dict into JSON-safe `prefix + key` scalars in `out`.

    Scalars pass through unchanged. Containers are summarised as `<name>_count` (plus
    `<name>_distinct_values` for an int-valued mapping, which is what a bucket ->
    placement-identifier map is); small containers are additionally recursed into or
    inlined so nothing interesting is dropped. Anything else is stringified, because
    segments.json is written with a plain json.dump and must stay serialisable.
    """
    if not isinstance(node, dict):
        return out
    for key, value in node.items():
        name = "%s%s" % (prefix, key)
        if isinstance(value, _SCALAR_TYPES):
            out[name] = value
        elif isinstance(value, dict):
            out[name + "_count"] = len(value)
            values = list(value.values())
            if values and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
                out[name + "_distinct_values"] = len(set(values))
            if depth < _MAX_FLATTEN_DEPTH and 0 < len(value) <= _MAX_NESTED_DICT_ITEMS:
                flatten_status(value, name + "_", out, depth + 1)
        elif isinstance(value, (list, tuple)):
            out[name + "_count"] = len(value)
            if 0 < len(value) <= _MAX_INLINE_LIST_ITEMS and all(
                    isinstance(v, _SCALAR_TYPES) for v in value):
                out[name] = list(value)
        else:
            out[name] = str(value)
    return out


def extract_l2_stats(status):
    """Per-segment L2 statistics for whichever L2 adapter this arm is running.

    The adapters do not share a report_status() shape. raw_block reports slot/index
    counters under ["core"] plus FDP placement bookkeeping at the adapter level; fs
    reports {is_healthy, type, base_path, use_odirect, event_loop_alive}; fs_native is a
    NativeConnectorL2Adapter and reports {is_healthy, type} plus its factory's
    extra_status {base_path, use_odirect, num_workers, read_ahead_size}. Reading only the
    raw_block names would silently drop every statistic the other two do report, so the
    raw_block names are emitted unchanged when that shape is present and otherwise the
    adapter's own fields are flattened under `l2_*`. The adapter type is always recorded
    so each arm's segments.json says what produced it.

    Args:
        status: the dict returned by StorageManager.report_status(), or anything at all.

    Returns:
        A flat dict of JSON-serialisable segment fields. Never raises: a missing or
        malformed status yields an `l2_stats_note` for the caller to log once.
    """
    out = {}
    if not isinstance(status, dict):
        out["l2_stats_note"] = "report_status() returned %s, not a dict" % type(status).__name__
        return out
    if "l2_adapters" not in status:
        out["l2_stats_note"] = "report_status() has no 'l2_adapters' key"
        return out
    adapters = status["l2_adapters"]
    if not isinstance(adapters, list):
        out["l2_stats_note"] = ("report_status()['l2_adapters'] is %s, not a list"
                                % type(adapters).__name__)
        return out
    out["l2_adapter_count"] = len(adapters)
    if not adapters:
        out["l2_stats_note"] = "report_status() reported no L2 adapters"
        return out
    ad = adapters[0]
    if not isinstance(ad, dict):
        out["l2_stats_note"] = "l2_adapters[0] is %s, not a dict" % type(ad).__name__
        return out

    out["l2_adapter_type"] = ad.get("type")
    out["l2_adapter_is_healthy"] = ad.get("is_healthy")

    core = ad.get("core")
    core = core if isinstance(core, dict) else {}
    if any(core_key in core for _, core_key in _RAW_BLOCK_CORE_FIELDS):
        for field, core_key in _RAW_BLOCK_CORE_FIELDS:
            out[field] = core.get(core_key)
        # Evidence that placement is actually being exercised, not merely configured:
        # how many distinct FDP placement identifiers the adapter has handed out so far,
        # and how many objects fell back to the default handle.
        buckets = ad.get("fdp_cache_salt_bucket_placements")
        buckets = buckets if isinstance(buckets, dict) else {}
        placement_ids = ad.get("fdp_placement_ids")
        placement_ids = placement_ids if isinstance(placement_ids, (list, tuple)) else []
        out["fdp_buckets_used"] = len(buckets)
        out["fdp_placement_ids_used"] = len(set(buckets.values()))
        out["fdp_placement_ids_configured"] = len(placement_ids)
        out["fdp_cache_salt_fallbacks"] = ad.get("fdp_cache_salt_fallback_count")
        return out

    # fs / fs_native / anything else: keep whatever it does report.
    flatten_status(ad, "l2_", out)
    return out


def _fmt(value, spec="%.1f"):
    """Format a device counter that may be absent. A dead controller yields None, not 0."""
    return "n/a" if value is None else spec % value


def stats_summary(dseg):
    """One-line per-segment L2 summary for the run log, in the shape the arm allows."""
    if "l2_max_slots" in dseg or "l2_indexed_keys" in dseg:
        return "keys=%s/%s pids=%s/%s" % (
            dseg.get("l2_indexed_keys"), dseg.get("l2_max_slots"),
            dseg.get("fdp_placement_ids_used"), dseg.get("fdp_placement_ids_configured"))
    # l2_adapter_* is the harness's own naming and l2_type / l2_is_healthy duplicate it;
    # the interesting part of a short line is what this adapter reports and nothing else.
    fields = sorted(k for k in dseg if k.startswith("l2_") and k not in (
        "l2_adapter_type", "l2_adapter_count", "l2_adapter_is_healthy",
        "l2_type", "l2_is_healthy"))
    shown = " ".join("%s=%s" % (k, dseg[k]) for k in fields[:4])
    return ("adapter=%s %s" % (dseg.get("l2_adapter_type"), shown)).rstrip()


#: Exit status for an L1 deadlock. run_longrun.sh treats it as fatal for the arm instead of
#: relaunching the instance into the same deadlock.
EXIT_L1_DEADLOCK = 3
#: Consecutive watchdog samples of the deadlock signature before giving up (x period seconds).
DEADLOCK_SAMPLES = 6


def start_watchdog(sm, log, period=20.0, outdir=None):
    """Log L1/L2 occupancy from a side thread.

    The replay's main thread blocks inside reserve_write when L1 cannot allocate, so by the time
    anything is wrong the only thread that could report status is the one that is stuck. This
    watchdog samples report_status() independently, which is the difference between "the run
    stalled" and "the run stalled with L1 holding N objects it refuses to free".
    """
    stuck = [0]

    def _loop():
        while True:
            try:
                st = sm.report_status()
                l1 = st.get("l1_manager") or {}
                pend, infl = find_counts(st)
                # DEADLOCK SIGNATURE: L1 full, nothing locked, nothing waiting for or in
                # flight to L2. Finished objects would be evicted within a second at this
                # occupancy, so a full L1 that stays full with no locks is holding
                # reservations whose write TTL expired before their finish arrived -- and
                # the L1 eviction policy never learns about unfinished objects, so nothing
                # will ever free them. Every later reservation then waits out
                # --reserve-retry-secs and gives up: the instance is alive, writes nothing,
                # and reports no error. Observed with L1 5.5 GiB for 48 tenants whose
                # interleaved first reservations needed 18.6 GiB.
                full = (l1.get("memory_usage_ratio") or 0.0) >= 0.98
                unlocked = not l1.get("write_locked_count") and not l1.get("read_locked_count")
                if full and unlocked and pend == 0 and infl == 0:
                    stuck[0] += 1
                else:
                    stuck[0] = 0
                if stuck[0] >= DEADLOCK_SAMPLES:
                    msg = ("L1 DEADLOCK: L1 %.0f%% full with %s objects, none locked, nothing "
                           "pending or in flight to L2 for %ds. Reservations expired unfinished "
                           "and cannot be evicted; this instance will never write again. L1 is "
                           "too small for the tenants' concurrent in-flight reservations -- "
                           "re-plan (fdp_workload.py sizes L1 above that peak)."
                           % (100.0 * (l1.get("memory_usage_ratio") or 0.0),
                              l1.get("total_object_count"), int(stuck[0] * period)))
                    log(msg)
                    if outdir:
                        try:
                            with open(os.path.join(outdir, "DEADLOCK"), "w") as f:
                                f.write(msg + "\n")
                        except OSError:
                            pass
                    os._exit(EXIT_L1_DEADLOCK)
                ad = (st.get("l2_adapters") or [{}])[0]
                core = ad.get("core") or {}
                log("watchdog: pending=%d in_flight=%d | L1 objects=%s locked(w/r)=%s/%s "
                    "used=%.1f/%.1f GiB (%.0f%%) | L2 %s"
                    % (pend, infl,
                       l1.get("total_object_count"),
                       l1.get("write_locked_count"), l1.get("read_locked_count"),
                       (l1.get("memory_used_bytes") or 0) / 2**30,
                       (l1.get("memory_total_bytes") or 0) / 2**30,
                       100.0 * (l1.get("memory_usage_ratio") or 0.0),
                       " ".join("%s=%s" % (k, core[k]) for k in
                                ("used_slots", "free_slots", "index_size", "max_slots")
                                if k in core)))
            except Exception as e:
                log("watchdog: report_status failed: %s: %s" % (type(e).__name__, e))
            time.sleep(period)

    t = threading.Thread(target=_loop, daemon=True, name="replay-watchdog")
    t.start()
    return t


def drain(sm, timeout, quiet_secs, log, fresh_stats=None):
    """Wait until the store pipeline is idle for `quiet_secs`, or `timeout` elapses.

    With --fresh-kv, also wait for every admitted write to be CONFIRMED stored in L2: the store
    queue can look empty in the gap between finish_write and the store worker picking it up.
    """
    t0 = time.monotonic()
    quiet_since = None
    last = None
    while time.monotonic() - t0 < timeout:
        try:
            p, f = find_counts(sm.report_status())
            u = fresh_stats.pending_l2_count() if fresh_stats is not None else 0
        except Exception as e:
            log("drain: report_status failed: %s" % e)
            return False, 0.0
        if (p, f, u) != last:
            log("drain: pending_keys=%d in_flight_tasks=%d%s  (t=%.0fs)"
                % (p, f, " store_unconfirmed=%d" % u if fresh_stats is not None else "",
                   time.monotonic() - t0))
            last = (p, f, u)
        if p == 0 and f == 0 and u == 0:
            if quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= quiet_secs:
                return True, time.monotonic() - t0
        else:
            quiet_since = None
        time.sleep(1.0)
    return False, time.monotonic() - t0


# SIGUSR1 dumps every Python thread's stack to stderr. The raw_block backend can stall with
# the device idle and LMCache still reporting hundreds of in-flight store tasks; the Rust worker
# reports nothing outstanding at that point, so the block is on the Python side and only a
# live thread dump identifies it. Registered here rather than in LMCache so nothing in the
# library changes:   kill -USR1 <pid>
import faulthandler as _faulthandler
import signal as _signal
_faulthandler.register(_signal.SIGUSR1, all_threads=True, chain=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--trace", required=True, nargs="+",
                    help="one or more trace segments, replayed in order against ONE long-lived "
                         "StorageManager, with a drain and a counter snapshot after each")
    ap.add_argument("--ctrl", default="",
                    help="e.g. /dev/nvme1; empty on a filesystem client with no local drive "
                         "(device counters are then sampled on the storage servers)")
    ap.add_argument("--blk", default="", help="block node to deallocate before the run")
    ap.add_argument("--l2-adapter", required=True, help="JSON adapter spec")
    ap.add_argument("--l1-size-gb", type=float, default=8)
    ap.add_argument("--eviction-policy", default="LRU")
    ap.add_argument("--eviction-trigger-watermark", type=float, default=0.8)
    ap.add_argument("--eviction-ratio", type=float, default=0.2)
    ap.add_argument("--read-timeout-secs", type=float, default=0.0,
                    help="how long a dependent read waits for its fresh write to reach L2. "
                         "0 means derive it from --reserve-retry-secs: a read must not give up "
                         "sooner than the write it depends on is allowed to take, or instances "
                         "die on a backlog the harness itself created.")
    ap.add_argument("--reserve-retry-secs", type=float, default=60.0,
                    help="how long to wait for L1 capacity before dropping a reservation. L1 is "
                         "freed only by the 1 Hz eviction controller, so a --time-step 0 replay "
                         "outruns the device by ~100x and exhausts the pool in seconds; waiting "
                         "reproduces the recording instead of dropping it. 0 = old drop-on-OOM.")
    ap.add_argument("--l2-store-policy", default="default", choices=["default", "skip_l1"])
    ap.add_argument("--fdp-hint-mode", default="object_group_id",
                    choices=["object_group_id", "cache_salt", "none"],
                    help="what to feed StorageManager.set_fdp_hints before each store. The fs L2 "
                         "adapter picks its FDP write stream by hashing the engine's request id; "
                         "a trace replay never goes through the MP store path that supplies one, "
                         "so without a synthesised hint every write lands on the default stream "
                         "and an FDP arm is indistinguishable from a conventional one. Ignored by "
                         "adapters that place from the key itself (raw_block) and by LMCache "
                         "builds without set_fdp_hints.")
    ap.add_argument("--fresh-kv", action="store_true",
                    help="jensen's synthetic KV evolution (fresh_kv.py): after each completed "
                         "write group, add new pseudorandom KV objects sampled from the frozen "
                         "WEKA follow-up profile, and read+verify each at the next two groups")
    ap.add_argument("--tolerate-l2-store-failures", action="store_true",
                    help="--fresh-kv: an L2 store LMCache could not place is counted "
                         "(l2_dropped_objects) and the run continues, as a real server would; "
                         "its verification reads are skipped. Default: stop the generation.")
    ap.add_argument("--seed", type=int, default=42, help="--fresh-kv sampling seed")
    ap.add_argument("--stream-index", type=int, default=0,
                    help="--fresh-kv stream id; the runner passes the instance index")
    ap.add_argument("--pass-offset", type=int, default=0,
                    help="--fresh-kv pass numbering start; the runner advances it per "
                         "generation so a relaunch never regenerates earlier fresh keys")
    ap.add_argument("--drain-timeout", type=float, default=3600)
    ap.add_argument("--drain-quiet-secs", type=float, default=5)
    ap.add_argument("--tail-secs", type=float, default=30)
    ap.add_argument("--logical-bytes", type=int, default=0)
    ap.add_argument("--outdir", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results", "e2e"))
    a = ap.parse_args()

    outdir = os.path.join(a.outdir, a.name)
    os.makedirs(outdir, exist_ok=True)
    logf = open(os.path.join(outdir, "run.log"), "a", buffering=1)

    def log(msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        print(line, flush=True)
        logf.write(line + "\n")

    if a.blk:
        log("deallocating %s" % a.blk)
        os.system("blkdiscard -f %s" % a.blk)
        time.sleep(10)

    sm_config = parse_sm_args([
        "--l1-size-gb", str(a.l1_size_gb),
        "--eviction-policy", a.eviction_policy,
        "--eviction-trigger-watermark", str(a.eviction_trigger_watermark),
        "--eviction-ratio", str(a.eviction_ratio),
        "--l2-store-policy", a.l2_store_policy,
        "--l2-adapter", a.l2_adapter,
    ])
    log("config built; L1=%.1f GiB policy=%s store_policy=%s" % (a.l1_size_gb, a.eviction_policy, a.l2_store_policy))
    log("l2 adapter: %s" % a.l2_adapter)

    s0 = waf.snapshot(a.ctrl, "pre")
    segments = []
    total_records = total_failed = 0
    drained = True
    total_requested = 0
    total_granted = 0
    total_waits = 0
    total_wait_secs = 0.0
    total_timeouts = 0
    total_unwritable = 0
    total_resident = 0
    # One StorageManager owns the device for the whole run; segments are replayed through it in
    # order. This is what AGENTS.md asks for: the storage owner stays alive across warmup and
    # measurement, so slot allocation, the L2 index and eviction state stay coherent throughout.
    driver = None
    fresh_stats = fresh_audit = reuse_schedule = None
    stopped = threading.Event()
    if a.fresh_kv:
        FreshKVReader, FreshReuseSchedule, FreshStats, make_dispatcher = _fresh_modules()
        read_timeout = a.read_timeout_secs or max(60.0, a.reserve_retry_secs)
        fresh_stats = FreshStats(stopped, read_timeout=read_timeout,
                                 tolerate_store_failures=a.tolerate_l2_store_failures)
        log("fresh-KV: reserve wait %.0fs, dependent-read wait %.0fs"
            % (a.reserve_retry_secs, read_timeout))
        reuse_schedule = FreshReuseSchedule()
        fresh_audit = open(os.path.join(outdir, "fresh-kv.jsonl"), "a", buffering=1)
        fresh_stats.audit = fresh_audit
    fresh_summaries = []
    # raw_block: the SafeReader (bench/replay_safety.py) holds each write group back until
    # the free raw slots can take it, draining the MP queue and waiting for L2 eviction rather
    # than letting RawBlockCore drop stores for want of a slot. fs has no slot limit.
    l2_spec = json.loads(a.l2_adapter)
    safe_reader = l2_spec.get("type") == "raw_block"
    slot_wait_seconds = 0.0
    if safe_reader:
        from replay_safety import SafeReader
        from lmcache.v1.mp_observability.trace.codecs import decode_args
        log("SafeReader on: admission burst %s keys, free slots at trigger %s"
            % (l2_spec.get("replay_max_admission_burst_keys"),
               (l2_spec.get("replay_l2_capacity_contract") or {}).get("free_slots_at_trigger")))

    def on_record(qualname, latency, failed):
        # --fresh-kv: stop at a safe write-group boundary after a failed record instead of
        # continuing an altered workload.
        if failed and a.fresh_kv:
            stopped.set()

    try:
        for i, tp in enumerate(a.trace):
            if stopped.is_set():
                log("stopping before segment %d: an earlier fresh-KV operation failed" % i)
                break
            if driver is None:
                driver = build_driver(sm_config, tp, a,
                                      make_dispatcher(fresh_stats) if a.fresh_kv else None)
                if a.fresh_kv:
                    driver.storage_manager.register_l2_listener(fresh_stats)
                    fresh_stats.protect_pending_from_eviction(driver.storage_manager)
                start_watchdog(driver.storage_manager, log, outdir=outdir)
            else:
                rebind(driver, tp)
            fresh_reader = None
            # kv40d (2026-12-01): KV40D_NO_SYNTHETIC=1 keeps the fresh-KV dispatcher (recorded
            # lookups replayed as reads, store accounting) but adds no synthetic objects.
            if a.fresh_kv and os.environ.get("KV40D_NO_SYNTHETIC") != "1":
                fresh_reader = FreshKVReader(driver._reader, a.seed, a.stream_index,
                                             a.pass_offset + i, stopped, fresh_audit,
                                             schedule=reuse_schedule,
                                             final_segment=i == len(a.trace) - 1)
                driver._reader = fresh_reader
            if safe_reader:
                driver._reader = SafeReader(
                    driver._reader, driver.storage_manager, l2_spec, stopped,
                    lambda: drain(driver.storage_manager, a.drain_timeout, 0.2, log,
                                  fresh_stats)[0],
                    decode_args)
            sseg0 = waf.snapshot(a.ctrl, "seg%d-start" % i)
            t0 = time.monotonic()
            result = driver.run(on_record=on_record) if a.fresh_kv else driver.run()
            t_replay = time.monotonic() - t0
            seg_slot_wait = driver._reader.wait_seconds if safe_reader else 0.0
            slot_wait_seconds += seg_slot_wait
            total_records += result.records_replayed
            total_failed += result.records_failed
            # reserve_write returns a SHORT dict when L1 cannot allocate, and StorageManager
            # swallows the OUT_OF_MEMORY, so a replay whose L1 is too small for the segment's
            # working set reproduces only part of the recording while still reporting
            # records_failed=0 and drained=True. Measured: a 15-tenant trace needing 13,293
            # objects per instance stored ~1,300 with L1=8 GiB -- about 10% -- silently.
            total_requested += getattr(result, "keys_requested", 0)
            total_granted += getattr(result, "keys_granted", 0)
            total_waits += getattr(result, "reserve_waits", 0)
            total_wait_secs += getattr(result, "reserve_wait_seconds", 0.0)
            total_timeouts += getattr(result, "reserve_timeouts", 0)
            total_unwritable += getattr(result, "keys_unwritable", 0)
            total_resident += getattr(result, "keys_skipped_resident", 0)
            if a.fresh_kv:
                ok_reads = fresh_stats.cleanup_reads(driver.storage_manager, a.drain_timeout)
            ok, t_drain = drain(driver.storage_manager, a.drain_timeout, a.drain_quiet_secs, log,
                                fresh_stats)
            if a.fresh_kv:
                ok = ok and ok_reads
                fs_now = fresh_stats.snapshot()
                tol = a.tolerate_l2_store_failures
                if (fs_now["pending_l2_objects"] or fs_now["original_pending_l2_objects"]
                        or (not tol and (fs_now["original_l2_failed_objects"]
                                         or fs_now["l2_failed_tasks"]))):
                    ok = False
                    log("ERROR: admitted KV has missing/failed L2 completions after drain: "
                        + json.dumps({k: fs_now[k] for k in (
                            "pending_l2_objects", "original_pending_l2_objects",
                            "original_l2_failed_objects", "l2_failed_tasks")}))
                if not ok:
                    stopped.set()
                fresh_summaries.append(fresh_reader.summary() if fresh_reader is not None else fresh_stats.summary() if hasattr(fresh_stats, "summary") else dict(fresh_stats.values))
            drained = drained and ok
            sseg1 = waf.snapshot(a.ctrl, "seg%d-end" % i)
            dseg = waf.delta(sseg0, sseg1)
            kreq = getattr(result, "keys_requested", 0)
            kgr = getattr(result, "keys_granted", 0)
            kres = getattr(result, "keys_skipped_resident", 0)
            dseg.update({"segment": i, "trace": tp, "records": result.records_replayed,
                         "failed": result.records_failed, "dispatch_s": round(t_replay, 1),
                         "drain_s": round(t_drain, 1), "drained": ok,
                         "keys_requested": kreq, "keys_granted": kgr,
                         "keys_dropped": kreq - kgr - kres,
                         "keys_skipped_resident": kres,
                         "replay_fidelity": round((kgr + kres) / kreq, 4) if kreq else None,
                         "reserve_waits": getattr(result, "reserve_waits", 0),
                         "reserve_wait_s": round(getattr(result, "reserve_wait_seconds", 0.0), 1),
                         "reserve_timeouts": getattr(result, "reserve_timeouts", 0),
                         "raw_slot_wait_s": round(seg_slot_wait, 1)})
            if a.fresh_kv:
                dseg.update(fresh_kv=fresh_summaries[-1], fresh_kv_cumulative=fs_now)
            if kreq and (kgr + kres) < kreq:
                log("WARNING segment %d: L1 refused %d of %d reservations (%.1f%% fidelity) -- "
                    "this replay is NOT faithful; raise --l1-size-gb or segment the trace"
                    % (i, kreq - kgr - kres, kreq, 100.0 * (kgr + kres) / kreq))
            # Per-segment L2 statistics. The shape depends on the adapter (raw_block vs
            # fs vs fs_native), so extraction is adapter-agnostic; a stats failure must
            # never abort a measured run, but it must not be silent either.
            try:
                stats = extract_l2_stats(driver.storage_manager.report_status())
            except Exception as e:
                stats = {"l2_stats_error": "%s: %s" % (type(e).__name__, e)}
            note = stats.get("l2_stats_note") or stats.get("l2_stats_error")
            if note:
                log_once(log, "l2-stats", "l2 stats unavailable: %s" % note)
            dseg.update(stats)
            segments.append(dseg)
            if a.ctrl and dseg.get("host_bytes") == 0 and not a.fresh_kv:
                log("segment %d wrote nothing; the store pipeline has stalled, stopping here" % i)
                json.dump({"segments": segments}, open(os.path.join(outdir, "segments.json"), "w"), indent=1)
                break
            # Write the data before formatting it. A device counter read can fail mid-arm
            # (a controller that stops answering leaves the fields None), and "%.1f" against
            # None raises TypeError right here -- which would kill the instance and take
            # segments.json with it, losing the measurement that was already in hand.
            json.dump({"segments": segments}, open(os.path.join(outdir, "segments.json"), "w"), indent=1)
            log("segment %d/%d: WAF=%s host=%s GiB nand=%s GiB %s MiB/s %s" %
                (i + 1, len(a.trace), dseg["device_WAF"], _fmt(dseg["host_GiB"]),
                 _fmt(dseg["nand_GiB"]), dseg["host_MiBps"], stats_summary(dseg)))
        try:
            status = driver.storage_manager.report_status()
            json.dump(status, open(os.path.join(outdir, "sm_status.json"), "w"), indent=1, default=str)
        except Exception as e:
            log("could not write sm_status.json: %s: %s" % (type(e).__name__, e))
    finally:
        if driver is not None:
            if a.fresh_kv:
                try:
                    fresh_stats.cleanup_reads(driver.storage_manager, a.drain_timeout)
                except Exception as e:
                    log("ERROR final read cleanup: %s: %s" % (type(e).__name__, e))
            driver.close()
        if fresh_audit is not None:
            fresh_audit.close()
    time.sleep(a.tail_secs)
    s1 = waf.snapshot(a.ctrl, "post")

    d = waf.delta(s0, s1, a.logical_bytes or None)
    d.update({"keys_requested": total_requested, "keys_granted": total_granted,
              "keys_dropped": total_requested - total_granted,
              # A mode="new" reservation of an already-resident key is a CACHE HIT the engine
              # would also skip, so it counts as faithfully reproduced. Only capacity losses are
              # infidelity. The raw grant ratio is kept as replay_grant_ratio for reference.
              "replay_fidelity": round((total_granted + total_resident) / total_requested, 4)
                                 if total_requested else None,
              "replay_grant_ratio": round(total_granted / total_requested, 4) if total_requested else None,
              "keys_skipped_resident": total_resident,
              "reserve_waits": total_waits, "reserve_wait_seconds": round(total_wait_secs, 1),
              "reserve_timeouts": total_timeouts, "keys_unwritable": total_unwritable,
              "reserve_retry_secs": a.reserve_retry_secs,
              "name": a.name, "trace": a.trace, "records_replayed": total_records,
              "records_failed": total_failed, "dispatch_seconds": None,
              "drained": drained, "l1_size_gb": a.l1_size_gb, "segments": segments,
              "l2_store_policy": a.l2_store_policy, "l2_adapter": json.loads(a.l2_adapter),
              "fdp_hint_mode": a.fdp_hint_mode,
              "raw_slot_wait_seconds": round(slot_wait_seconds, 1)})
    fresh_failed = False
    if a.fresh_kv:
        fk = fresh_stats.snapshot()
        fresh_failed = bool(fk["failed_objects"] or fk["read_failed_objects"]
                            or fk["pending_l2_objects"]
                            or (not a.tolerate_l2_store_failures
                                and (fk["l2_failed_tasks"] or fk["original_l2_failed_objects"])))
        d.update({"fresh_kv": fk, "fresh_kv_segments": fresh_summaries,
                  "fresh_kv_recipe": {"automatic": True, "seed": a.seed,
                                      "stream": a.stream_index, "pass_offset": a.pass_offset,
                                      "read_group_distances": [1, 2]},
                  "fresh_kv_failed": fresh_failed, "interrupted": stopped.is_set()})
    json.dump(d, open(os.path.join(outdir, "result.json"), "w"), indent=1)
    with open(os.path.join(outdir, "snapshots.jsonl"), "a") as f:
        for s in (s0, s1):
            f.write(json.dumps(s) + "\n")
    log("RESULT " + json.dumps({k: d[k] for k in
        ("host_GiB", "nand_GiB", "device_WAF", "host_write_amp", "end_to_end_amp",
         "host_MiBps", "seconds", "drained", "replay_fidelity", "keys_requested",
         "keys_granted", "reserve_wait_seconds", "reserve_timeouts", "fresh_kv_failed")
        if k in d}))
    if a.fresh_kv:
        fk = d["fresh_kv"]
        log("FRESH admitted=%d stored=%d (%.1f GiB) reads=%d l1_hits=%d l2_hits=%d misses=%d "
            "failed=%d read_failed=%d l2_failed_tasks=%d l2_dropped=%d "
            "original_l2_failed=%d reads_skipped_dropped=%d" % (
                fk["l1_admitted_objects"], fk["l2_stored_objects"],
                fk["l2_stored_payload_bytes"] / 2**30, fk["read_completed_objects"],
                fk["read_l1_hits"], fk["read_l2_hits"], fk["read_misses"],
                fk["failed_objects"], fk["read_failed_objects"], fk["l2_failed_tasks"],
                fk["l2_dropped_objects"], fk["original_l2_failed_objects"],
                fk["read_skipped_dropped"]))
    if a.fresh_kv and "rec_lookups" in d["fresh_kv"]:
        fk = d["fresh_kv"]
        log("RECREAD lookups=%d keys=%d l1_hits=%d l2_hits=%d misses=%d failed=%d seconds=%.1f" % (
            fk["rec_lookups"], fk["rec_keys"], fk["rec_l1_hits"], fk["rec_l2_hits"],
            fk["rec_misses"], fk["rec_failed"], fk["rec_seconds"]))
    print(json.dumps(d, indent=1))
    if fresh_failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
