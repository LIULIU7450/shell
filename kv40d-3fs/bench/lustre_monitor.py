#!/usr/bin/env python3
"""Client-side monitor for a --lustre arm (the counterpart of longrun_monitor.py).

There is no local drive, so this samples what the client can see: bytes this node wrote to and
read from Lustre (llite stats) and filesystem usage (statvfs). Device WAF is measured on the OST
servers. Stops on:

  manual    results/e2e/<ARM>.halt exists (the orchestrator's equal-OST-host-bytes stop)
  deadlock  an instance left <ARM>-inst<i>.deadlock
  volume    this client wrote TARGET_CLIENT_GIB (argv[4], 0 = off)
  done      every replay process exited

    lustre_monitor.py <base_dir> <curve.tsv> <ARM> [TARGET_CLIENT_GIB]
"""
import glob
import json
import os
import subprocess
import sys
import time

PERIOD = float(os.environ.get("FDP_MONITOR_PERIOD", "30"))


def alive():
    out = subprocess.run("ps -eo args | grep -c 'run_e2e[_]replay.py --name'",
                         shell=True, capture_output=True, text=True).stdout.strip()
    try:
        return int(out)
    except ValueError:
        return 0


def llite():
    """(write_bytes, read_bytes) summed over every Lustre mount on this client."""
    out = subprocess.run(["lctl", "get_param", "-n", "llite.*.stats"],
                         capture_output=True, text=True).stdout
    w = r = 0
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 7 and f[0] in ("write_bytes", "read_bytes"):
            if f[0] == "write_bytes":
                w += int(f[6])
            else:
                r += int(f[6])
    return w, r


def main():
    base, curve, arm = sys.argv[1], sys.argv[2], sys.argv[3]
    target_gib = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
    e2e = os.path.dirname(curve)
    w0, r0 = llite()
    t0 = time.monotonic()
    pw, pr, pt = w0, r0, t0
    with open(curve, "w") as f:
        f.write("t_wall\telapsed_s\tclient_write_GiB\tclient_read_GiB\twrite_MiBps\tread_MiBps"
                "\tfs_used_GiB\tfs_used_pct\talive\n")
    reason = "done"
    while True:
        time.sleep(PERIOD)
        n_alive = alive()
        w, r = llite()
        now = time.monotonic()
        st = os.statvfs(base)
        tot = st.f_blocks * st.f_frsize
        used = tot - st.f_bfree * st.f_frsize
        dt = max(1e-6, now - pt)
        W, R = (w - w0) / 2**30, (r - r0) / 2**30
        row = (time.time(), now - t0, W, R, (w - pw) / dt / 2**20, (r - pr) / dt / 2**20,
               used / 2**30, 100.0 * used / tot if tot else float("nan"), n_alive)
        with open(curve, "a") as f:
            f.write("%.0f\t%d\t%.1f\t%.1f\t%.1f\t%.1f\t%.1f\t%.2f\t%d\n" % row)
        print("  %6ds wrote=%8.1f GiB read=%8.1f GiB  W %7.1f R %7.1f MiB/s  fs %.1f%%  alive=%d"
              % (row[1], W, R, row[4], row[5], row[7], n_alive), flush=True)
        pw, pr, pt = w, r, now

        dead = glob.glob(os.path.join(e2e, "%s-inst*.deadlock" % arm))
        if dead:
            print("!! L1 DEADLOCK (%s) -- stopping, the arm is invalid"
                  % ", ".join(sorted(os.path.basename(d) for d in dead)), flush=True)
            reason = "deadlock"
            break
        if os.path.exists(os.path.join(e2e, "%s.halt" % arm)):
            print("halt requested -- stopping the arm", flush=True)
            reason = "manual"
            break
        if target_gib and W >= target_gib:
            reason = "volume"
            break
        if n_alive == 0:
            break

    w, r = llite()
    print("STOP reason=%s after %.1f h, client wrote %.1f GiB read %.1f GiB"
          % (reason, (time.monotonic() - t0) / 3600, (w - w0) / 2**30, (r - r0) / 2**30))
    json.dump({"arm": arm, "stop_reason": reason, "client_write_GiB": (w - w0) / 2**30,
               "client_read_GiB": (r - r0) / 2**30, "target_client_GiB": target_gib,
               "elapsed_s": time.monotonic() - t0},
              open(curve.replace("-curve.tsv", "-stop.json"), "w"), indent=1)
    if reason != "done":
        subprocess.run("ps -eo pid,args | grep 'run_e2e[_]replay.py --name' "
                       "| awk '{print $1}' | xargs -r kill", shell=True)


if __name__ == "__main__":
    main()
