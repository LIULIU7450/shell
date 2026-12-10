#!/usr/bin/env python3
"""Prove, at the drive, that write streams reach distinct FDP reclaim unit handles.

Why this is separate from check_write_streams.py
------------------------------------------------
That tool asks the FILESYSTEM whether it accepts a stream id. Acceptance is not placement: XFS
answers with software streams derived from its allocation groups when the device reports no
hardware streams, and those issue no FDP directive at all. The only evidence that placement
reached the drive is the drive's own per-handle counter, RUAMW (Reclaim Unit Available Media
Writes), which counts down as a reclaim unit is filled. This reads it before and after writing.

Modes
-----
  snap DEV --out FILE          record the per-handle counters (reads only)
  delta A B                    how many handles moved between two snapshots
  prove DEV --dir DIR --streams 1,2,3 [--mib 64]
                               write one file per stream into DIR, then report which handles
                               moved. WRITES DATA (into DIR only; it does not touch raw blocks).

DEV is the NVMe character node, e.g. /dev/ng2n1 -- `nvme fdp status` needs it.
Reading the counters needs root, or the `fdp-bench` helper on PATH (set FDP_NVME to pick).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from check_write_streams import _ioctl, FS_WRITE_STREAM_OP_SET  # noqa: E402

NVME = os.environ.get("FDP_NVME", "").split() or ["fdp-bench", "nvme"]

_PID_RE = re.compile(r"Placement Identifier (\d+); Reclaim Unit Handle Identifier (\d+)")
_RUAMW_RE = re.compile(r"RUAMW\)?\s*:?\s*(\d+)")


def fdp_status(dev):
    """Return {placement_id: (ruh_id, ruamw)} straight from `nvme fdp status`."""
    cmd = NVME + ["fdp", "status", dev]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("%s failed (%d): %s" % (" ".join(cmd), r.returncode,
                                                 (r.stderr or r.stdout).strip()[:300]))
    out, pid, ruh = {}, None, None
    for line in r.stdout.splitlines():
        m = _PID_RE.search(line)
        if m:
            pid, ruh = int(m.group(1)), int(m.group(2))
            continue
        if pid is not None and "RUAMW" in line:
            m2 = _RUAMW_RE.search(line)
            if m2:
                out[pid] = (ruh, int(m2.group(1)))
                pid = None
    if not out:
        raise SystemExit("could not parse any placement identifiers from `nvme fdp status %s`; "
                         "is this the char node (/dev/ngXnY) of an FDP drive?" % dev)
    return out


def write_one(path, stream_id, mib):
    """Write `mib` MiB to `path` with `stream_id` set, O_DIRECT, and fsync."""
    buf = os.urandom(1 << 20) * 1  # 1 MiB pattern, reused
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_DIRECT", 0)
    fd = os.open(path, flags, 0o644)
    try:
        if stream_id > 0:
            _ioctl(fd, FS_WRITE_STREAM_OP_SET, stream_id)
        # O_DIRECT needs an aligned buffer; mmap gives page alignment.
        import mmap
        mm = mmap.mmap(-1, len(buf))
        mm.write(buf)
        for _ in range(mib):
            mm.seek(0)
            os.write(fd, mm)
        os.fsync(fd)
    finally:
        os.close(fd)


def cmd_prove(a):
    streams = [int(x) for x in a.streams.split(",") if x.strip()]
    if not streams:
        raise SystemExit("--streams needs at least one id")
    if not os.path.isdir(a.dir):
        raise SystemExit("not a directory: %s" % a.dir)
    before = fdp_status(a.device)
    paths = []
    try:
        for sid in streams:
            p = os.path.join(a.dir, ".fdp-proof-stream%d" % sid)
            paths.append(p)
            write_one(p, sid, a.mib)
            print("wrote %d MiB with stream %d -> %s" % (a.mib, sid, p))
        os.sync()
        after = fdp_status(a.device)
    finally:
        if not a.keep:
            for p in paths:
                try:
                    os.unlink(p)
                except OSError:
                    pass
    moved = {pid: (before[pid][0], before[pid][1] - v[1])
             for pid, v in after.items()
             if pid in before and v[1] != before[pid][1]}
    print()
    print("handles that received writes: %d (asked for %d streams)" % (len(moved), len(streams)))
    for pid in sorted(moved):
        ruh, delta = moved[pid]
        print("  placement id %-4d ruh %-4d RUAMW -%d" % (pid, ruh, delta))
    if len(moved) <= 1 and len(streams) > 1:
        print("\n!! %d distinct streams produced %d touched handle(s). Either the ioctl is not "
              "reaching the device or the ids map to one handle -- an arm run this way measures "
              "no placement effect." % (len(streams), len(moved)), file=sys.stderr)
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snap", help="record per-handle counters (reads only)")
    s.add_argument("device")
    s.add_argument("--out", default="")

    d = sub.add_parser("delta", help="compare two snapshots")
    d.add_argument("a")
    d.add_argument("b")

    p = sub.add_parser("prove", help="write through given streams and show which handles moved")
    p.add_argument("device")
    p.add_argument("--dir", required=True, help="directory on the mounted filesystem to write in")
    p.add_argument("--streams", required=True, help="comma-separated stream ids, e.g. 1,2,3")
    p.add_argument("--mib", type=int, default=64, help="MiB per stream (default 64)")
    p.add_argument("--keep", action="store_true", help="keep the probe files")

    a = ap.parse_args()
    if a.cmd == "snap":
        st = {str(k): v for k, v in fdp_status(a.device).items()}
        text = json.dumps(st, indent=1)
        if a.out:
            open(a.out, "w").write(text)
            print("wrote %s (%d handles)" % (a.out, len(st)))
        else:
            print(text)
        return 0
    if a.cmd == "delta":
        A, B = json.load(open(a.a)), json.load(open(a.b))
        moved = [(k, A[k][0], A[k][1] - B[k][1]) for k in A if k in B and A[k][1] != B[k][1]]
        print("handles that moved: %d of %d" % (len(moved), len(A)))
        for pid, ruh, delta in sorted(moved, key=lambda x: -x[2])[:64]:
            print("  placement id %-4s ruh %-4s RUAMW -%d" % (pid, ruh, delta))
        return 0
    return cmd_prove(a)


if __name__ == "__main__":
    sys.exit(main())
