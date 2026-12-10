#!/usr/bin/env python3
"""Resample an arm's 30 s curve to a coarser step, and line arms up for comparison.

The monitor writes one row every 30 s with CUMULATIVE host/NAND GiB since the arm started. The
per-row waf_window is noisy at that step -- the SMART and OCP counters advance in coarse units --
so this rebuilds windows from the cumulative columns instead of averaging ratios: a window's WAF
is (NAND at end - NAND at start) / (host at end - host at start), which is exact whatever the
step. Averaging per-row ratios would weight a quiet interval the same as a busy one.

Two ways to line arms up:
  --step 60        by elapsed time. Easy to read, but two arms at different speeds are in
                   different states at the same second.
  --by-host 100    by host GiB written. The fair axis for FDP vs conventional: the same bytes have
                   reached both drives, so any WAF difference is the drive's, not the clock's.

Usage:
  resample_curve.py results/e2e/FS-CONV-V6-curve.tsv   # file in -> <same dir>/FS-CONV-V6-curve-60s.tsv
  resample_curve.py some-curve.tsv -o out-60s.tsv      # explicit output file
  resample_curve.py FS-CONV-V6                         # 60 s table for one arm
  resample_curve.py FS-CONV-V6 FS-FDP-V6               # 60 s tables for both
  resample_curve.py FS-CONV-V6 FS-FDP-V6 --by-host 100 # one merged table on the host-GiB axis
Writes results/e2e/<ARM>-curve-<step>.tsv (and <A>_vs_<B>-byhost-<n>.tsv for --by-host).
"""
import argparse
import bisect
import os
import sys

E2E = os.environ.get("FDP_E2E", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results", "e2e"))


def curve_path(arm):
    """An arm name (looked up in results/e2e) or a path to a curve .tsv file."""
    if os.path.isfile(arm):
        return arm
    return os.path.join(E2E, "%s-curve.tsv" % arm)


def label(arm):
    """Short name for an arm given as a name or as a file path."""
    base = os.path.basename(arm)
    for suffix in ("-curve.tsv", ".tsv"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def load(arm):
    """Rows of (elapsed_s, free_pct, host_GiB, nand_GiB, alive) from an arm's curve file."""
    path = curve_path(arm)
    rows = []
    with open(path) as f:
        header = f.readline().rstrip("\n").split("\t")
        col = {name: i for i, name in enumerate(header)}
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) < len(header):
                continue
            try:
                free = p[col["free_pct"]]
                rows.append((float(p[col["elapsed_s"]]),
                             int(free) if free not in ("", "None") else None,
                             float(p[col["host_GiB"]]), float(p[col["nand_GiB"]]),
                             int(p[col["alive"]])))
            except (ValueError, KeyError):
                continue
    if len(rows) < 2:
        raise SystemExit("%s: fewer than two usable rows" % path)
    return rows


def by_time(rows, step):
    """One row per `step` seconds: the last sample at or before each boundary."""
    # The counters are cumulative from the arm's start (t=0, host=0, nand=0), so the first
    # window runs from there -- not from the first 30 s sample.
    out, prev = [], (0.0, 0.0, 0.0)
    t_end = rows[-1][0]
    boundary = step
    i = 0
    while boundary <= t_end + 1e-9:
        while i + 1 < len(rows) and rows[i + 1][0] <= boundary + 1e-9:
            i += 1
        t, free, h, n, alive = rows[i]
        dh, dn, dt = h - prev[1], n - prev[2], t - prev[0]
        out.append((boundary, free, h, n,
                    dn / dh if dh > 0 else float("nan"),
                    n / h if h > 0 else float("nan"),
                    dh * 1024 / dt if dt > 0 else 0.0, alive))
        prev = (t, h, n)
        boundary += step
    return out


def nand_at_host(rows, host):
    """Cumulative NAND GiB when the arm had written `host` GiB (linear between samples)."""
    hs = [r[2] for r in rows]
    j = bisect.bisect_left(hs, host)
    if j == 0:
        return rows[0][3], rows[0][1]
    if j >= len(rows):
        return None, None
    (h0, n0), (h1, n1) = (rows[j - 1][2], rows[j - 1][3]), (rows[j][2], rows[j][3])
    frac = (host - h0) / (h1 - h0) if h1 > h0 else 0.0
    return n0 + frac * (n1 - n0), rows[j][1]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("arms", nargs="+",
                    help="arm names (read from results/e2e/<ARM>-curve.tsv) or curve .tsv paths")
    ap.add_argument("-o", "--output", default="",
                    help="output file (single input only). Default: next to the input, "
                         "<name>-curve-<step>s.tsv")
    ap.add_argument("--step", type=float, default=60.0, help="seconds per row (default 60)")
    ap.add_argument("--by-host", type=float, default=0.0,
                    help="instead: GiB of host writes per row, merged across the given arms")
    a = ap.parse_args()

    data = {arm: load(arm) for arm in a.arms}

    if a.by_host > 0:
        top = min(rows[-1][2] for rows in data.values())
        name = "_vs_".join(label(x) for x in a.arms) + "-byhost-%g.tsv" % a.by_host
        path = a.output or os.path.join(os.path.dirname(curve_path(a.arms[0])), name)
        cols = ["host_GiB"]
        for arm in a.arms:
            cols += ["%s_waf_window" % label(arm), "%s_waf_cum" % label(arm),
                     "%s_free_pct" % label(arm)]
        prev = {arm: (0.0, 0.0) for arm in a.arms}
        with open(path, "w") as f:
            f.write("\t".join(cols) + "\n")
            host = a.by_host
            while host <= top + 1e-9:
                row = ["%.0f" % host]
                for arm in a.arms:
                    n, free = nand_at_host(data[arm], host)
                    ph, pn = prev[arm]
                    row += ["%.4f" % ((n - pn) / (host - ph)), "%.4f" % (n / host),
                            "" if free is None else str(free)]
                    prev[arm] = (host, n)
                f.write("\t".join(row) + "\n")
                host += a.by_host
        print("wrote %s  (host 0..%.0f GiB, common to all arms)" % (path, top))
        return 0

    if a.output and len(a.arms) > 1:
        raise SystemExit("-o/--output takes a single input; omit it for several")
    for arm, rows in data.items():
        path = a.output or os.path.join(os.path.dirname(curve_path(arm)),
                                        "%s-curve-%gs.tsv" % (label(arm), a.step))
        with open(path, "w") as f:
            f.write("elapsed_s\tfree_pct\thost_GiB\tnand_GiB\twaf_window\twaf_cum\tMiBps\talive\n")
            for t, free, h, n, ww, wc, mbps, alive in by_time(rows, a.step):
                f.write("%.0f\t%s\t%.1f\t%.1f\t%.4f\t%.4f\t%.1f\t%d\n"
                        % (t, "" if free is None else free, h, n, ww, wc, mbps, alive))
        print("wrote %s  (%d rows)" % (path, len(by_time(rows, a.step))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
