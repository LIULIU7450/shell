#!/usr/bin/env python3
"""Sample the drive while a long arm runs; stop the arm when it reaches the target band.

Writes the whole free-block / WAF trajectory to a TSV so the curve is a measurement and not a
screenshot. Stops on any of three conditions, and says WHICH, because they mean different things:

  volume   the arm wrote TARGET_HOST_GIB of host bytes. This is the VOLUME-MATCHED stop: two
           arms compared at the same free-block level have written different amounts, so the
           only way to ask "what does the same workload cost on each path" is to hold bytes
           constant and compare what the drive did with them. Takes priority over `target`.
  target   percent_free_blocks reached the target -- the run did what it was for
  plateau  free blocks stopped falling for PLATEAU_MIN minutes while writes continue. The
           regions cannot drive the drive any lower; the arm is in steady state and further
           writing only costs wall-clock. This is a legitimate end, not a failure.
  done     every instance exited before either of the above -- the pass finished, which means
           the regions were too small to fill the drive and the arm needs more tenants.
"""
import glob
import json
import os
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
import waf  # noqa: E402

PERIOD = 30.0
PLATEAU_MIN = float(os.environ.get("PLATEAU_MIN", "45"))
# Minutes with no NEW LOW in free blocks before calling steady state. Must be generous: on this
# drive percent_free_blocks does not track occupancy 1:1 -- a discard gives 96%, and 6.9 TiB of
# real writes only brought it to 71% -- so the descent is slow and lumpy, and a short window ends
# the run while the curve is still developing.


# A Lustre arm samples the drive on the OSS while the replay runs on the client, so the count of
# live replays has to come from there: FDP_ALIVE_CMD is a shell command printing that count (an
# ssh to the client). Unset = count local replays, the XFS/raw_block behaviour. FDP_STOP_CMD is
# run in place of the local kill when the arm ends on anything but "done".
ALIVE_CMD = os.environ.get("FDP_ALIVE_CMD") or "ps -eo args | grep -c 'run_e2e[_]replay.py --name'"


def alive():
    out = subprocess.run(ALIVE_CMD, shell=True, capture_output=True, text=True).stdout.strip()
    try:
        return int(out)
    except ValueError:
        return 0


def main():
    ctrl, target, curve, arm, inst = (sys.argv[1], int(sys.argv[2]), sys.argv[3],
                                      sys.argv[4], int(sys.argv[5]))
    # 0 = no volume cap; run on the free-block target alone.
    target_gib = float(sys.argv[6]) if len(sys.argv) > 6 else 0.0
    s0 = waf.snapshot(ctrl)
    h0, n0, _ = waf.counter_pair(s0)
    with open(curve, "w") as f:
        f.write("elapsed_s\tfree_pct\thost_GiB\tnand_GiB\twaf_window\twaf_cum\tMiBps\talive\n")
    prev, t0 = s0, time.monotonic()
    # Save incrementally as well as at the end: a crash or an interrupted arm otherwise leaves the
    # comparison dependent on Prometheus still holding the window when someone gets back to it.
    last_save = time.monotonic()
    best_free, best_at = None, time.monotonic()
    reason = "done"
    while True:
        time.sleep(PERIOD)
        n_alive = alive()
        cur = waf.snapshot(ctrl)
        try:
            h1, n1, _ = waf.counter_pair(cur)
        except ValueError as e:
            # Skip the sample, keep the last good one as the window start.
            print("monitor: skipping sample: %s" % e, file=sys.stderr, flush=True)
            continue
        hp, npd, _ = waf.counter_pair(prev)
        dh, dn = h1 - hp, n1 - npd
        H, N = h1 - h0, n1 - n0
        free = cur["ocp"].get("percent_free_blocks")
        el = time.monotonic() - t0
        row = "%d\t%s\t%.1f\t%.1f\t%.4f\t%.4f\t%.1f\t%d\n" % (
            el, free, H / 2**30, N / 2**30,
            (dn / dh) if dh > 0 else float("nan"),
            (N / H) if H > 0 else float("nan"), dh / PERIOD / 2**20, n_alive)
        with open(curve, "a") as f:
            f.write(row)
        print("  %6ds free=%3s%% host=%8.1f GiB WAF=%.4f %7.1f MiB/s alive=%d"
              % (el, free, H / 2**30, (N / H) if H > 0 else float("nan"),
                 dh / PERIOD / 2**20, n_alive), flush=True)
        prev = cur

        # An instance that hit an L1 deadlock leaves <ARM>-inst<i>.deadlock (run_longrun.sh) and
        # is not relaunched. The arm has lost that app's writes for good, so every number it
        # produces from here on describes a different workload -- stop instead of measuring it.
        dead = glob.glob(os.path.join(os.path.dirname(curve), "%s-inst*.deadlock" % arm))
        if dead:
            print("!! L1 DEADLOCK in %s -- stopping the arm, its results are invalid"
                  % ", ".join(sorted(os.path.basename(d)[len(arm) + 1:-len(".deadlock")]
                                     for d in dead)), flush=True)
            reason = "deadlock"
            break

        # Manual early stop that still runs the normal teardown (post snapshot, WAF delta,
        # metrics export, report):  touch results/e2e/<ARM>.halt
        if os.path.exists(os.path.join(os.path.dirname(curve), "%s.halt" % arm)):
            print("halt requested -- stopping the arm", flush=True)
            reason = "manual"
            break

        if target_gib and H / 2**30 >= target_gib:
            reason = "volume"
            break

        if free is not None:
            fi = int(free)
            if best_free is None or fi < best_free:
                best_free, best_at = fi, time.monotonic()
            if fi <= target:
                reason = "target"
                break
            # The plateau stop belongs to a FILL run, not a sustained one. Once a volume target
            # is set, free blocks levelling off is exactly the state being measured: the cache is
            # full, eviction holds it there, and the writes that follow are the sustained traffic
            # whose WAF the arm exists to record. Leaving this active ended all four conv arms of
            # the 2026-11-20 campaign at 8-22% of their target -- 19,642 of 120,000 GiB on .215
            # after 1.7 h -- each one recorded as a clean exit. A stuck arm is still caught: the
            # campaign watchdog kills one whose data-units-written has not moved for STALL_MIN
            # minutes, which a plateau with dh > 0 by definition is not.
            if not target_gib and time.monotonic() - best_at > PLATEAU_MIN * 60 and dh > 0:
                reason = "plateau"
                break
        if time.monotonic() - last_save > float(os.environ.get("FDP_METRICS_SAVE_INTERVAL", "600")):
            last_save = time.monotonic()
            subprocess.run([sys.executable,
                            os.path.join(os.path.dirname(os.path.abspath(__file__)), "save_arm_metrics.py"), arm],
                           capture_output=True)

        if n_alive == 0:
            reason = "done"
            break

    print("STOP reason=%s free=%s%% after %.1f h" % (reason, best_free, (time.monotonic() - t0) / 3600))
    json.dump({"arm": arm, "stop_reason": reason, "free_pct_final": best_free,
               "host_GiB": (waf.counter_pair(prev)[0] - h0) / 2**30,
               "target_host_GiB": target_gib,
               "elapsed_s": time.monotonic() - t0},
              open(curve.replace("-curve.tsv", "-stop.json"), "w"), indent=1)
    if reason != "done":
        subprocess.run(os.environ.get("FDP_STOP_CMD") or
                       "ps -eo pid,args | grep 'run_e2e[_]replay.py --name' | grep -v grep "
                       "| awk '{print $1}' | xargs -r kill", shell=True)


if __name__ == "__main__":
    main()
