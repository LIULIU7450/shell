#!/usr/bin/env python3
"""Rebuild an APP-vs-MIX comparison from saved arm metrics, without Prometheus.

  compare_arms.py LR-APP LR-MIX [--out report.json]

Reads results/e2e/metrics/<ARM>/series.json.gz written by save_arm_metrics.py. Everything here
is derived from the frozen copies, so a comparison can be re-made months later, re-checked by
someone else, or re-plotted without the live stack.

Two rules are enforced rather than assumed, because breaking either has silently produced wrong
numbers in this project before:

* Device WAF is a RATIO OF TOTALS -- (NAND_end - NAND_start) / (host_end - host_start) -- never
  the mean of a windowed ratio. The mean-of-ratios form once read 1.8201 vs 2.0251 on a pair
  whose true endpoint deltas were 2.0065 vs 2.0168: a 10% effect invented out of nothing.
* The arms are only comparable over a SHARED free-block range. One arm reaching 7% and the other
  stopping at 20% are not comparable at their endpoints; they are comparable where both drives
  were equally full, so the WAF-vs-free-blocks curves are compared bucket by bucket.
"""
import argparse
import gzip
import json
import os
import os

E2E = os.environ.get("FDP_E2E",
                     os.path.join(os.path.dirname(os.path.dirname(
                         os.path.abspath(__file__))), "results", "e2e"))


def load(arm, device="nvme2"):
    d = "%s/metrics/%s" % (E2E, arm)
    with gzip.open("%s/series.json.gz" % d, "rt") as f:
        series = json.load(f)
    meta = json.load(open("%s/meta.json" % d))

    def pick(metric):
        for s in series.get(metric, []):
            if s["metric"].get("device") == device:
                return [(float(t), float(v)) for t, v in s["values"] if v not in ("NaN", "+Inf")]
        return []
    return meta, {m: pick(m) for m in
                  ("fdp_host_bytes_total", "fdp_nand_bytes_total",
                   "fdp_free_blocks_percent", "fdp_host_write_mibps")}


def totals(s):
    h, n = s["fdp_host_bytes_total"], s["fdp_nand_bytes_total"]
    if len(h) < 2 or len(n) < 2:
        return None
    dh, dn = h[-1][1] - h[0][1], n[-1][1] - n[0][1]
    return dh, dn, (dn / dh if dh > 0 else float("nan"))


def curve(s, lo=0, hi=100, width=5):
    """WAF within each free-block bucket: ratio of totals inside the bucket, not a mean."""
    free = dict(s["fdp_free_blocks_percent"])
    h = dict(s["fdp_host_bytes_total"])
    n = dict(s["fdp_nand_bytes_total"])
    ts = sorted(t for t in free if t in h and t in n)
    buckets = {}
    for a, b in zip(ts, ts[1:]):
        f = free[a]
        if not (lo <= f <= hi):
            continue
        k = int(f // width) * width
        dh, dn = h[b] - h[a], n[b] - n[a]
        if dh <= 0:
            continue
        e = buckets.setdefault(k, [0.0, 0.0])
        e[0] += dh
        e[1] += dn
    return {k: (v[1] / v[0]) for k, v in sorted(buckets.items()) if v[0] > 0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("arm_a")
    ap.add_argument("arm_b")
    ap.add_argument("--device", default="nvme2")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    out = {}
    for arm in (a.arm_a, a.arm_b):
        if not os.path.exists("%s/metrics/%s/series.json.gz" % (E2E, arm)):
            raise SystemExit("no saved metrics for %s -- run save_arm_metrics.py %s" % (arm, arm))
        meta, s = load(arm, a.device)
        t = totals(s)
        fr = [v for _, v in s["fdp_free_blocks_percent"]]
        out[arm] = {"hours": meta["hours"],
                    "host_GiB": t[0] / 2**30 if t else None,
                    "nand_GiB": t[1] / 2**30 if t else None,
                    "device_WAF": t[2] if t else None,
                    "free_start": max(fr) if fr else None,
                    "free_end": min(fr) if fr else None,
                    "curve": curve(s)}

    A, B = out[a.arm_a], out[a.arm_b]
    print("%-10s %8s %11s %11s %10s %14s" %
          ("arm", "hours", "host GiB", "nand GiB", "WAF", "free % range"))
    for arm in (a.arm_a, a.arm_b):
        r = out[arm]
        print("%-10s %8.2f %11.1f %11.1f %10.4f   %3s -> %-3s"
              % (arm, r["hours"], r["host_GiB"] or 0, r["nand_GiB"] or 0,
                 r["device_WAF"] or float("nan"), r["free_start"], r["free_end"]))

    if A["device_WAF"] and B["device_WAF"]:
        d = (B["device_WAF"] - A["device_WAF"]) / B["device_WAF"] * 100.0
        print("\nwhole-run WAF: %s %.4f vs %s %.4f  -> %+.1f%%"
              % (a.arm_a, A["device_WAF"], a.arm_b, B["device_WAF"], d))

    shared = sorted(set(A["curve"]) & set(B["curve"]), reverse=True)
    if shared:
        print("\nWAF by free-block bucket (only where BOTH arms have data):")
        print("  %-14s %12s %12s %10s" % ("free blocks %", a.arm_a, a.arm_b, "delta %"))
        for k in shared:
            x, y = A["curve"][k], B["curve"][k]
            print("  %-14s %12.4f %12.4f %9.1f%%"
                  % ("%d-%d" % (k, k + 5), x, y, (y - x) / y * 100.0 if y else float("nan")))
    else:
        print("\nno shared free-block range: the arms did not reach comparable fill levels, so "
              "their endpoint WAFs are not comparable.")

    if a.out:
        json.dump(out, open(a.out, "w"), indent=1)
        print("\nwrote %s" % a.out)


if __name__ == "__main__":
    main()
