#!/usr/bin/env python3
"""kv40d MP-mode replay: ONE LMCache StorageManager (one L1, one fs L2 adapter) fed by one
request thread per model, like several vLLM engines in front of one LMCache MP server.

    kv40d_mp_replay.py --traces <dir with *.lct + convert.json> --base-dir <mounted fs dir>
        --ctrl /dev/nvmeX --name RUN [--l1-gib 800] [--region-frac 0.95] [--stop-host-gib N]
        [--fdp-streams N --fdp-start S] [--window-s 60] [--outdir results/mp]

- L2: one fs adapter over the whole filesystem. Eviction IsolatedLRU with one quota per model salt,
  equal (default) or proportional to the model's write volume (--quota volume) (upstream QuotaManager); salts come from the converter (--salt-per-model):
  "b0_<i>:<model>", which the fs adapter maps to stream start+i when FDP is on.
- Recorded lookups replay as reads (bench/recorded_reads.py through fresh_kv.make_dispatcher);
  no synthetic objects are added.
- Ordering: the threads share a virtual clock; no model runs more than --window-s seconds of
  trace time ahead of the slowest one, so production interleaving is kept at full speed.
- --ctrl none: run without drive counters (Lustre client); the OSS records the curve.
- Per-model series (2026-12-07): <outdir>/<name>-models.tsv every --period: per model the keys
  requested / granted / skipped as resident so far, its L2 bytes (adapter usage by cache salt) and
  its trace position, so write share and quota occupancy over time are measured, not simulated.
- Object lifetimes: set LMCACHE_LIFETIME_LOG_DIR (run_mp40.sh does) and the fs adapter logs every
  store (S), L2 load (A) and delete (D) with wall time, file name (carries the salt) and bytes.
- Stops on touch <outdir>/<name>/STOP (graceful: drain + result.json), or at --stop-host-gib host writes measured on the drive (OCP/SMART via bench/waf.py).
Needs PYTHONPATH=<lmcache> and the harness bench/ dir on sys.path (--bench).
"""
import argparse, glob, json, os, sys, threading, time

ap = argparse.ArgumentParser()
ap.add_argument("--traces", required=True)
ap.add_argument("--bench", required=True, help="harness bench/ directory (fresh_kv, waf, ...)")
ap.add_argument("--base-dir", required=True)
ap.add_argument("--ctrl", required=True, help="NVMe controller of the drive under test; 'none' when the drive is on another host (Lustre client): no counters here, the OSS samples them")
ap.add_argument("--name", required=True)
ap.add_argument("--outdir", default="results/mp")
ap.add_argument("--l1-gib", type=float, default=800.0)
ap.add_argument("--region-frac", type=float, default=0.95)
ap.add_argument("--region-gib", type=float, default=0.0,
                help=">0: L2 region size in GiB, instead of --region-frac x the file system's size. "
                     "Needed on a shared file system (3FS): statvfs reports the whole cluster.")
ap.add_argument("--odirect", choices=("on", "off"), default="on",
                help="O_DIRECT in the fs adapter (off for a FUSE mount that refuses it)")
ap.add_argument("--l2-watermark", type=float, default=0.97)
ap.add_argument("--l2-ratio", type=float, default=0.03)
ap.add_argument("--stop-host-gib", type=float, default=0.0)
ap.add_argument("--fdp-streams", type=int, default=0, help="0 = conventional (no directive)")
ap.add_argument("--fdp-start", type=int, default=1)
ap.add_argument("--window-s", type=float, default=60.0)
ap.add_argument("--quota", choices=("equal", "volume"), default="equal",
                help="per-salt L2 quota: equal shares, or shares proportional to each model's new_GiB in "
                     "convert.json (the paper planner's rule: regions in proportion to write volume)")
ap.add_argument("--reserve-retry-secs", type=float, default=600.0)
ap.add_argument("--io-workers", type=int, default=0, help=">0: replace the adapter's 32-thread pool")
ap.add_argument("--period", type=float, default=30.0)
a = ap.parse_args()
sys.path.insert(0, a.bench)

import waf  # noqa: E402
from fresh_kv import FreshStats, make_dispatcher  # noqa: E402
from run_e2e_replay import start_watchdog, drain  # noqa: E402
from lmcache.v1.distributed.config import parse_args as parse_sm_args  # noqa: E402
from lmcache.cli.commands.trace._driver import StorageReplayDriver  # noqa: E402
from lmcache.cli.commands.trace._dispatch import ReplayContext  # noqa: E402
from lmcache.v1.mp_observability.trace.reader import TraceReader  # noqa: E402
from lmcache.v1.mp_observability.trace import codecs  # noqa: E402

out = os.path.join(a.outdir, a.name)
os.makedirs(out, exist_ok=True)
logf = open(os.path.join(out, "run.log"), "a", buffering=1)


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True); logf.write(line + "\n")


meta = json.load(open(os.path.join(a.traces, "convert.json")))
models = [(nm, t["cache_salt"]) for nm, t in meta["traces"].items()]
if not all(s for _, s in models):
    raise SystemExit("traces carry no cache_salt: convert with --salt-per-model")
st = os.statvfs(a.base_dir)
fs_bytes = st.f_blocks * st.f_frsize
region = int(a.region_gib * 2**30) if a.region_gib > 0 else int(fs_bytes * a.region_frac)
if region > st.f_bavail * st.f_frsize:
    raise SystemExit("L2 region %.1f GiB exceeds the free space of %s (%.1f GiB)"
                     % (region / 2**30, a.base_dir, st.f_bavail * st.f_frsize / 2**30))
if a.quota == "volume":
    vol = {s: meta["traces"][nm]["new_GiB"] for nm, s in models}
    tot = sum(vol.values())
    quotas = {s: int(region * v / tot) for s, v in vol.items()}
else:
    quotas = {s: region // len(models) for _, s in models}
quota = min(quotas.values())
adapter = {"type": "fs", "base_path": a.base_dir, "use_odirect": a.odirect == "on",
           "max_capacity_gb": round(region / 2**30, 3),
           "eviction": {"eviction_policy": "IsolatedLRU", "trigger_watermark": a.l2_watermark,
                        "eviction_ratio": a.l2_ratio},
           "use_fdp": a.fdp_streams > 0, "fdp_stream_number": max(1, a.fdp_streams),
           "start_fdp_stream_id": a.fdp_start, "fdp_hint_source": "cache_salt"}
sm_config = parse_sm_args(["--l1-size-gb", str(a.l1_gib), "--eviction-policy", "LRU",
                           "--eviction-trigger-watermark", "0.5", "--eviction-ratio", "0.4",
                           "--l2-store-policy", "default", "--l2-adapter", json.dumps(adapter)])
log("MP replay %s: %d models, L1 %.0f GiB, L2 region %.1f GiB (%.0f%% of %.1f GiB), "
    "%s quota (min %.1f GiB/model), fdp_streams=%d start=%d, odirect=%s"
    % (a.name, len(models), a.l1_gib, region / 2**30, 100 * a.region_frac, fs_bytes / 2**30,
       a.quota, quota / 2**30, a.fdp_streams, a.fdp_start, a.odirect))
log("adapter: %s" % json.dumps(adapter))

stop = threading.Event()
fresh = FreshStats(stop, read_timeout=a.reserve_retry_secs)
first = os.path.join(a.traces, "traces", models[0][0] + ".lct")
driver = StorageReplayDriver(sm_config, first, dispatcher=make_dispatcher(fresh),
                             reserve_retry_seconds=a.reserve_retry_secs, fdp_hint_mode="none")
sm = driver.storage_manager
sm.register_l2_listener(fresh)
fresh.protect_pending_from_eviction(sm)
for _, salt in models:
    sm.quota_manager.set_quota(salt, quotas[salt])
log("quotas (%s): %s" % (a.quota, {s: round(quotas[s] / 2**30, 1) for _, s in models}))
if a.io_workers > 0:
    from concurrent.futures import ThreadPoolExecutor
    for ad in (getattr(sm, "_l2_adapters", None) or {}).values():
        loop = getattr(ad, "_loop", None)
        if loop is not None:
            loop.call_soon_threadsafe(loop.set_default_executor, ThreadPoolExecutor(a.io_workers))
            log("io workers -> %d on %s" % (a.io_workers, type(ad).__name__))
start_watchdog(sm, log, outdir=out)
dispatcher = driver._dispatcher

# ---- shared virtual clock ----
cond = threading.Condition()
cur = {}


def pace(name, t):
    with cond:
        cur[name] = t
        cond.notify_all()
        while not stop.is_set() and t > min(cur.values()) + a.window_s:
            cond.wait(1.0)


def leave(name):
    with cond:
        cur.pop(name, None)
        cond.notify_all()


ctxs, errors = {}, {}


def feeder(name):
    r = TraceReader(os.path.join(a.traces, "traces", name + ".lct"))
    ctx = ReplayContext(sm=sm)
    ctx.reserve_retry_seconds = a.reserve_retry_secs
    ctx.fdp_hint_mode = "none"
    ctxs[name] = ctx
    n = 0
    try:
        for rec in r.records():
            if stop.is_set():
                break
            pace(name, rec.t_mono)
            args = codecs.decode_args(rec.args)
            dispatcher.dispatch(rec.qualname, ctx, args)
            n += 1
    except Exception as e:  # the dispatcher's checked() already set stop
        errors[name] = repr(e)
        log("!! %s stopped after %d records: %r" % (name, n, e))
        stop.set()
    finally:
        leave(name)
        r.close()
        log("%s: %d records replayed" % (name, n))


LOCAL = a.ctrl != "none"
if not LOCAL and a.stop_host_gib:
    raise SystemExit("--stop-host-gib needs a local --ctrl")


def snap(tag):
    return waf.snapshot(a.ctrl, tag) if LOCAL else {}


def wdelta(x, y):
    return waf.delta(x, y) if LOCAL else {}


s0 = snap("pre")
threads = [threading.Thread(target=feeder, args=(nm,), name="feed-" + nm, daemon=True)
           for nm, _ in models]
t0 = time.monotonic()
log("t0 epoch %.3f (curve elapsed_s 0)" % time.time())
for t in threads:
    t.start()

curve = open(os.path.join(a.outdir, a.name + "-curve.tsv"), "w", buffering=1)
mser = open(os.path.join(a.outdir, a.name + "-models.tsv"), "w", buffering=1)
mser.write("elapsed_s\tepoch_s\tmodel\tsalt\tkeys_requested\tkeys_granted\tkeys_skipped_resident\t"
           "l2_bytes\tquota_bytes\ttrace_t_h\n")
salt_of = dict(models)
log("lifetime log: %s" % (os.environ.get("LMCACHE_LIFETIME_LOG_DIR") or "OFF (LMCACHE_LIFETIME_LOG_DIR unset)"))


def model_rows(el):
    try:
        use = sm.get_usage_bytes_by_cache_salt()
    except Exception as e:  # never let the series stop the run
        use = {}
        log("!! usage by salt failed: %r" % e)
    with cond:
        pos = dict(cur)
    now = time.time()
    for nm, salt in models:
        c = ctxs.get(nm)
        mser.write("%d\t%.0f\t%s\t%s\t%d\t%d\t%d\t%d\t%d\t%.3f\n" % (
            el, now, nm, salt, getattr(c, "keys_requested", 0), getattr(c, "keys_granted", 0),
            getattr(c, "keys_skipped_resident", 0), use.get(salt, 0), quotas[salt],
            pos[nm] / 3600 if nm in pos else -1))
curve.write("elapsed_s\tfree_pct\thost_GiB\tnand_GiB\twaf_window\twaf_cum\tMiBps\talive\ttrace_t_min_h\n")
prev = s0
reason = "done"
while any(t.is_alive() for t in threads):
    stop.wait(a.period)
    s = snap("tick")
    dc, dw = wdelta(s0, s), wdelta(prev, s)
    prev = s
    with cond:
        tmin = min(cur.values()) / 3600 if cur else -1
    curve.write("%d\t%s\t%.1f\t%.1f\t%s\t%s\t%s\t%d\t%.2f\n" % (
        time.monotonic() - t0, dc.get("percent_free_blocks"), dc.get("host_GiB") or 0,
        dc.get("nand_GiB") or 0, dw.get("device_WAF"), dc.get("device_WAF"),
        dw.get("host_MiBps"), sum(t.is_alive() for t in threads), tmin))
    model_rows(time.monotonic() - t0)
    if a.stop_host_gib and (dc.get("host_GiB") or 0) >= a.stop_host_gib:
        reason = "volume"; stop.set()
        log("host writes reached %.1f GiB: stopping" % dc["host_GiB"])
        break
    if os.path.exists(os.path.join(out, "STOP")):
        reason = "manual"; stop.set()
        log("STOP file found: stopping")
        break
    if stop.is_set():
        reason = "error" if errors else "stopped"
for t in threads:
    t.join(timeout=a.reserve_retry_secs + 60)
fresh.cleanup_reads(sm, 600)
model_rows(time.monotonic() - t0)
ok, t_drain = drain(sm, 3600, 5, log, fresh)
s1 = snap("post")
d = wdelta(s0, s1)
res = dict(name=a.name, stop_reason=reason, errors=errors, drained=ok,
           seconds=round(time.monotonic() - t0, 1), host_GiB=d.get("host_GiB"),
           nand_GiB=d.get("nand_GiB"), device_WAF=d.get("device_WAF"),
           per_model={nm: dict(keys_requested=c.keys_requested, keys_granted=c.keys_granted,
                               reserve_waits=c.reserve_waits,
                               reserve_wait_seconds=round(c.reserve_wait_seconds, 1),
                               reserve_timeouts=c.reserve_timeouts,
                               keys_skipped_resident=c.keys_skipped_resident)
                      for nm, c in ctxs.items()},
           recorded_reads={k: v for k, v in fresh.values.items() if k.startswith("rec_")},
           store={k: v for k, v in fresh.values.items() if k.startswith("original_")})
json.dump(res, open(os.path.join(a.outdir, a.name + "-result.json"), "w"), indent=1)
log("RESULT " + json.dumps({k: res[k] for k in ("stop_reason", "host_GiB", "nand_GiB",
                                                "device_WAF", "seconds", "drained")}))
log("RECREAD %s" % json.dumps(res["recorded_reads"]))
driver.close()
