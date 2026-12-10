#!/usr/bin/env python3
"""Freeze one arm's Grafana/Prometheus data to disk so a comparison can be re-made later.

Prometheus keeps 30 days and the exporter's arm label is reused by the next run, so an arm's
series are only unambiguously recoverable while they are fresh. This writes a self-contained
copy -- raw series, a flat CSV, the dashboards that rendered them, and the counter snapshots --
under results/e2e/metrics/<ARM>/, which is on a different physical device from the drives under
test.

  save_arm_metrics.py <ARM> [--start EPOCH] [--end EPOCH] [--step 5s] [--snapshot]

Window defaults to the arm's own results/e2e/<ARM>-pre.json / -post.json timestamps, so the saved
range is exactly the measured arm and nothing else. --snapshot additionally asks Prometheus for a
TSDB snapshot (admin API), which preserves full native resolution.
"""
import argparse
import gzip
import json
import os
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

PROM = os.environ.get("PROM_URL", "http://127.0.0.1:9090")
# Prometheus is local: ignore any http_proxy/https_proxy the shell exports.
_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
E2E = os.environ.get("FDP_E2E",
                     os.path.join(os.path.dirname(os.path.dirname(
                         os.path.abspath(__file__))), "results", "e2e"))
# Dashboards: an explicit FDP_DASHBOARDS, else the monitoring stack shipped next to workloads/
# (fdp_grafana/, see its monitor.sh), else the original lab path.
_HERE = os.path.dirname(os.path.abspath(__file__))
DASH = os.environ.get("FDP_DASHBOARDS") or next(
    (d for d in (os.path.join(os.environ.get("FDP_MONITOR_ROOT", ""), "provisioning", "dashboards"),
                 os.path.join(_HERE, "..", "..", "fdp_grafana", "provisioning", "dashboards"),
                 "/opt/prior/fdp_grafana/provisioning/dashboards") if os.path.isdir(d)),
    "")
# Prometheus refuses a range query of more than 11,000 points per series.
MAX_POINTS = 10000


def q(path, params):
    url = "%s%s?%s" % (PROM, path, urllib.parse.urlencode(params))
    with _OPEN(url, timeout=120) as r:
        return json.load(r)


def window(arm, start, end):
    """Prefer the arm's own counter snapshots; they bound exactly what was measured."""
    def stamp(tag):
        p = "%s/%s-%s.json" % (E2E, arm, tag)
        if not os.path.exists(p):
            return None
        d = json.load(open(p))
        for k in ("t_wall", "t", "time", "timestamp", "wall", "ts"):
            if k in d:
                try:
                    return float(d[k])
                except (TypeError, ValueError):
                    pass
        return os.path.getmtime(p)
    if start is None:
        start = stamp("pre")
    if end is None:
        end = stamp("post") or time.time()
    if start is None:
        raise SystemExit("no %s-pre.json and no --start: refusing to guess the window" % arm)
    start, end = float(start), float(end)
    # A restarted arm can leave a -pre.json newer than its -post.json, which makes start > end and
    # Prometheus answers 400. Fall back to "up to now" rather than failing the save outright --
    # losing the series is worse than saving a slightly wide window.
    if end <= start:
        end = time.time()
    return start, end


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("arm")
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--step", default="5s")
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--outdir", default=None)
    a = ap.parse_args()

    start, end = window(a.arm, a.start, a.end)
    out = a.outdir or "%s/metrics/%s" % (E2E, a.arm)
    os.makedirs(out, exist_ok=True)

    names = [n for n in q("/api/v1/label/__name__/values", {})["data"] if n.startswith("fdp_")]
    print("arm %s: %s .. %s (%.2f h), %d metrics, step %s"
          % (a.arm, time.strftime("%H:%M:%S", time.localtime(start)),
             time.strftime("%H:%M:%S", time.localtime(end)), (end - start) / 3600,
             len(names), a.step))

    # Long arms exceed Prometheus's per-query point limit, so query in chunks and stitch the
    # series back together by label set.
    step_s = float(a.step[:-1]) * {"s": 1, "m": 60, "h": 3600}[a.step[-1]] \
        if a.step[-1] in "smh" else float(a.step)
    chunk = step_s * MAX_POINTS
    series, npoints = {}, 0
    for n in names:
        merged = {}
        t = start
        while t < end:
            t1 = min(end, t + chunk)
            r = q("/api/v1/query_range",
                  {"query": n, "start": "%.3f" % t, "end": "%.3f" % t1, "step": a.step})
            for s in r.get("data", {}).get("result", []):
                k = json.dumps(s["metric"], sort_keys=True)
                vals = merged.setdefault(k, {"metric": s["metric"], "values": []})["values"]
                vals.extend(v for v in s["values"] if not vals or v[0] > vals[-1][0])
            t = t1 + step_s
        res = list(merged.values())
        if res:
            series[n] = res
            npoints += sum(len(s["values"]) for s in res)
    with gzip.open("%s/series.json.gz" % out, "wt") as f:
        json.dump(series, f)

    # Flat long-format CSV: metric,device,arm,timestamp,value -- trivially re-loadable.
    with gzip.open("%s/series.csv.gz" % out, "wt") as f:
        f.write("metric,device,arm,ts,value\n")
        for n, res in series.items():
            for s in res:
                dev = s["metric"].get("device", "")
                arm = s["metric"].get("arm", "")
                for ts, v in s["values"]:
                    f.write("%s,%s,%s,%s,%s\n" % (n, dev, arm, ts, v))

    os.makedirs("%s/dashboards" % out, exist_ok=True)
    for d in (os.listdir(DASH) if DASH else []):
        if d.endswith(".json"):
            shutil.copy2(os.path.join(DASH, d), "%s/dashboards/%s" % (out, d))
    for tag in ("pre", "post", "curve.tsv", "stop.json", "fdpstatus-pre.txt", "fdpstatus-post.txt"):
        for cand in ("%s/%s-%s.json" % (E2E, a.arm, tag), "%s/%s-%s" % (E2E, a.arm, tag)):
            if os.path.exists(cand):
                shutil.copy2(cand, "%s/%s" % (out, os.path.basename(cand)))
                break

    snap = None
    if a.snapshot:
        try:
            req = urllib.request.Request("%s/api/v1/admin/tsdb/snapshot" % PROM, method="POST")
            with _OPEN(req, timeout=300) as r:
                snap = json.load(r)["data"]["name"]
            print("  tsdb snapshot: %s" % snap)
        except Exception as e:
            print("  tsdb snapshot failed (%s: %s) -- the series/CSV copies are unaffected"
                  % (type(e).__name__, e))

    meta = {"arm": a.arm, "start": start, "end": end, "hours": (end - start) / 3600,
            "step": a.step, "metrics": sorted(series), "points": npoints,
            "tsdb_snapshot": snap, "saved_at": time.time()}
    json.dump(meta, open("%s/meta.json" % out, "w"), indent=1)
    sz = sum(os.path.getsize(os.path.join(dp, f))
             for dp, _, fs in os.walk(out) for f in fs)
    print("  wrote %s (%d metrics, %d points, %.1f MiB)" % (out, len(series), npoints, sz / 2**20))


if __name__ == "__main__":
    main()
