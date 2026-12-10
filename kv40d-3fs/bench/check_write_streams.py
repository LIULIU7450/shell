#!/usr/bin/env python3
"""Ask a mounted filesystem how many write streams it will hand to a file, and prove SET works.

Why this exists
---------------
The FS L2 adapter sets an FDP write stream with an ``FS_IOC_WRITE_STREAM`` ioctl and treats
failure as non-fatal: it logs at DEBUG and writes to the DEFAULT stream instead. Every layer
below behaves the same way -- XFS refuses an out-of-range id with EINVAL, and a filesystem or
kernel without write-stream support refuses the ioctl outright. So a run configured for FDP can
complete, report nothing unusual, and have placed none of its data. This checks first.

What the numbers mean
---------------------
``GET_MAX`` returns what a FILE may be given, which is NOT the drive's stream count: XFS keeps
some for itself (fs/xfs/xfs_mount.c reserves 2 on a default internal-log filesystem -- one for
the log, one for metadata), so usable ids are 1 .. max. On a device that reports no hardware
streams XFS may still answer with software streams derived from its allocation groups, which
place data within the filesystem but issue no FDP directive to the drive -- hence --require
compares against the value the plan assumed, and the drive's own counters remain the only proof
that placement reached the device.

Usage:
  check_write_streams.py /mnt/fdp_xfs              # report the max
  check_write_streams.py /mnt/fdp_xfs --require 126  # and fail if it is lower
  check_write_streams.py /mnt/fdp_xfs --set 3      # also set and read back one stream
"""
import argparse
import fcntl
import os
import struct
import sys
import tempfile

# _IOWR('f', 43, struct fs_write_stream) -- uapi/linux/fs.h
FS_IOC_WRITE_STREAM = 0xC010662B
FS_WRITE_STREAM_OP_GET_MAX = 1 << 0
FS_WRITE_STREAM_OP_GET = 1 << 1
FS_WRITE_STREAM_OP_SET = 1 << 2

# struct fs_write_stream { __u32 op_flags, stream_id, max_streams, rsvd; }
_FMT = "IIII"


def _ioctl(fd, op, stream_id=0):
    """Issue one FS_IOC_WRITE_STREAM call; returns (stream_id, max_streams)."""
    buf = bytearray(struct.pack(_FMT, op, stream_id, 0, 0))
    fcntl.ioctl(fd, FS_IOC_WRITE_STREAM, buf, True)
    _, sid, mx, _ = struct.unpack(_FMT, bytes(buf))
    return sid, mx


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="directory on the filesystem to probe (a temp file is made here)")
    ap.add_argument("--require", type=int, default=0,
                    help="exit non-zero unless at least this many streams are available")
    ap.add_argument("--set", type=int, default=0, dest="set_id",
                    help="also SET this stream id on the probe file and read it back")
    a = ap.parse_args()

    if not os.path.isdir(a.path):
        print("not a directory: %s" % a.path, file=sys.stderr)
        return 2

    fd = -1
    tmp = None
    try:
        tmp = tempfile.NamedTemporaryFile(dir=a.path, prefix=".wstream-probe-", delete=False)
        tmp.close()
        fd = os.open(tmp.name, os.O_WRONLY)
        try:
            _, mx = _ioctl(fd, FS_WRITE_STREAM_OP_GET_MAX)
        except OSError as e:
            print("FS_IOC_WRITE_STREAM GET_MAX failed on %s: [%d] %s" % (a.path, e.errno, e),
                  file=sys.stderr)
            print("  -> this kernel or filesystem does not support write streams; an FDP arm "
                  "here would silently write to the default stream", file=sys.stderr)
            return 3
        print("path              %s" % a.path)
        print("max write streams %d   (usable ids 1..%d)" % (mx, mx))

        if a.set_id:
            if a.set_id > mx:
                print("cannot SET stream %d: above the maximum %d" % (a.set_id, mx),
                      file=sys.stderr)
                return 4
            _ioctl(fd, FS_WRITE_STREAM_OP_SET, a.set_id)
            got, _ = _ioctl(fd, FS_WRITE_STREAM_OP_GET)
            print("set stream        %d -> reads back %d %s"
                  % (a.set_id, got, "OK" if got == a.set_id else "MISMATCH"))
            if got != a.set_id:
                return 5

        if a.require and mx < a.require:
            print("REFUSING: the plan assumes %d streams but a file may only use %d.\n"
                  "  An id above the maximum makes the ioctl fail with EINVAL, and the FS L2 "
                  "adapter then writes to the default stream WITHOUT reporting an error -- the "
                  "arm would look like an FDP run and behave like a conventional one."
                  % (a.require, mx), file=sys.stderr)
            return 6
        print("verdict: usable")
        return 0
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
