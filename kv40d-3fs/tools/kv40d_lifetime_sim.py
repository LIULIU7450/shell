#!/usr/bin/env python3
"""Offline per-model object-lifetime simulation of the kv40d MP replay (MP40_* arms).

The MP40 arms do not log object lifetimes (LMCACHE_LIFETIME_LOG_DIR was not set), so this script
replays the same converted traces through a model of the cache instead of the drive:

  * all models' records merged in trace time (rec.t_mono), as the replay's shared virtual clock does;
  * one object per chunk key, every object the same size (default 36 MiB = 256 tokens x 144 KiB);
  * L1: one global LRU of --l1-gib; when it reaches --l1-watermark of that, the oldest --l1-ratio of
    its keys are dropped (the replay's StorageManager: watermark 0.5, ratio 0.4);
  * submit_prefetch_task: prefix lookup, stops at the first key found in neither tier; L1 hits touch
    L1; keys found only in L2 are loaded into L1 and touch their model's L2 LRU (IsolatedLRU);
  * finish_write: keys already in L1 are not granted (reserve_write mode 'new') and are only touched;
    granted keys go to L1 and, if not yet in L2, are stored in L2 (write-through; the fs adapter
    skips keys it holds);
  * L2 eviction per model (QuotaManager + IsolatedLRU, upstream eviction_controller): when a model's
    bytes reach --watermark x its quota, the oldest --ratio of that model's LRU list is deleted.

Lifetime of an L2 object = its L2 store -> its L2 deletion, in trace seconds and in host GiB the
cache stored to L2 meanwhile (all models; the drive-side clock). Objects still in L2 at the end are
counted as censored. Only objects stored after their model's first eviction are counted, as in
osdi_fdp_paper/source-data/workload/lifetime/lifetime_core.py.

This is a model, not a measurement: eviction runs after every
store instead of on a timer, and replay pacing between models is ignored. Validate it against the
arm's own counters (per-model stored bytes, L2 hit counts) before using its output.

usage:
  kv40d_lifetime_sim.py --traces <dir with convert.json and traces/> --out <dir>
                        [--quota volume|equal] [--region-gib 13588.8] [--l1-gib 800]
                        [--watermark 0.97] [--ratio 0.03] [--object-mib 36] [--max-trace-hours H]
Needs PYTHONPATH pointing at an LMCache tree with mp_observability.trace (e.g. /home/cdk/lmcache).
Outputs in --out: lifetime_cdf.csv (per model, CDF at log-spaced seconds and host-GiB points),
lifetime_summary.csv (per model: stored, evicted, completed, censored, p10/p50/p90 in s and GiB),
sim_counters.json (per model: lookups, L1/L2 hits, stores, duplicates, evictions; for validation).
"""
import argparse, bisect, collections, heapq, json, math, os, sys, time

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--traces", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--quota", choices=("volume", "equal"), default="volume")
ap.add_argument("--region-gib", type=float, default=13588.8, help="L2 region (MP40_XFS_*_vq: 13588.8)")
ap.add_argument("--l1-gib", type=float, default=800.0)
ap.add_argument("--l1-watermark", type=float, default=0.5, help="L1 LRU eviction trigger (replay: 0.5)")
ap.add_argument("--l1-ratio", type=float, default=0.4, help="share of L1 keys evicted per trigger (replay: 0.4)")
ap.add_argument("--watermark", type=float, default=0.97)
ap.add_argument("--ratio", type=float, default=0.03)
ap.add_argument("--object-mib", type=float, default=36.0)
ap.add_argument("--max-trace-hours", type=float, default=0.0, help="stop after this much trace time (0 = all)")
ap.add_argument("--progress-s", type=float, default=60.0)
ap.add_argument("--dump", action="store_true", help="also write objects.npz: per L2 object salt index, store time/GiB, lifetime GiB/s (-1 = censored)")
a = ap.parse_args()

from lmcache.v1.mp_observability.trace.reader import TraceReader  # noqa: E402
from lmcache.v1.mp_observability.trace import codecs  # noqa: E402

GiB = 2**30
OBJ = a.object_mib * 2**20
meta = json.load(open(os.path.join(a.traces, "convert.json")))
models = [(nm, t["cache_salt"]) for nm, t in meta["traces"].items()]
if not all(s for _, s in models):
    raise SystemExit("traces carry no cache_salt")
region = a.region_gib * GiB
if a.quota == "volume":
    vol = {s: meta["traces"][nm]["new_GiB"] for nm, s in models}
    tot = sum(vol.values())
    quota = {s: region * v / tot for s, v in vol.items()}
else:
    quota = {s: region / len(models) for _, s in models}
limit_obj = {s: a.watermark * quota[s] / OBJ for s in quota}      # trigger, in objects
l1_cap = int(a.l1_gib * GiB / OBJ)
l1_trig = max(1, int(a.l1_watermark * l1_cap))

l1 = collections.OrderedDict()                     # key -> None, global LRU
l2 = {s: collections.OrderedDict() for s in quota}  # per salt: key -> (t_store, gib_store)
evicted_once = {s: False for s in quota}
eligible = {s: set() for s in quota}               # keys stored after the salt's first eviction
life_s = {s: [] for s in quota}
life_g = {s: [] for s in quota}
cnt = {s: collections.Counter() for s in quota}
stored_obj = 0                                     # global L2 stores (drive clock, in objects)
sidx = {s: i for i, s in enumerate(quota)}
import array
ob_salt, ob_t, ob_g = array.array("B"), array.array("d"), array.array("d")
ob_life_g, ob_life_s, ob_elig = array.array("d"), array.array("d"), array.array("B")


def key_of(k):
    return (k.cache_salt, bytes(k.chunk_hash))


def l1_put(k):
    if k in l1:
        l1.move_to_end(k)
        return
    l1[k] = None
    if len(l1) >= l1_trig:                          # replay: --eviction-trigger-watermark 0.5,
        for _ in range(max(1, int(len(l1) * a.l1_ratio))):   # --eviction-ratio 0.4 (global LRU)
            l1.popitem(last=False)


def l2_evict(s, t):
    lst = l2[s]
    n = max(1, int(len(lst) * a.ratio))
    gnow = stored_obj * OBJ / GiB
    for _ in range(n):
        k, (ts, gs, oi) = lst.popitem(last=False)
        cnt[s]["evicted"] += 1
        if a.dump:
            ob_life_g[oi] = gnow - gs
            ob_life_s[oi] = t - ts
        if k in eligible[s]:
            eligible[s].discard(k)
            life_s[s].append(t - ts)
            life_g[s].append(gnow - gs)
    evicted_once[s] = True


def on_prefetch(s, keys, t):
    cnt[s]["lookups"] += 1
    for k in keys:
        cnt[s]["keys"] += 1
        if k in l1:
            l1.move_to_end(k)
            cnt[s]["l1_hits"] += 1
        elif k in l2[s]:
            l2[s].move_to_end(k)
            l1_put(k)
            cnt[s]["l2_hits"] += 1
        else:
            cnt[s]["misses"] += 1
            break                                  # prefix trim: the rest is not served


def on_finish(s, keys, t):
    global stored_obj
    for k in reversed(keys):                       # IsolatedLRU inserts in reverse
        lst = l2[s]
        if k in l1:                                # reserve_write grants only keys absent from L1
            l1.move_to_end(k)
            cnt[s]["in_l1"] += 1
            continue
        l1_put(k)
        if k in lst:                               # the fs adapter skips keys it already holds
            cnt[s]["dup"] += 1
            continue
        lst[k] = (t, stored_obj * OBJ / GiB, len(ob_salt))
        if a.dump:
            ob_salt.append(sidx[s]); ob_t.append(t - t0); ob_g.append(stored_obj * OBJ / GiB)
            ob_life_g.append(-1.0); ob_life_s.append(-1.0); ob_elig.append(1 if evicted_once[s] else 0)
        else:
            ob_salt.append(0)
        stored_obj += 1
        cnt[s]["stored"] += 1
        if evicted_once[s]:
            eligible[s].add(k)
        if len(lst) >= limit_obj[s]:
            l2_evict(s, t)


readers = {}
heap = []
for nm, s in models:
    path = os.path.join(a.traces, "traces", nm + ".lct")
    if not os.path.exists(path):
        print("missing trace, skipped:", path, file=sys.stderr)
        continue
    it = TraceReader(path).records()
    readers[nm] = (s, it)
    rec = next(it, None)
    if rec is not None:
        heapq.heappush(heap, (rec.t_mono, nm, rec))

t0 = heap[0][0] if heap else 0.0
wall0 = last = time.time()
nrec = 0
while heap:
    t, nm, rec = heapq.heappop(heap)
    if a.max_trace_hours and t - t0 > a.max_trace_hours * 3600:
        break
    s, it = readers[nm]
    q = rec.qualname.rsplit(".", 1)[-1]
    if q in ("submit_prefetch_task", "finish_write"):
        keys = [key_of(k) for k in codecs.decode_args(rec.args)["keys"]]
        (on_prefetch if q == "submit_prefetch_task" else on_finish)(s, keys, t)
    nrec += 1
    nxt = next(it, None)
    if nxt is not None:
        heapq.heappush(heap, (nxt.t_mono, nm, nxt))
    if time.time() - last > a.progress_s:
        last = time.time()
        print("[%6.0f s] trace %.1f h, %d records, L2 stored %.0f GiB" % (
            last - wall0, (t - t0) / 3600, nrec, stored_obj * OBJ / GiB), flush=True)
t_end = t

os.makedirs(a.out, exist_ok=True)
pts_s = [10 ** (e / 10) for e in range(0, 71)]      # 1 s .. 1e7 s
pts_g = [10 ** (e / 10) for e in range(-20, 61)]    # 0.01 .. 1e6 GiB


def pct(v, p):
    return v[min(len(v) - 1, int(p / 100 * len(v)))] if v else float("nan")


with open(os.path.join(a.out, "lifetime_cdf.csv"), "w") as f:
    f.write("salt,unit,x,cdf\n")
    for s in quota:
        for unit, v, pts in (("s", sorted(life_s[s]), pts_s), ("GiB", sorted(life_g[s]), pts_g)):
            if not v:
                continue
            for x in pts:
                f.write("%s,%s,%.6g,%.6f\n" % (s, unit, x, bisect.bisect_right(v, x) / len(v)))
with open(os.path.join(a.out, "lifetime_summary.csv"), "w") as f:
    f.write("salt,quota_GiB,stored_GiB,evicted,completed,censored,p10_s,p50_s,p90_s,p10_GiB,p50_GiB,p90_GiB\n")
    for s in quota:
        vs, vg = sorted(life_s[s]), sorted(life_g[s])
        f.write("%s,%.1f,%.1f,%d,%d,%d,%.1f,%.1f,%.1f,%.2f,%.2f,%.2f\n" % (
            s, quota[s] / GiB, cnt[s]["stored"] * OBJ / GiB, cnt[s]["evicted"], len(vs), len(eligible[s]),
            pct(vs, 10), pct(vs, 50), pct(vs, 90), pct(vg, 10), pct(vg, 50), pct(vg, 90)))
json.dump(dict(args=vars(a), trace_hours=(t_end - t0) / 3600, records=nrec,
               l2_stored_GiB=stored_obj * OBJ / GiB,
               per_salt={s: dict(cnt[s], quota_GiB=quota[s] / GiB) for s in quota}),
          open(os.path.join(a.out, "sim_counters.json"), "w"), indent=1)
if a.dump:
    import numpy as np
    np.savez_compressed(os.path.join(a.out, "objects.npz"), salts=np.array(list(quota)),
        salt=np.frombuffer(ob_salt, np.uint8), t_store_s=np.frombuffer(ob_t), g_store=np.frombuffer(ob_g),
        life_g=np.frombuffer(ob_life_g), life_s=np.frombuffer(ob_life_s), eligible=np.frombuffer(ob_elig, np.uint8))
print("done: %.1f trace h, %d records, L2 stored %.0f GiB -> %s" % (
    (t_end - t0) / 3600, nrec, stored_obj * OBJ / GiB, a.out))
