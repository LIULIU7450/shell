#!/usr/bin/env python3
"""Parameterised FDP replay workload: pick apps, tenants and a device, get a sized run.

Everything that has to be consistent for the measurement to mean anything is DERIVED here rather
than hand-set, and printed before anything touches the drive:

  * region per app      proportional to that app's working-set BYTES (apps differ 4x in object
                        size, so weighting by object COUNT over-serves the small-object apps)
  * slot_bytes per app  that app's largest object + header; a single global slot wastes up to 75%
                        of a small-object app's region and the drive never reaches the fill level
                        the run is aiming for
  * placement ids       proportional to each app's WRITE VOLUME, so every reclaim unit carries a
                        similar load. Pinning one id per app puts ~half the bytes through one
                        unit when volumes span 1000x, and unit COUNT is the dominant throughput
                        effect on FDP hardware -- that alone would masquerade as a placement result
  * L1 per instance     working_set/L1_DIVISOR, floor 2 GiB. If L1 can hold the whole working set
                        nothing is ever evicted, every re-reservation of a resident key is refused
                        as a cache hit, and the instance stops writing entirely
  * oversubscription    working-set objects / usable slots. BELOW 1.0 NOTHING EVER RECYCLES: every
                        write lands in a virgin slot, nothing is invalidated, and device WAF is
                        pinned at exactly 1.000 no matter what the placement policy does

Two L2 backends are supported and sized by the same planner:

  raw_block  the drive is written directly through io_uring_cmd NVMe passthrough; each app owns
             a byte range of the namespace and FDP placement is selected per object from the
             key's cache_salt bucket.
  fs         the drive carries a filesystem (XFS) and each app owns a directory; FDP placement
             is selected per FILE by an FS_IOC_WRITE_STREAM ioctl, and the stream is picked by
             hashing the FDP hint the engine supplies -- which for a replay is synthesised from
             the trace (see --fs-hint-mode). XFS reserves write streams for its log and metadata,
             so the usable stream ids stop short of the drive's count; --fs-streams bounds it.

Usage:
  fdp_workload.py --device /dev/ng2n1 --apps all --tenants 48 --fdp-ids 120 --name MYRUN
  fdp_workload.py --device /dev/nvme2n1 --apps all --oversubscribe 3.0 --fdp-ids 0 --name CONV
  fdp_workload.py --device /dev/ng2n1 --apps tau2_retail_metadata_chunk128 --tenants 96 --plan-only
  fdp_workload.py --device /dev/nvme2n1 --l2 fs --base-dir /mnt/fdp_xfs --apps all --tenants 48 \
                  --name FSRUN
"""
import argparse
import hashlib
import json
import os
import math
import os
import subprocess
import sys

ROOT = os.environ.get("FDP_ROOT",
                      os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TRACES = os.environ.get(
    "FDP_TRACES",
    os.path.join(ROOT, "traces", "lmcache-agentic-records-waf-heavy", "traces"))
MANIFEST = os.path.join(os.path.dirname(TRACES.rstrip("/")), "trace_manifest.yaml")
GiB = 1 << 30


def device_nodes(dev):
    """Return (char_node, block_node, ctrl, nsid) for either node of an NVMe namespace."""
    base = os.path.basename(dev)
    if base.startswith("ng"):
        rest = base[2:]
        return "/dev/ng" + rest, "/dev/nvme" + rest, "/dev/nvme" + rest.split("n")[0], rest
    if base.startswith("nvme"):
        rest = base[4:]
        return "/dev/ng" + rest, "/dev/nvme" + rest, "/dev/nvme" + rest.split("n")[0], rest
    raise SystemExit("device must be an NVMe namespace node, got %s" % dev)


def namespace_bytes(ctrl_block):
    out = subprocess.run(["fdp-bench", "nvme", "id-ns", ctrl_block, "-o", "json"],
                         capture_output=True, text=True).stdout
    d = json.loads(out)
    lba = 1 << d["lbafs"][d["flbas"] & 0xF]["ds"]
    return int(d["nsze"]) * lba


def drive_placement_ids(char, ctrl):
    """Usable placement identifiers, or 0 if this drive cannot place.

    Usable means: FDP is present AND enabled on the endurance group. Placement identifier 0 is
    the no-directive sentinel and is never handed out, so the usable count is one short of the
    number the drive reports.
    """
    rc, out = _nvme(["get-feature", ctrl, "-f", "0x1d", "-c", "1", "-H"])
    if rc != 0 or "FDPE)       : Yes" not in out:
        return 0
    rc, out = _nvme(["fdp", "status", char])
    if rc != 0:
        return 0
    n = out.count("Placement Identifier")
    return max(0, n - 1)


#: Write streams XFS keeps for itself on a default (internal log) filesystem: one for the log and
#: one for metadata (fs/xfs/xfs_mount.c, XFS_RSVD_WRITE_STREAMS=2). A file can therefore be given
#: ids 1 .. bdev_max_write_streams - 2; xfs_inode_set_write_stream() returns EINVAL above that and
#: the FS adapter then falls back to the default stream WITHOUT failing the write, so an
#: over-range plan silently produces a run with no placement at all.
XFS_RSVD_WRITE_STREAMS = 2


def device_write_streams(block):
    """Write streams the block device reports, or 0 if it reports none.

    Read from sysfs rather than from the NVMe log because this is what the FS actually sees:
    ``bdev_max_write_streams()`` is the same value XFS divides up at mount time.
    """
    path = "/sys/block/%s/queue/max_write_streams" % os.path.basename(block)
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return 0


def _nvme(args):
    r = subprocess.run(["fdp-bench", "nvme"] + args, capture_output=True, text=True)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def check_device(dev, char, block, ctrl):
    """Report which counters this drive exposes, so a run is not started blind.

    The benchmark needs two counter families and degrades in a specific way without them:
      SMART data_units_written  -- host bytes. Universal; without it nothing can be measured.
      OCP C0h PMUW              -- NAND bytes. WITHOUT THIS THERE IS NO WRITE AMPLIFICATION
                                   NUMBER AT ALL, only throughput and free-block level.
      FDP log / fdp status      -- only needed to use --fdp-ids > 0.
    """
    print("device      %s   (char %s, block %s, controller %s)" % (dev, char, block, ctrl))
    ok = True
    rc, out = _nvme(["id-ns", block, "-o", "json"])
    if rc == 0:
        d = json.loads(out)
        lba = 1 << d["lbafs"][d["flbas"] & 0xF]["ds"]
        print("  namespace   OK    %.1f GiB, %d B LBA" % (int(d["nsze"]) * lba / GiB, lba))
    else:
        print("  namespace   FAIL  cannot id-ns %s" % block); ok = False

    rc, out = _nvme(["smart-log", ctrl, "-o", "json"])
    if rc == 0 and "data_units_written" in out:
        print("  SMART DUW   OK    host bytes available")
    else:
        print("  SMART DUW   FAIL  host bytes unavailable -- nothing can be measured"); ok = False

    rc, out = _nvme(["ocp", "smart-add-log", ctrl])
    if rc == 0 and "hysical" in out:
        print("  OCP C0h     OK    NAND bytes available -> write amplification measurable")
    else:
        print("  OCP C0h     MISSING")
        print("              -> NO WRITE AMPLIFICATION NUMBER on this drive.")
        print("                 Throughput, free-block level and fidelity still work;")
        print("                 device_WAF will be meaningless. This is the usual case on")
        print("                 drives without the OCP datacentre log.")

    rc, out = _nvme(["fdp", "configs", char, "-e", "1"])
    if rc == 0 and "Reclaim Unit" in out:
        rc2, o2 = _nvme(["get-feature", ctrl, "-f", "0x1d", "-c", "1", "-H"])
        en = "Yes" if "FDPE)       : Yes" in o2 else "No"
        print("  FDP         OK    configurations present, FDPE=%s -> --fdp-ids usable" % en)
    else:
        print("  FDP         ABSENT  this is a conventional drive.")
        print("              -> use --fdp-ids 0. Everything else (tenants, regions, sizing,")
        print("                 eviction, fidelity, throughput) works unchanged.")
    print()
    print("verdict: %s" % ("usable" if ok else "NOT usable -- missing host-byte counter"))
    return 0 if ok else 2


def _key_identity(key):
    """Identity used for finish-budget accounting: every ObjectKey field except cache_salt.

    Must stay identical to clone_real_trace._identity, because the planner is predicting what
    that tool will keep. chunk_hash alone is not an identity -- several keys share a hash at
    different kv_rank.
    """
    return (key.chunk_hash, key.model_name, key.kv_rank, key.object_group_id)


def scan(path):
    """(distinct stored objects, kept reserve grants, peak in-flight objects, admission burst)
    for ONE tenant.

    admission burst = the most keys one write group admits from its first reserve_write until
    every key it reserved is finished (max_group_admissions). SafeReader charges each
    of those against the free raw slots, L1 hits included, so a raw region must keep that many
    slots free even at the eviction trigger.

    peak in-flight = the most objects one tenant holds reserved but not yet finished at any
    point, counting only objects not already in L1 (a re-reservation of a resident key
    allocates nothing).

    Counts what the replay will actually store, not what the recording reserved. The traces are
    cloned with --drop-unfinished-reserves, which keeps a reserve_write key only while that key
    still has an unmatched finish_write -- the real engine reserves about twice as often as it
    finishes, and the surplus is reclaimed by an L1 write TTL that cannot fire in a compressed
    replay. Counting every reserved key instead overstated some working sets up to 7x
    (toolbench_schema: 580 keys reserved per tenant, 78 ever stored). An app sized from that
    number gets a region it can never fill, never crosses the eviction watermark, never
    overwrites anything, and contributes nothing to write amplification -- the original arms
    show it sitting at exactly the predicted 18.9% of its slots.
    """
    if not os.environ.get("LMCACHE_HOME"):
        sys.path.insert(0, os.path.join(ROOT, "LMCache"))
    from collections import Counter
    from lmcache.v1.mp_observability.trace.reader import TraceReader
    from lmcache.v1.mp_observability.trace.codecs import decode_args

    def _records(qual_suffix):
        r = TraceReader(path)
        try:
            for rec in r.records():
                if rec.qualname.endswith(qual_suffix):
                    try:
                        yield decode_args(rec.args).get("keys") or []
                    except Exception:
                        continue
        finally:
            r.close()

    budget = Counter()
    for ks in _records("finish_write"):
        for k in ks:
            budget[_key_identity(k)] += 1

    # Walk reserves and finishes in recorded order to also find how many objects one
    # tenant holds reserved-but-unfinished at once. Those are pinned in L1: they cannot go
    # to L2 until finished, and the L1 eviction policy only learns about an object when
    # its write finishes, so nothing can make room for them. The replay interleaves every
    # tenant, so all tenants reach their early reservations before any of them reaches the
    # matching finishes -- if L1 cannot hold tenants x this peak, the replay deadlocks: the
    # next reservation waits for space that only a later finish could release.
    distinct, grants = set(), 0
    in_l1, unfinished, peak = set(), set(), 0
    open_keys, group, burst = set(), 0, 0
    r = TraceReader(path)
    try:
        for rec in r.records():
            q = rec.qualname
            is_reserve = q.endswith("reserve_write")
            if not (is_reserve or q.endswith("finish_write")):
                continue
            try:
                ks = decode_args(rec.args).get("keys") or []
            except Exception:
                continue
            if is_reserve:
                for k in ks:
                    ident = _key_identity(k)
                    if budget[ident] > 0:
                        budget[ident] -= 1
                        distinct.add(ident)
                        grants += 1
                        open_keys.add(ident)
                        group += 1
                        burst = max(burst, group)
                        if ident not in in_l1:
                            in_l1.add(ident)
                            unfinished.add(ident)
            else:
                for k in ks:
                    unfinished.discard(_key_identity(k))
                    open_keys.discard(_key_identity(k))
                if not open_keys:
                    group = 0
            peak = max(peak, len(unfinished))
    finally:
        r.close()
    return len(distinct), grants, peak, max(1, burst, peak)


def l2_trigger_slots(max_slots, watermark):
    """First indexed-slot count at which the eviction controller's float test fires
    (the earlier fdp_workload.py, unchanged)."""
    count = math.ceil(max_slots * watermark)
    while count and (count - 1) / max_slots >= watermark:
        count -= 1
    while count / max_slots < watermark:
        count += 1
    return count


def minimum_l2_slots(burst, watermark):
    """Smallest region that keeps a whole admission burst free even at the eviction trigger,
    so SafeReader never waits below the threshold, where eviction would never come."""
    from fractions import Fraction
    count = max(2, math.ceil(Fraction(burst, 1) / (1 - Fraction(str(watermark)))))
    while count - l2_trigger_slots(count, watermark) < burst:
        count += 1
    return count



NO_SALT = "~"   # clone_real_trace.py: "no salt" entry in --cache-salt-rotate


def fresh_estimate(path):
    """(write groups, expected fresh objects per group, payload bytes per object) of one source
    trace under --fresh-kv: bench/fresh_kv.py samples one WEKA follow-up count per completed
    finish_write group, at the recorded chunk size, and writes that many new objects of the
    recorded layout."""
    if not os.environ.get("LMCACHE_HOME"):
        sys.path.insert(0, os.path.join(ROOT, "LMCache"))
    sys.path.insert(0, os.path.join(ROOT, "bench"))
    from lmcache.v1.mp_observability.trace.reader import TraceReader
    from lmcache.v1.mp_observability.trace.codecs import decode_args
    from fresh_kv_profile import FreshProfile
    from replay_safety import payload_bytes
    prof = FreshProfile()
    groups, layout = 0, None
    r = TraceReader(path)
    try:
        for rec in r.records():
            if rec.qualname.endswith("finish_write"):
                groups += 1
            elif layout is None and rec.qualname.endswith("reserve_write"):
                layout = decode_args(rec.args).get("layout_desc")
    finally:
        r.close()
    if layout is None:
        return groups, 0.0, 0
    return groups, prof.mean(prof.chunk_tokens(layout)), payload_bytes(layout)


def fdp_stream_offset(hint, n):
    """Mirror of the fs adapter's stream pick: md5(hint)[:8] as hex, mod n (_fdp_utils)."""
    return int(hashlib.md5(hint.encode("utf-8")).hexdigest()[:8], 16) % n if n > 0 else 0


def balanced_tenant_salts(app_index, tenants, n):
    """One cache_salt per tenant such that tenant k lands on stream offset k mod n.

    The adapter hashes the salt, so an arbitrary salt spreads tenants like balls into bins:
    48 tenants over 28 streams would leave ~5 streams unused and pile 4 tenants on others.
    Searching a short suffix makes the spread exact (every stream gets floor/ceil of
    tenants/n users) while the salt stays an opaque, filename-safe per-user string.
    """
    if n <= 0:
        raise SystemExit("app %d has no write streams to spread its tenants over" % app_index)
    salts = []
    for k in range(tenants):
        want, j = k % n, 0
        while True:
            s = "a%02du%04d%s" % (app_index, k, ("x%d" % j) if j else "")
            if fdp_stream_offset(s, n) == want:
                break
            j += 1
        salts.append(s)
    return salts

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default="",
                    help="NVMe namespace: /dev/ng2n1 (char, required for FDP) or /dev/nvme2n1 "
                         "(block). FDP placement needs the CHAR node; a conventional run may use "
                         "either.")
    ap.add_argument("--apps", default="all",
                    help="comma-separated trace basenames (no .lct), or 'all'. Each entry is one "
                         "instance; NAME*N expands to N instances of the same trace (distinct keys "
                         "per instance, own directory, own region, own stream range).")
    ap.add_argument("--region-weights", default="",
                    help="comma-separated weight per --apps entry (after *N expansion; W*N also "
                         "expands). Regions are split in proportion to these weights INSTEAD of "
                         "working-set bytes. An instance's data lifetime is region / write rate, so "
                         "with equal-rate instances the weights ARE the lifetime ratio: e.g. "
                         "'1*4,9*4' gives four hot instances whose data lives 9x shorter than the "
                         "four cold ones'. Empty = working-set split (default).")
    ap.add_argument("--tenants", type=int, default=48, help="sessions per app")
    ap.add_argument("--oversubscribe", type=float, default=0.0,
                    help="if set, solve for the tenant count that reaches this working-set/slots "
                         "ratio and ignore --tenants. Must exceed 1.0 or nothing ever recycles.")
    ap.add_argument("--region-frac", type=float, default=None,
                    help="share of the capacity the data regions occupy. Default 0.93 on "
                         "raw_block, where a region is a fixed byte range and a run cannot "
                         "exceed it, and 0.90 on fs, where L2 eviction is periodic and usage "
                         "overshoots its cap before being pulled back.")
    ap.add_argument("--l2-evict-watermark", type=float, default=0.9,
                    help="L2 usage fraction (of each app's capacity) at which that app starts "
                         "evicting. Together with --l2-evict-ratio this sets how full each app "
                         "keeps its share: it oscillates between watermark*(1-ratio) and "
                         "watermark. 0.9/0.1 holds 81-90%%; 0.97/0.03 holds 94-97%%, which raises "
                         "the drive's valid-data fraction and therefore write amplification.")
    ap.add_argument("--l2-evict-ratio", type=float, default=0.1,
                    help="share of an app's keys (oldest first) removed per eviction pass. Passes "
                         "run every second while usage is at or above the watermark.")
    ap.add_argument("--fs-reserve-frac", type=float, default=0.03,
                    help="fs only: share of the filesystem kept out of the plan, as headroom for "
                         "the overshoot between an adapter crossing its watermark and eviction "
                         "catching up. Floor 8 GiB. Filling the filesystem is not a soft failure: "
                         "stores start returning ENOSPC and the replay stops being faithful.")
    ap.add_argument("--raw-mix-all-buckets", action="store_true",
                    help="raw_block only: let every instance rotate over EVERY bucket on the "
                         "drive instead of its own. Each instance registers only its own "
                         "placement ids, so most buckets then get no directive and those writes "
                         "go to the default stream -- which measures the shared-MP-server "
                         "first-come behaviour, not per-application placement. Off by default.")
    ap.add_argument("--fs-spread-all", action="store_true",
                    help="CONTROL ARM (2026-11-24): give EVERY application the SAME range, all "
                         "--fs-streams ids from --fs-stream-base, and hash each object onto one "
                         "of them (pool hint). Same streams in use and same file-system metadata "
                         "separation as the grouped arm, but no grouping by eviction domain: "
                         "every stream mixes every application's lifetimes. Needs --fs-hint-mode "
                         "pool and an FDP budget; excludes --fs-share-streams.")
    ap.add_argument("--fs-share-streams", action="store_true",
                    help="allow FEWER write streams than applications by letting applications "
                         "SHARE a stream. Off by default because an app with no stream of its own "
                         "writes to the DEFAULT stream silently; with this flag every app still "
                         "gets a stream, just not an exclusive one. Applications are packed onto "
                         "the available streams largest-write-volume-first (LPT), so the streams "
                         "carry comparable bytes. This measures PARTIAL lifetime separation: a "
                         "stream that holds two applications mixes their lifetimes on purpose.")
    ap.add_argument("--replay-reads", action="store_true",
                    help="keep the recorded lookups (submit_prefetch_task) in the cloned traces; "
                         "the replay then serves each one as a real read through the cache "
                         "(L1 hit, L2 load from the drive, or miss) and releases its locks "
                         "(bench/recorded_reads.py). Default off = the published write-only replay.")
    ap.add_argument("--fdp-ids", type=int, default=-1,
                    help="placement identifiers to spread writes across. Default AUTO: a block "
                         "node or a drive without FDP runs conventional (no directive); a char "
                         "node on an FDP drive uses the identifiers the drive exposes. Give 0 to "
                         "force the conventional path on FDP hardware, or a number to cap it.")
    ap.add_argument("--l1-divisor", type=float, default=4.0,
                    help="L1 per instance = working_set / this. Smaller L1 = more eviction.")
    ap.add_argument("--l1-max-gib", type=float, default=48.0,
                    help="cap on the working-set-derived L1 size. The in-flight floor below can "
                         "exceed it: an L1 smaller than that floor deadlocks the replay.")
    ap.add_argument("--l1-inflight-margin", type=float, default=1.15,
                    help="L1 is never smaller than (peak reserved-but-unfinished objects per "
                         "tenant x tenants x object size) times this. Object size is the app's "
                         "largest, so the floor is already conservative.")
    ap.add_argument("--meta-per-instance-mib", type=int, default=128)
    ap.add_argument("--raw-min-slots", type=int, default=0,
                    help="raw_block: minimum data slots per instance, so L2 eviction leaves room "
                         "for a whole store batch (0 disables)")
    ap.add_argument("--stop-free-pct", type=int, default=7)
    ap.add_argument("--stop-host-gib", type=float, default=0.0,
                    help="stop after this many host GiB (volume-matched runs); 0 = free-pct only")
    ap.add_argument("--no-fresh-kv", dest="fresh_kv", action="store_false",
                    help="replay the recorded traces ONLY. By default the replay also runs "
                         "jensen's synthetic KV evolution (bench/fresh_kv.py): after every "
                         "completed write group it writes NEW pseudorandom KV objects, their "
                         "count sampled from the frozen WEKA follow-up profile, and reads and "
                         "verifies each of them at the next two groups. Use this flag only to "
                         "reproduce the earlier plain-replay arms (V5/V6); the two workloads are "
                         "not comparable with each other.")
    ap.add_argument("--queue-tib", type=float, default=15.0,
                    help="work queued per instance; must outlast the run or instances go idle "
                         "and their placement ids fall silent mid-arm")
    ap.add_argument("--name", default="FDPRUN")
    ap.add_argument("--outdir", default=os.path.join(ROOT, "results/e2e"))
    ap.add_argument("--trace-dir", default=None, help="where to build/find the cloned traces")
    ap.add_argument("--check-device", action="store_true",
                    help="probe the device for the counters this benchmark needs and report what "
                         "will and will not be measurable, then exit")
    ap.add_argument("--namespace-gib", type=float, default=0.0,
                    help="assume this namespace size instead of probing the device. Lets a plan "
                         "be produced (and the image be tested) on a host with no NVMe device.")
    ap.add_argument("--plan-only", action="store_true", help="print the plan, touch nothing")
    ap.add_argument("--no-run", action="store_true",
                    help="build the traces, adapter configs and arm env, then stop without "
                         "launching. Nothing is written to the device; use it to review the "
                         "configs before an arm that erases the drive.")
    ap.add_argument("--rebuild-traces", action="store_true")
    ap.add_argument("--l2", default="raw_block", choices=["raw_block", "fs"],
                    help="L2 adapter. raw_block writes the namespace directly; fs writes files "
                         "into --base-dir on a mounted filesystem (XFS) and places them with the "
                         "FS_IOC_WRITE_STREAM ioctl.")
    ap.add_argument("--base-dir", default="",
                    help="fs only: mount point the run owns. The runner discards the drive, "
                         "makes an XFS filesystem on it and mounts it here, then gives each app "
                         "its own directory underneath. REQUIRED with --l2 fs.")
    ap.add_argument("--fs-streams", type=int, default=-1,
                    help="fs only: write streams to spread the apps across. Default AUTO: the "
                         "drive's reported stream count minus the %d XFS reserves for its log and "
                         "metadata. 0 runs without any placement directive (the conventional arm)."
                         % XFS_RSVD_WRITE_STREAMS)
    ap.add_argument("--lustre", action="store_true",
                    help="fs only: this host is a CLIENT of a shared filesystem (Lustre). There is "
                         "no local drive: --device is not used, the runner never discards, "
                         "formats or mounts anything (the orchestrator on the storage side does), "
                         "--base-dir is a directory inside the mounted filesystem, capacity is "
                         "read from statvfs of that filesystem, and device counters are sampled "
                         "on the storage servers, not here. Implies --mkfs false.")
    ap.add_argument("--fs-stream-base", type=int, default=1,
                    help="fs only: first write-stream id handed to the apps. On the Lustre/ZFS "
                         "OSTs ids 1-8 are ZFS metadata streams, so the apps start at 9.")
    ap.add_argument("--fs-stream-limit", type=int, default=16,
                    help="--lustre only: highest stream id the OST drives accept (their write "
                         "stream count). Lustre cannot report it (GET_MAX fails), and an id above "
                         "it silently falls back to the default stream on the OST.")
    ap.add_argument("--fs-hint-mode", default="object_group_id",
                    choices=["object_group_id", "tenant", "pool", "mix", "cache_salt", "none"],
                    help="fs only: what the FS adapter hashes to pick a stream. "
                         "object_group_id (default) = the replay feeds 'grp<object_group_id>' to "
                         "StorageManager.set_fdp_hints; every shipped recording has ONE group, so "
                         "each app uses exactly one stream of its range. "
                         "tenant = every simulated user (tenant) gets its own cache_salt, chosen "
                         "so the app's tenants spread evenly over the app's stream range, and the "
                         "adapter reads each key's own salt (fdp_hint_source=cache_salt) -- per "
                         "key, so a store batch mixing users is still placed by owner. Also valid "
                         "with --fs-streams 0, giving a conventional arm on identical traces. "
                         "pool = jensen's raw_block arms (per-application object-hash pools): "
                         "every object is hashed onto one of the app's OWN n streams and every "
                         "write carries a stream. "
                         "mix = the original 217 raw_block arms' placement: every object is hashed onto one "
                         "of ALL apps' stream buckets (126); a bucket in the app's own range "
                         "goes to that stream, any other bucket is written with NO directive "
                         "(default placement) -- so an app with n streams directs ~n/126 of its "
                         "writes, exactly as raw_block's cache_salt_prefix does. "
                         "cache_salt = legacy per-object rotation through the controller-wide "
                         "hint (effectively random). none = no hint.")
    ap.add_argument("--fs-odirect", default="true", choices=["true", "false"],
                    help="fs only: open data files O_DIRECT (default true). The FS adapter falls "
                         "back to buffered I/O for any write whose length is not a multiple of "
                         "the FS block size, so this is a request, not a guarantee.")
    ap.add_argument("--mkfs", default="true", choices=["true", "false"],
                    help="fs only: let the runner discard the drive and mkfs.xfs it before the "
                         "arm. false reuses whatever is already mounted at --base-dir, which is "
                         "only valid for continuing the SAME arm -- a second arm starting on a "
                         "dirty drive measures how the first one packed it.")
    ap.add_argument("--serial", default="",
                    help="expected drive serial. The runner refuses to touch a drive whose serial "
                         "does not match, because nvme numbering is not stable across reboots and "
                         "the run starts by erasing the target.")
    a = ap.parse_args()

    if a.region_frac is None:
        a.region_frac = 0.90 if a.l2 == "fs" else 0.93
    if not 0.5 <= a.l2_evict_watermark < 1.0:
        raise SystemExit("--l2-evict-watermark must be in [0.5, 1.0)")
    if not 0.0 < a.l2_evict_ratio < 1.0:
        raise SystemExit("--l2-evict-ratio must be in (0, 1)")
    if a.lustre:
        if a.l2 != "fs":
            raise SystemExit("--lustre needs --l2 fs")
        if a.fs_streams < 0:
            raise SystemExit("--lustre: pass --fs-streams explicitly (Lustre cannot report the "
                             "OST drives' stream count); 0 = conventional arm")
        if a.fs_streams and a.fs_stream_base + a.fs_streams - 1 > a.fs_stream_limit:
            raise SystemExit("--fs-stream-base %d + --fs-streams %d exceeds stream id %d"
                             % (a.fs_stream_base, a.fs_streams, a.fs_stream_limit))
        if a.base_dir and os.path.ismount(a.base_dir.rstrip("/") or "/"):
            raise SystemExit("--lustre: --base-dir must be a directory INSIDE the mounted "
                             "filesystem, not its mount point (%s)" % a.base_dir)
        a.mkfs = "false"
    if a.fs_stream_base < 1:
        raise SystemExit("--fs-stream-base must be >= 1")
    if a.l2 == "fs":
        if not a.base_dir:
            raise SystemExit("--l2 fs needs --base-dir (the mount point the run owns)")
        if not os.path.isabs(a.base_dir):
            raise SystemExit("--base-dir must be an absolute path, got %r" % a.base_dir)
        if a.base_dir.rstrip("/") in ("", "/", "/mnt", "/home", "/var", "/tmp", "/usr", "/etc"):
            raise SystemExit("refusing --base-dir %r: the runner formats and mounts this path"
                             % a.base_dir)

    if a.lustre:
        char = block = ctrl = nsid = ""
    elif not a.device:
        raise SystemExit("--device is required (or --lustre on a filesystem client)")
    else:
        char, block, ctrl, nsid = device_nodes(a.device)
    if a.check_device:
        return check_device(a.device, char, block, ctrl)

    # Resolve --fdp-ids. A conventional drive, or the block node of any drive, cannot carry a
    # placement directive at all, so the conventional path is the only possible answer and the
    # caller should not have to say so.
    # ``a.fdp_ids`` is the placement budget the planner divides between the apps. On raw_block
    # those are NVMe placement identifiers carried on each write; on fs they are filesystem write
    # streams set per file by ioctl. The division is the same either way, so both land here.
    if a.l2 == "fs":
        if a.fs_streams >= 0:
            a.fdp_ids = a.fs_streams
            fdp_why = "set explicitly"
        else:
            hw = device_write_streams(block)
            if hw <= XFS_RSVD_WRITE_STREAMS:
                a.fdp_ids = 0
                fdp_why = ("%s reports %d write streams, not enough after XFS reserves %d"
                           % (block, hw, XFS_RSVD_WRITE_STREAMS))
            else:
                a.fdp_ids = hw - XFS_RSVD_WRITE_STREAMS
                fdp_why = ("drive reports %d write streams, XFS reserves %d for log+metadata"
                           % (hw, XFS_RSVD_WRITE_STREAMS))
        # Ids are 1-based and an out-of-range id is refused by the kernel and then silently
        # ignored by the adapter, so cap the budget at what a file may actually be given.
        # Skipped under --plan-only: a preflight runs BEFORE precond reconfigures the drive, so
        # the live count is whatever the previous arm left (10 handles after an 8-stream arm
        # refused the 14-stream plan on .169). The real arm checks here after precond, and
        # run_longrun.sh checks again after mkfs with check_write_streams --require.
        hw_now = 0 if (a.lustre or a.plan_only) else device_write_streams(block)
        if hw_now and a.fdp_ids > hw_now - XFS_RSVD_WRITE_STREAMS:
            raise SystemExit(
                "--fs-streams %d exceeds what XFS can hand to a file on %s: the drive reports %d "
                "streams and XFS keeps %d for its log and metadata, so the highest usable id is "
                "%d. An out-of-range id makes the ioctl fail with EINVAL and the adapter then "
                "writes to the DEFAULT stream without erroring -- the run would look like an FDP "
                "arm and behave like a conventional one."
                % (a.fdp_ids, block, hw_now, XFS_RSVD_WRITE_STREAMS,
                   hw_now - XFS_RSVD_WRITE_STREAMS))
        if a.fdp_ids > 0 and a.fs_hint_mode == "none":
            raise SystemExit("--fs-hint-mode none leaves every write on the default stream; pass "
                             "--fs-streams 0 if a conventional arm is what you want")
    elif a.fdp_ids < 0:
        if not a.device.startswith("/dev/ng"):
            a.fdp_ids, fdp_why = 0, "block node -- no placement directive is possible"
        else:
            avail = drive_placement_ids(char, ctrl)
            if avail <= 0:
                a.fdp_ids, fdp_why = 0, "drive reports no usable FDP configuration"
            else:
                a.fdp_ids = avail
                fdp_why = "drive exposes %d usable placement identifiers" % avail
    else:
        fdp_why = "set explicitly"
    if a.namespace_gib > 0:
        ns_bytes = int(a.namespace_gib * GiB)
    elif a.lustre:
        ns_bytes = 0     # sized from statvfs of the mounted filesystem below
    else:
        try:
            ns_bytes = namespace_bytes(block)
        except Exception as e:
            raise SystemExit("could not read %s (%s: %s).\nPass --namespace-gib to plan without "
                             "the device." % (block, type(e).__name__, e))
    if a.l2 == "raw_block" and a.fdp_ids > 0 and not a.device.startswith("/dev/ng"):
        raise SystemExit("--fdp-ids %d needs the CHAR node (%s); FDP requires io_uring_cmd. "
                         "Drop the flag to run conventional on this node." % (a.fdp_ids, char))
    if a.l2 == "fs" and not a.lustre and a.device.startswith("/dev/ng"):
        raise SystemExit("--l2 fs writes through a filesystem, so it needs the BLOCK node (%s), "
                         "not the char node %s." % (block, a.device))

    import yaml
    man = yaml.safe_load(open(MANIFEST))
    maxobj = {os.path.basename(t["trace_path"])[:-4]:
              t["trace_stats"]["estimated_max_object_bytes"] for t in man["traces"]}
    available = sorted(maxobj)
    apps = available if a.apps == "all" else _expand(a.apps, str)
    for x in apps:
        if x not in maxobj:
            raise SystemExit("unknown app %r; available:\n  %s" % (x, "\n  ".join(available)))
    weights = _expand(a.region_weights, float) if a.region_weights else []
    if weights and len(weights) != len(apps):
        raise SystemExit("--region-weights has %d entries for %d --apps instances"
                         % (len(weights), len(apps)))
    if any(w <= 0 for w in weights):
        raise SystemExit("--region-weights must all be > 0")

    uniq = sorted(set(apps))
    print("scanning %d source traces ..." % len(uniq), file=sys.stderr)
    scanned = {x: scan(os.path.join(TRACES, x + ".lct")) for x in uniq}
    base = [scanned[x] for x in apps]
    slot = [maxobj[x] + 4096 for x in apps]

    # WHAT THE REGIONS ARE A SHARE OF.
    #
    # raw_block owns the namespace, so the namespace size is the capacity. An fs run owns a
    # filesystem, which is smaller: XFS spends space on its log, inodes and allocation metadata,
    # and none of that is visible in the namespace size. Measuring the mounted filesystem instead
    # is the difference between a plan that fits and one that fills the disk -- and a full
    # filesystem is not a soft failure here, stores start failing with ENOSPC and the replay
    # stops reproducing the recording.
    fs_total = fs_free = 0
    if a.lustre and not a.namespace_gib:
        # The filesystem the base dir lives in (the dir itself may not exist yet).
        d = a.base_dir
        while not os.path.isdir(d):
            d = os.path.dirname(d)
        st = os.statvfs(d)
        fs_total = st.f_blocks * st.f_frsize
        fs_free = st.f_bavail * st.f_frsize
        ns_bytes = fs_total
    elif a.l2 == "fs" and not a.lustre and os.path.ismount(a.base_dir):
        st = os.statvfs(a.base_dir)
        fs_total = st.f_blocks * st.f_frsize
        fs_free = st.f_bavail * st.f_frsize
    if not (fs_total or ns_bytes):
        raise SystemExit("no capacity: %s is not on a mounted filesystem; pass --namespace-gib"
                         % a.base_dir)
    capacity = fs_total or ns_bytes
    region_total = int(capacity * a.region_frac)

    def plan(tenants):
        ws_obj = [base[i][0] * tenants for i in range(len(apps))]
        ws_b = [ws_obj[i] * slot[i] for i in range(len(apps))]
        share = weights or ws_b
        tot_share = sum(share)
        spans, slots = [], []
        for i in range(len(apps)):
            span = int(region_total * share[i] / tot_share)
            span = (span // slot[i]) * slot[i]
            spans.append(span)
            slots.append(span // slot[i])
        # raw_block only: a slot floor per instance. RawBlockCore refuses a store when no slot is
        # free ("no free slot available"), and L2 eviction starts at the watermark and frees only
        # eviction_ratio of the slots, so the headroom when it fires is (1 - watermark) x slots.
        # At 0.97 that is 3.5 slots for a 118-slot region, below one store batch (8-14 objects):
        # on the 2026-11-21 smoke that instance aborted a generation every ~40 s. The floor
        # gives about 30 free slots (2x the largest batch seen) and is paid for by the larger
        # instances in proportion to their size -- under 3% of the largest. fs keeps the
        # published split unchanged (file eviction has no such limit; 0 aborts on both smokes).
        # Per instance the floor is also the SafeReader contract: the slots still free at
        # the eviction trigger must hold one whole admission burst (tenants x the app's burst).
        if a.l2 == "raw_block":
            mins = [max(a.raw_min_slots,
                        minimum_l2_slots(max(1, base[i][3] * tenants), a.l2_evict_watermark))
                    for i in range(len(apps))]
            need = [max(0, mins[i] - slots[i]) * slot[i] for i in range(len(apps))]
            deficit = sum(need)
            if deficit:
                donors = [i for i in range(len(apps)) if not need[i]]
                pool = sum(spans[i] - mins[i] * slot[i] for i in donors)
                if pool < deficit:
                    raise SystemExit("raw_block slot floors (min slots %s) do not fit in the "
                                     "region; lower --l2-evict-watermark or the tenants"
                                     % mins)
                for i in range(len(apps)):
                    if need[i]:
                        spans[i] = mins[i] * slot[i]
                    else:
                        cut = deficit * (spans[i] - mins[i] * slot[i]) / pool
                        spans[i] -= -(-int(cut) // slot[i]) * slot[i]   # round the cut UP
                    slots[i] = spans[i] // slot[i]
                assert sum(spans) <= region_total
        return ws_obj, ws_b, spans, slots

    tenants = a.tenants
    if a.oversubscribe > 0:
        if a.oversubscribe <= 1.0:
            raise SystemExit("--oversubscribe must exceed 1.0; at or below it no slot is ever "
                             "recycled, nothing is invalidated and device WAF stays 1.000")
        lo, hi = 1, 4096
        while lo < hi:                       # smallest tenant count reaching the target ratio
            mid = (lo + hi) // 2
            wo, _, _, sl = plan(mid)
            if sum(sl) and sum(wo) / sum(sl) >= a.oversubscribe:
                hi = mid
            else:
                lo = mid + 1
        tenants = lo
    ws_obj, ws_b, spans, slots = plan(tenants)
    contracts = []
    if a.l2 == "raw_block":
        for i in range(len(apps)):
            burst = max(1, base[i][3] * tenants)
            trig = l2_trigger_slots(slots[i], a.l2_evict_watermark)
            if slots[i] - trig < burst:
                raise SystemExit("inst%d %s: %d slots leave %d free at the %.2f trigger, below its "
                                 "admission burst %d -- SafeReader would stall"
                                 % (i, apps[i], slots[i], slots[i] - trig, a.l2_evict_watermark, burst))
            contracts.append(dict(
                max_slots=slots[i], trigger_slots=trig, free_slots_at_trigger=slots[i] - trig,
                max_admission_burst_keys=burst,
                minimum_safe_slots=minimum_l2_slots(burst, a.l2_evict_watermark),
                trigger_watermark=a.l2_evict_watermark, eviction_ratio=a.l2_evict_ratio,
                nominal_post_eviction_fraction=a.l2_evict_watermark * (1 - a.l2_evict_ratio),
                admission_guard="SafeReader: charge every reservation; drain before refreshing "
                                "free-slot budget",
                eviction_poll_seconds=1))
        print("raw_block admission contract OK: %d instances, free slots at trigger / burst: %s"
              % (len(apps), " ".join("%d/%d" % (c["free_slots_at_trigger"],
                                                c["max_admission_burst_keys"]) for c in contracts)))
    vol_b = [base[i][1] * tenants * slot[i] for i in range(len(apps))]
    tot_vol = sum(vol_b)
    over = sum(ws_obj) / sum(slots) if sum(slots) else float("inf")

    nids = []
    share_bin = None            # app index -> stream bin, only when sharing
    spread_all = bool(getattr(a, "fs_spread_all", False))
    if spread_all:
        if a.l2 != "fs" or a.fdp_ids <= 0 or a.fs_hint_mode != "pool" or a.fs_share_streams:
            raise SystemExit("--fs-spread-all needs --l2 fs, an FDP budget (--fs-streams N > 0), "
                             "--fs-hint-mode pool, and no --fs-share-streams")
        nids = [a.fdp_ids] * len(apps)
        print("  stream spread: every one of %d apps on ALL %d streams (ids %d..%d), "
              "object hash, no grouping"
              % (len(apps), a.fdp_ids, a.fs_stream_base, a.fs_stream_base + a.fdp_ids - 1))
    elif 0 < a.fdp_ids < len(apps) and a.fs_share_streams:
        # Pack applications onto the streams largest-volume-first, each onto the stream holding
        # the fewest bytes so far. Deterministic, and it keeps one stream from taking half the
        # writes just because the app order happens to put the big ones together.
        share_bin = [0] * len(apps)
        load = [0] * a.fdp_ids
        for i in sorted(range(len(apps)), key=lambda k: -vol_b[k]):
            b = min(range(a.fdp_ids), key=lambda k: load[k])
            share_bin[i] = b
            load[b] += vol_b[i]
        used = len(set(share_bin))
        if used != a.fdp_ids:
            raise SystemExit("stream sharing left %d of %d streams unused; refusing a plan that "
                             "does not use the budget it was given" % (a.fdp_ids - used, a.fdp_ids))
        nids = [1] * len(apps)
        print("  stream sharing: %d apps on %d streams (ids %d..%d), LPT by write volume"
              % (len(apps), a.fdp_ids, a.fs_stream_base, a.fs_stream_base + a.fdp_ids - 1))
        for b in range(a.fdp_ids):
            mates = [i for i in range(len(apps)) if share_bin[i] == b]
            print("    stream %-4d %7.0f GiB  %s"
                  % (a.fs_stream_base + b, load[b] / GiB,
                     ", ".join(apps[i] for i in mates)))
    elif 0 < a.fdp_ids < len(apps):
        # Fewer ids than apps would leave some apps with ZERO streams: their writes silently go
        # to the default stream (and tenant salting divides by zero). Refuse instead.
        raise SystemExit(
            "only %d placement ids/write streams (%s) for %d apps: every app needs at least one. "
            "Check `cat /sys/block/%s/queue/max_write_streams` (expect 128 on this drive), pass "
            "--fs-streams N with N >= %d, fewer --apps, or --fs-streams 0 for a conventional arm."
            % (a.fdp_ids, fdp_why, len(apps), os.path.basename(block), len(apps)))
    # Volume-proportional split -- only when every app gets streams of its own. It used to run
    # unconditionally, so a SHARING plan (nids = [1]*apps, set above) was overwritten here and
    # then trimmed to sum to the budget, which drove apps to 0 streams: 8 streams for 15 apps
    # came out as ranges like "8..7", and run_longrun.sh refused the arm ("use_fdp with no
    # streams") only after precond had already erased the drive.
    if a.fdp_ids > 0 and share_bin is None and not spread_all:
        nids = [max(1, round(a.fdp_ids * b / tot_vol)) for b in vol_b]
        while sum(nids) > a.fdp_ids:
            nids[max(range(len(apps)), key=lambda k: nids[k])] -= 1
        while sum(nids) < a.fdp_ids:
            nids[max(range(len(apps)), key=lambda k: vol_b[k] / nids[k])] += 1
    # The invariant every FDP plan must meet, checked here because this point is reached by
    # --plan-only as well, so a preflight sees a broken allocation instead of the arm finding it
    # after the erase: each app has >= 1 stream, and the plan uses exactly the budget's ids.
    if a.fdp_ids > 0:
        if len(nids) != len(apps) or min(nids) < 1:
            raise SystemExit("stream allocation gives an app no stream: %s" % nids)
        if share_bin is not None:
            used_ids = set(share_bin)
        elif spread_all:
            used_ids = set(range(nids[0])) if len(set(nids)) == 1 else set()
        else:
            used_ids = set(range(sum(nids)))
        if sorted(used_ids) != list(range(a.fdp_ids)):
            raise SystemExit("stream allocation uses %d distinct ids, budget is %d: %s"
                             % (len(used_ids), a.fdp_ids, nids))
        print("  stream allocation OK: %d apps, %d ids, per-app %s%s"
              % (len(apps), a.fdp_ids, nids, " (shared)" if share_bin is not None else ""))

    l1 = [min(a.l1_max_gib, max(2.0, ws_b[i] / GiB / a.l1_divisor)) for i in range(len(apps))]
    # In-flight floor. See scan(): below this the replay deadlocks with L1 full of
    # reservations whose finishes it can never reach. Measured before this floor existed:
    # tau2_telecom with L1 5.5 GiB and cached_wildclaw with 12.2 GiB both sat at 98-100%
    # L1, zero locks, nothing pending, and zero bytes on disk for the whole arm.
    l1_raised = []
    for i in range(len(apps)):
        floor = base[i][2] * tenants * slot[i] / GiB * a.l1_inflight_margin
        if floor > l1[i]:
            l1_raised.append((apps[i], l1[i], floor, base[i][2] * tenants))
            l1[i] = floor
    # kv40d (2026-12-01): KV40D_L1_GIB="app=GiB,..." sets L1 per instance explicitly. A 40d
    # lookup read-locks the whole retained prompt (up to ~137 GB at 144 KiB/token), so L1 must
    # hold the model's largest prompt; the working-set rule above is far too small.
    _ov = dict(x.split("=") for x in os.environ.get("KV40D_L1_GIB", "").split(",") if "=" in x)
    for i, x in enumerate(apps):
        for pat, gib in _ov.items():
            if pat in x:
                l1[i] = float(gib)

    print("=" * 118)
    if a.lustre:
        print("CLIENT   shared filesystem at %s (no local device; counters sampled on the "
              "storage servers)" % a.base_dir)
    else:
        print("DEVICE   %s   (char %s, block %s, controller %s)" % (a.device, char, block, ctrl))
    print("         namespace %.1f GiB   regions %.1f GiB (%.0f%%)   metadata reserve %.0f MiB"
          % (ns_bytes / GiB, sum(spans) / GiB, 100 * sum(spans) / ns_bytes,
             len(apps) * a.meta_per_instance_mib))
    if a.l2 == "fs":
        fsname = "Lustre" if a.lustre else "XFS"
        mode = ("%s on %s, %d write streams %d..%d (hint=%s)"
                % (fsname, a.base_dir, a.fdp_ids, a.fs_stream_base,
                   a.fs_stream_base + a.fdp_ids - 1, a.fs_hint_mode) if a.fdp_ids
                else "%s on %s, CONVENTIONAL (no write-stream directive)" % (fsname, a.base_dir))
    else:
        mode = ("FDP, %d placement identifiers" % a.fdp_ids if a.fdp_ids
                else "CONVENTIONAL, no placement directive")
    print("MODE     %s   [%s]" % (mode, fdp_why))
    print("SCALE    %d apps x %d sessions = %d concurrent tenants%s"
          % (len(apps), tenants, len(apps) * tenants,
             "   [solved for oversubscribe=%.2f]" % a.oversubscribe if a.oversubscribe else ""))
    lo = a.l2_evict_watermark * (1 - a.l2_evict_ratio)
    print("EVICT    each app holds %.0f-%.0f%% of its share (watermark %.2f, ratio %.2f): "
          "about %.0f-%.0f GiB on disk once every app is full"
          % (100 * lo, 100 * a.l2_evict_watermark, a.l2_evict_watermark, a.l2_evict_ratio,
             lo * region_total / GiB, a.l2_evict_watermark * region_total / GiB))
    print("STOP     free blocks <= %d%%%s" % (a.stop_free_pct,
          "  OR host >= %.0f GiB" % a.stop_host_gib if a.stop_host_gib else ""))
    print("-" * 118)
    idcol = "strms" if a.l2 == "fs" else "ids"
    # Relative data lifetime = region / write volume, normalised to the shortest. Exact for
    # instances of the same trace (equal rates); a volume-per-pass proxy across different traces.
    life = [spans[i] / vol_b[i] if vol_b[i] else 0.0 for i in range(len(apps))]
    life_min = min([x for x in life if x > 0] or [1.0])
    print("%-32s %8s %8s %9s %9s %7s %5s %9s %7s %9s %6s"
          % ("app", "sessions", "obj MiB", "distinct", "slots", "over x", idcol, "vol GiB",
             "L1 GiB", "regionGiB", "life x"))
    for i, x in enumerate(apps):
        print("%-32s %8d %8.0f %9d %9d %7.2f %5s %9.0f %7.1f %9.0f %6.1f"
              % (x[:32], tenants, slot[i] / 2**20, ws_obj[i], slots[i],
                 ws_obj[i] / slots[i] if slots[i] else float("inf"),
                 nids[i] if nids else "-", vol_b[i] / GiB, l1[i], spans[i] / GiB,
                 life[i] / life_min))
    print("-" * 118)
    print("%-32s %8d %8s %9d %9d %7.2f %5s %9.0f %7.0f"
          % ("TOTAL", len(apps) * tenants, "", sum(ws_obj), sum(slots), over,
             (len(set(share_bin)) if share_bin is not None
              else (sum(nids) if nids else "-")), tot_vol / GiB, sum(l1)))
    print()
    print("host writes per pass %.2f TiB   working set %.0f GiB   OVERSUBSCRIPTION %.2fx"
          % (tot_vol / 2**40, sum(ws_b) / GiB, over))
    if a.fresh_kv:
        # Upper-bound-ish estimate: one sample per recorded finish_write group per tenant.
        fresh_b = []
        for x in apps:
            g, mean, ob = fresh_estimate(os.path.join(TRACES, x + ".lct"))
            fresh_b.append(g * tenants * mean * ob)
        print("FRESH    +%.2f TiB of NEW pseudorandom KV per pass on top of the replay (%.1f TiB "
              "total/pass), each object read back twice; expected, not a hard volume"
              % (sum(fresh_b) / 2**40, (tot_vol + sum(fresh_b)) / 2**40))
    warn = []
    fatal = []
    if a.l2 == "fs":
        reserve = _fs_reserve(capacity, a.fs_reserve_frac)
        planned = sum(spans)
        if fs_total:
            room = fs_free if not _mkfs_planned(a) else fs_total
            what = ("free space on the mounted filesystem" if not _mkfs_planned(a)
                    else "the mounted filesystem")
            print("FS       %.1f GiB total, %.1f GiB free at %s   (plan %.1f GiB + %.1f GiB "
                  "reserve)" % (fs_total / GiB, fs_free / GiB, a.base_dir, planned / GiB,
                                reserve / GiB))
            if planned + reserve > room:
                fatal.append(
                    "the plan needs %.1f GiB plus %.1f GiB of overshoot headroom, but %s is only "
                    "%.1f GiB. L2 eviction is periodic and usage overshoots its cap before being "
                    "pulled back; when the filesystem fills, stores fail with ENOSPC and the "
                    "replay silently stops being faithful. Lower --region-frac."
                    % (planned / GiB, reserve / GiB, what, room / GiB))
        else:
            print("FS       %s is not mounted yet; sized against the namespace (%.1f GiB). XFS "
                  "overhead is not counted here -- the runner re-checks after mkfs."
                  % (a.base_dir, ns_bytes / GiB))
            if planned + reserve > ns_bytes:
                fatal.append("the plan needs %.1f GiB plus %.1f GiB headroom, more than the %.1f "
                             "GiB namespace" % (planned / GiB, reserve / GiB, ns_bytes / GiB))
    if over <= 1.0 and a.fresh_kv:
        print("note: static oversubscription %.2f counts the recorded working set only; the "
              "fresh-KV stream keeps adding NEW unique objects, so the caps still fill and "
              "evict" % over)
    elif over <= 1.0:
        warn.append("oversubscription %.2f <= 1.0: no slot is ever recycled, nothing is "
                    "invalidated, device WAF will read exactly 1.000" % over)
    if sum(l1) > 0.6 * (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / GiB:
        warn.append("total L1 %.0f GiB is a large share of system RAM" % sum(l1))
    # run_longrun.sh starts L1 eviction at 50% occupancy (--eviction-trigger-watermark 0.5), so
    # finished objects are pushed out of L1 once it is half full. An app only "stops writing
    # once cached" if its whole working set fits under that line; a larger L1 that merely has
    # room for the in-flight peak still churns.
    L1_RETAIN = 0.5
    for i, x in enumerate(apps):
        if ws_b[i] / GiB <= l1[i] * L1_RETAIN:
            warn.append("%s: working set %.1f GiB fits inside its %.1f GiB L1 -- it will stop "
                        "writing once cached" % (x, ws_b[i] / GiB, l1[i]))
    for app_name, was, now, objs in l1_raised:
        print("   L1 %-30s %6.1f -> %6.1f GiB  (holds %d concurrent in-flight reservations)"
              % (app_name[:30], was, now, objs))
    for w in warn:
        print("!! %s" % w)
    for f in fatal:
        print("!! REFUSING: %s" % f)
    if fatal:
        return 2
    if a.plan_only:
        return 0 if not any("<= 1.0" in w for w in warn) else 1

    trace_dir = a.trace_dir or os.path.join(a.outdir, "traces-%s" % a.name)
    cfg_family = "wl%s" % a.name.lower().replace("-", "")

    plan_path = os.path.join(a.outdir, "%s-plan.json" % a.name)
    os.makedirs(a.outdir, exist_ok=True)
    json.dump(dict(device=a.device, char=char, block=block, ctrl=ctrl,
                   namespace_bytes=ns_bytes, apps=apps, tenants=tenants,
                   instances=len(apps), total_tenants=len(apps) * tenants,
                   fdp_ids=a.fdp_ids, placement_ids_per_app=nids,
                   slot_bytes=slot, region_bytes=spans, slots=slots,
                   working_set_objects=ws_obj, volume_bytes=vol_b,
                   oversubscription=over, l1_gib=l1,
                   stop_free_pct=a.stop_free_pct, stop_host_gib=a.stop_host_gib,
                   l2=a.l2, base_dir=a.base_dir if a.l2 == "fs" else "",
                   fs_hint_mode=a.fs_hint_mode if a.l2 == "fs" else "",
                   streams_per_app=nids if a.l2 == "fs" else [],
                   l2_evict_watermark=a.l2_evict_watermark, l2_evict_ratio=a.l2_evict_ratio,
                   region_weights=weights),
              open(plan_path, "w"), indent=1)
    print("\nplan written to %s" % plan_path)

    # ---- build per-app traces -------------------------------------------------------------
    # One instance per app, `tenants` sessions inside it, round-robined so every session is in
    # flight at once. Salts carry the FDP bucket: a salt WITHOUT ':' maps to no bucket at all and
    # the adapter then issues no directive regardless of fdp_placement_ids.
    os.makedirs(trace_dir, exist_ok=True)
    # Does anything downstream read the salt to place a write?  raw_block buckets on the salt
    # prefix; the fs adapter places by hashing the FDP hint instead, so there a salt is only key
    # identity -- and clone_real_trace.py already gives each tenant distinct keys by rehashing.
    salt_selects_placement = bool(nids) and a.l2 == "raw_block"
    app_salts = []
    for i in range(len(apps)):
        n = nids[i] if nids else 1
        if share_bin is not None:
            # Shared streams: the bucket NAME must identify the stream, not the application,
            # or two apps meant to share one stream ask for two buckets. raw_block maps bucket
            # -> placement id and hands out ids first-come from the list it was given, so with
            # 15 app-named buckets and 8 ids, 7 buckets would get no directive at all (one
            # warning, ever) and write to the DEFAULT stream -- silently turning most of a
            # "FDP-8" arm conventional. Naming the bucket after the bin keeps buckets == ids.
            app_salts.append(["s%03d:t" % share_bin[i]])
        else:
            app_salts.append(["b%03d_%02d:t" % (i, j) for j in range(n)])
    all_salts = [x for lst in app_salts for x in lst]

    # Salting is baked into the trace files, so traces built under one salting cannot serve
    # another: refuse a silent mix rather than replay stale keys.
    salt_mode = ("tenant" if a.l2 == "fs" and a.fs_hint_mode == "tenant"
                 else "mix" if a.l2 == "fs" and a.fs_hint_mode == "mix"
                 else "pool" if a.l2 == "fs" and a.fs_hint_mode == "pool"
                 else "rotate-cache_salt" if a.l2 == "fs" and a.fs_hint_mode == "cache_salt"
                 else "none" if a.l2 == "fs" else "raw_block")
    marker = os.path.join(trace_dir, ".salt_mode")
    if a.l2 == "fs":
        old_mode = open(marker).read().strip() if os.path.exists(marker) else None
        has_traces = any(os.path.exists(os.path.join(trace_dir, "T-%d.lct" % i))
                         for i in range(len(apps)))
        if has_traces and not a.rebuild_traces and old_mode != salt_mode:
            raise SystemExit("%s holds traces salted as %r but this plan needs %r; pass "
                             "--rebuild-traces or choose a new --name"
                             % (trace_dir, old_mode or "none (pre-marker)", salt_mode))
    tenant_salts = []
    if a.l2 == "fs" and a.fs_hint_mode == "tenant":
        for i in range(len(apps)):
            tenant_salts.append(balanced_tenant_salts(i, tenants, nids[i] if nids else 1))
    mix_salts = []
    if a.l2 == "fs" and a.fs_hint_mode == "mix":
        if not nids:
            raise SystemExit("--fs-hint-mode mix needs write streams; its conventional "
                             "counterpart is a plain --fs-streams 0 arm")
        # One entry per bucket of the WHOLE drive, in id order, like raw_block's all_salts.
        # Own buckets carry a salt the adapter hashes onto exactly that stream; foreign buckets
        # carry no salt, so those writes get no directive -- raw_block's "more buckets than
        # registered placement ids" fallback.
        for i in range(len(apps)):
            own = balanced_tenant_salts(i, nids[i], nids[i])   # offset k -> stream start+k
            row = []
            for j in range(len(apps)):
                row.extend(own if j == i else [NO_SALT] * nids[j])
            mix_salts.append(row)

    jobs = []
    for i, app in enumerate(apps):
        out = os.path.join(trace_dir, "T-%d.lct" % i)
        if os.path.exists(out) and not a.rebuild_traces:
            continue
        if a.l2 == "fs":
            # cache_salt hint mode needs one salt per stream this app owns; tenant mode needs one
            # per tenant; every other fs mode leaves the recorded salt alone.
            # pool: the app's own n bucket salts, one picked per object by clone_real_trace.py's
            # hash -- jensen's "per-application object-hash pools".
            salt = ",".join(app_salts[i]) if a.fs_hint_mode in ("cache_salt", "pool") else ""
        else:
            # Each instance rotates over ITS OWN buckets only.
            #
            # It used to rotate over all_salts -- every bucket on the drive -- while its config
            # registers only its own slice of placement ids. RawBlockL2Adapter assigns ids to
            # buckets first-come and returns None for every bucket past the end of its list, so
            # an app holding 27 of 126 ids placed roughly 27/126 of its writes and sent the rest
            # to the default stream with a single warning. A one-stream app placed 1/126. That
            # makes an "FDP" arm mostly conventional, which is not a stream-count experiment.
            #
            # The original intent is kept available: --raw-mix-all-buckets restores it, for
            # measuring the shared-MP-server first-come behaviour on purpose.
            salt = ",".join(all_salts if (salt_selects_placement and a.raw_mix_all_buckets)
                            else app_salts[i])
        jobs.append((i, app, out, salt))
    if jobs:
        print("building %d traces (%d sessions each) in %s ..." % (len(jobs), tenants, trace_dir))
        procs = []
        for i, app, out, salt in jobs:
            salt_opt = (["--cache-salt-per-tenant", ",".join(tenant_salts[i])] if tenant_salts
                        else ["--cache-salt-rotate", ",".join(mix_salts[i])] if mix_salts
                        else ["--cache-salt-rotate", salt])
            procs.append((i, subprocess.Popen(
                [sys.executable, os.path.join(ROOT, "bench", "clone_real_trace.py"),
                 "--src", os.path.join(TRACES, app + ".lct"), "--out", out,
                 "--summary", out[:-4] + ".json",
                 "--tenants", str(tenants), "--tenant-offset", str(i * tenants), "--interleave",
                 *salt_opt,
                 "--writes-only", *([] if a.replay_reads else ["--drop-prefetch"]),
                 "--drop-unfinished-reserves",
                 "--time-step", "0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)))
        for i, pr in procs:
            err = pr.communicate()[1]
            if pr.returncode != 0:
                raise SystemExit("trace build failed for %s:\n%s"
                                 % (apps[i], (err or b"").decode()[:400]))
        print("  traces built")
    if a.l2 == "fs":
        with open(marker, "w") as f:
            f.write(salt_mode + "\n")

    # ---- adapter configs ------------------------------------------------------------------
    meta_b = a.meta_per_instance_mib << 20
    off = len(apps) * meta_b
    base_id = a.fs_stream_base if a.l2 == "fs" else 1
    if spread_all:
        # Spread: every application gets the WHOLE range, so all slices coincide by design.
        id_start = [base_id] * len(apps)
    elif share_bin is not None:
        # Shared: two applications in the same bin get the SAME id, so the slices overlap by
        # design. A cumulative sum here would hand out 15 exclusive ids out of a budget of 8.
        id_start = [base_id + share_bin[i] for i in range(len(apps))]
    else:
        id_start, acc = [], base_id
        for _n in (nids or [0] * len(apps)):
            id_start.append(acc)
            acc += _n

    if a.l2 == "fs":
        # One directory per app under the mount point, sized by the same region split the
        # raw_block layout uses. max_capacity_gb is what makes the adapter evictable at all:
        # with no capacity the L2 eviction controller skips it, nothing is ever deleted, no file
        # is ever overwritten and device write amplification stays pinned at 1.000.
        for i, app in enumerate(apps):
            c = {"type": "fs",
                 "base_path": os.path.join(a.base_dir, "app%02d_%s" % (i, app)),
                 "use_odirect": a.fs_odirect == "true",
                 "max_capacity_gb": round(spans[i] / GiB, 3),
                 "eviction": {"eviction_policy": "LRU",
                              "trigger_watermark": a.l2_evict_watermark,
                              "eviction_ratio": a.l2_evict_ratio}}
            if nids:
                c.update(use_fdp=True,
                         fdp_stream_number=nids[i],
                         start_fdp_stream_id=id_start[i],
                         fdp_hint_source=("cache_salt" if a.fs_hint_mode in ("tenant", "mix", "pool")
                                          else "request_id"))
            else:
                c["use_fdp"] = False
            json.dump(c, open(os.path.join(ROOT, "results/e2e",
                                           "l2_%s_%d.json" % (cfg_family, i)), "w"), indent=1)
        print("configs written: results/e2e/l2_%s_{0..%d}.json" % (cfg_family, len(apps) - 1))
        if nids:
            print("  write streams: %s"
                  % ", ".join("%s=%d..%d" % (apps[i][:20], id_start[i],
                                             id_start[i] + nids[i] - 1)
                              for i in range(len(apps))))
        _write_arm_env(a, char, block, ctrl, cfg_family)
        return _launch(a, apps, vol_b, l1, trace_dir, cfg_family)

    base_cfg = json.load(open(os.path.join(ROOT, "results/e2e/l2_ccpol_0.json")))
    for i in range(len(apps)):
        c = dict(base_cfg)
        c.update(device_path=a.device, slot_bytes=slot[i],
                 meta_total_bytes=meta_b, meta_base_offset=i * meta_b,
                 data_base_offset=off, capacity_bytes=off + spans[i],
                 use_uring_cmd=a.device.startswith("/dev/ng"),
                 use_odirect=not a.device.startswith("/dev/ng"),
                 meta_magic="WL%06d" % i, meta_enable_periodic=False,
                 load_checkpoint_on_init=True,
                 # read by the harness's SafeReader (bench/replay_safety.py), not by LMCache
                 replay_peak_reserved_keys=max(1, base[i][2] * tenants),
                 replay_max_admission_burst_keys=contracts[i]["max_admission_burst_keys"],
                 replay_l2_capacity_contract=contracts[i],
                 eviction={"eviction_policy": "LRU",
                           "trigger_watermark": a.l2_evict_watermark,
                           "eviction_ratio": a.l2_evict_ratio})
        if nids:
            c.update(fdp_enabled=True,
                     fdp_placement_ids=list(range(id_start[i], id_start[i] + nids[i])),
                     fdp_data_placement_policy="cache_salt_prefix",
                     fdp_slot_reuse_policy="pid_affinity")
        else:
            c["fdp_enabled"] = False
            for k in ("fdp_placement_ids", "fdp_data_placement_policy", "fdp_slot_reuse_policy"):
                c.pop(k, None)
        off += spans[i]
        json.dump(c, open(os.path.join(ROOT, "results/e2e",
                                       "l2_%s_%d.json" % (cfg_family, i)), "w"), indent=1)
    print("configs written: results/e2e/l2_%s_{0..%d}.json" % (cfg_family, len(apps) - 1))
    _write_arm_env(a, char, block, ctrl, cfg_family)
    return _launch(a, apps, vol_b, l1, trace_dir, cfg_family)


def _expand(spec, conv):
    """'a*2,b' -> [a, a, b]: comma list where ITEM*N repeats an item N times."""
    out = []
    for x in (t.strip() for t in spec.split(",")):
        if not x:
            continue
        item, _, n = x.rpartition("*") if "*" in x else (x, "", "1")
        if not n.isdigit() or int(n) < 1:
            raise SystemExit("bad repeat count in %r" % x)
        out.extend([conv(item.strip())] * int(n))
    return out


def _fs_reserve(capacity, frac):
    """Bytes to keep out of the plan as overshoot headroom.

    A fraction, not a multiple of the cap: the overshoot is however much the replay writes while
    eviction catches up -- rate times lag -- so it scales with throughput, not with how large the
    caps are. The floor keeps a small test filesystem from being planned to the brim, but is
    itself capped at a fifth of the filesystem so it cannot swallow one whole.
    """
    return max(int(capacity * frac), min(8 * GiB, int(capacity * 0.2)))


def _mkfs_planned(a):
    """True when the runner will lay down a fresh filesystem before the arm."""
    return a.mkfs == "true"


def _write_arm_env(a, char, block, ctrl, cfg_family):
    """Record what the runner needs to know about the target, as a shell-sourceable file.

    The runner used to infer the device from the adapter config, which only worked because every
    config happened to carry a ``device_path``. An fs config names a directory instead, so the
    identity of the drive -- the thing the runner erases -- has to be stated explicitly. Keeping
    it in one file also means the serial guard, the mount point and the replay's hint mode cannot
    drift apart from the plan that produced them.
    """
    # results/e2e, NOT --outdir: the adapter configs the runner reads are written there
    # unconditionally, and the runner looks for the arm env beside them. Putting it in --outdir
    # (which run.sh sets to results/) left the runner with no arm env at all, and it then fell
    # back to reading device_path out of an fs config, which has none.
    e2e = os.path.join(ROOT, "results", "e2e")
    os.makedirs(e2e, exist_ok=True)
    path = os.path.join(e2e, "%s-arm.env" % a.name)
    with open(path, "w") as f:
        f.write("# written by fdp_workload.py -- consumed by run_longrun.sh\n")
        f.write("FDP_L2=%s\n" % a.l2)
        f.write("FDP_DEVICE=%s\n" % a.device)
        f.write("FDP_CHAR=%s\n" % char)
        f.write("FDP_BLK=%s\n" % block)
        f.write("FDP_CTRL=%s\n" % ctrl)
        f.write("FDP_CFG=%s\n" % cfg_family)
        f.write("FDP_WANT_SERIAL=%s\n" % a.serial)
        if a.l2 == "fs":
            f.write("FDP_LUSTRE=%d\n" % (1 if a.lustre else 0))
            f.write("FDP_STREAM_BASE=%d\n" % a.fs_stream_base)
            f.write("FDP_BASE_DIR=%s\n" % a.base_dir)
            f.write("FDP_MKFS=%s\n" % a.mkfs)
            # tenant mode places from each key's own salt inside the adapter; the replay must
            # not also push a controller-wide hint.
            f.write("FDP_HINT_MODE=%s\n" % ("none" if a.fs_hint_mode in ("tenant", "mix", "pool")
                                             else a.fs_hint_mode))
            f.write("FDP_STREAMS=%d\n" % a.fdp_ids)
            f.write("FDP_RESERVE_FRAC=%s\n" % a.fs_reserve_frac)
        f.write("FDP_FRESH_KV=%d\n" % (1 if a.fresh_kv else 0))
    print("arm env written to %s" % path)


def _launch(a, apps, vol_b, l1, trace_dir, cfg_family):
    """Hand the derived sizing to the runner and start the arm."""
    if a.no_run:
        print("\n--no-run: traces, configs and arm env are written; not launching.")
        return 0
    # Pass the sizing we already derived; the runner must not re-derive it from a layout that
    # only exists for one particular experiment.
    import math as _m
    passes = [max(1, _m.ceil(a.queue_tib * (1 << 40) / max(1, vol_b[i]))) for i in range(len(apps))]
    env = dict(os.environ)
    env["FDP_PASSES"] = ",".join(str(x) for x in passes)
    env["FDP_L1"] = ",".join("%.1f" % x for x in l1)
    env["FDP_ROOT"] = ROOT
    if a.lustre:
        env["FDP_RUNNER"] = "run_lustre.sh"
    cmd = ["bash", os.path.join(ROOT, "bench", "start_arm.sh"), a.name,
           os.path.join(trace_dir, "T-%d.lct"), str(len(apps)), cfg_family,
           str(a.queue_tib), str(a.stop_free_pct), str(a.stop_host_gib)]
    print("\nlaunching:\n  %s\n" % " ".join(cmd))
    print("  passes per instance: %s" % env["FDP_PASSES"])
    print("  L1 GiB per instance: %s\n" % env["FDP_L1"])
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    sys.exit(main())
