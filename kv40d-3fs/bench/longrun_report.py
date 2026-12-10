#!/usr/bin/env python3
"""Summarise one long arm: per-instance fidelity, then the arm's device counters.

A replay that L1 could not keep faithful only logs a warning inside its own process, so without
this the arm's headline WAF can be computed over a workload that never fully happened.
"""
import glob
import json
import os
import sys

E2E = os.environ.get("FDP_E2E",
                     os.path.join(os.path.dirname(os.path.dirname(
                         os.path.abspath(__file__))), "results", "e2e"))


def main():
    arm, inst = sys.argv[1], int(sys.argv[2])
    print("\n%-22s %10s %10s %9s %10s %8s" %
          ("instance", "requested", "granted", "fidelity", "host GiB", "drained"))
    req = gr = 0
    missing, bad = [], []
    for i in range(inst):
        gens = sorted(glob.glob("%s/%s-inst%d-g*/result.json" % (E2E, arm, i)))
        p = gens[-1] if gens else "%s/%s-inst%d/result.json" % (E2E, arm, i)
        if len(gens) > 1:
            print("%-22s %s" % ("inst%d" % i, "(%d generations; totals below are the last)" % len(gens)))
        if not os.path.exists(p):
            missing.append(i)
            print("%-22s %10s" % ("inst%d" % i, "(no result -- killed at the stop point)"))
            continue
        d = json.load(open(p))
        req += d.get("keys_requested", 0)
        gr += d.get("keys_granted", 0)
        f = d.get("replay_fidelity")
        if f is not None and f < 0.99:
            bad.append((i, f))
        print("%-22s %10d %10d %9s %10.1f %8s"
              % ("inst%d" % i, d.get("keys_requested", 0), d.get("keys_granted", 0),
                 ("%.4f" % f) if f is not None else "-",
                 d.get("host_GiB", 0.0), d.get("drained")))
    if req:
        print("%-22s %10d %10d %9.4f" % ("ARM TOTAL", req, gr, gr / req))
    for i, f in bad:
        print("!! instance %d replayed only %.2f%% of its trace -- its share of the arm is not "
              "the workload the trace describes" % (i, 100 * f))
    if missing:
        print("note: %d instances were still running at the stop point (killed by design); their "
              "writes are in the device counters but not in this fidelity total" % len(missing))
    s = "%s/%s-stop.json" % (E2E, arm)
    if os.path.exists(s):
        print("\nstop: %s" % json.dumps(json.load(open(s))))


if __name__ == "__main__":
    main()
