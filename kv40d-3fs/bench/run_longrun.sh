#!/usr/bin/env bash
# Run one LONG multi-application arm until the drive reaches the target free-block band.
#
#   run_longrun.sh <ARM> <TRACE-with-%d> <INSTANCES> <CFG-family> [PASSES] [TARGET_FREE_PCT]
#
# No preconditioning phase: the workload is the fill. 15 app categories x 48 tenants = 720
# tenants write into regions covering 93% of the namespace, so percent_free_blocks falls from
# ~96% under real recorded agentic traffic and every write past the fill point recycles a slot.
# The whole WAF curve is one continuous run. No fio.
#
# WHY THIS ONE DISCARDS AND run_pool_arm.sh MUST NOT. run_pool_arm.sh carries a hard "NEVER add
# --blk" warning because its arms write far less than the namespace: handing those a 96%-free
# drive guarantees a meaningless WAF of 1.0000. This arm is the opposite case -- it fills 93% of
# the drive itself -- so starting both arms from an identical discarded state is the only way to
# remove the run-order confound (arm 2 otherwise measures how arm 1 packed the LBAs, which alone
# reproduced sign disagreement across four earlier pairs).
set -euo pipefail

ARM="${1:?arm name}"
TRACE="${2:?trace pattern with %d}"
INST="${3:-15}"
CFG="${4:-lrapp}"
QUEUE_TIB="${5:-15}"   # per-instance queued work; every instance must outlast the arm
TARGET="${6:-7}"
TARGET_HOST_GIB="${7:-0}"   # 0 = stop on free blocks only; >0 = volume-matched stop
L1GB="${L1GB:-32}"

# Derive the folder from this script's own location so the tree can be moved.
ROOT="${FDP_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# Monitoring stack: fdp_grafana/ next to workloads/ (start it with fdp_grafana/monitor.sh).
# The exporter labels every sample with the contents of ARMFILE; the saver exports this arm's
# window from Prometheus into results/e2e/metrics/<ARM>/ periodically and at the end.
MON="${FDP_MONITOR_ROOT:-$(cd "$ROOT/.." && pwd)/fdp_grafana}"
[ -d "$MON/run" ] || MON=/opt/prior/fdp_grafana
ARMFILE="${FDP_ARMFILE:-$MON/run/arm.txt}"
[ -d "$(dirname "$ARMFILE")" ] || ARMFILE=/dev/null
export FDP_MONITOR_ROOT="$MON" FDP_E2E="${FDP_E2E:-$ROOT/results/e2e}"
export PROM_URL="${PROM_URL:-http://127.0.0.1:9090}"
# WHICH DRIVE THIS ARM OWNS.
#
# fdp_workload.py writes results/e2e/<ARM>-arm.env naming the device, the L2 backend, the mount
# point and the expected serial. Reading it here keeps the runner honest about the thing it is
# about to ERASE: the old code inferred the drive from the adapter config's ``device_path``,
# which an fs config does not have (it names a directory), and the serials were hardcoded to one
# lab machine, so moving the harness silently pointed the discard at whatever nvme2 happened to
# be on the new host.
ARMENV="$ROOT/results/e2e/${ARM}-arm.env"
FDP_L2=raw_block; FDP_BASE_DIR=""; FDP_MKFS=true; FDP_HINT_MODE=object_group_id; FDP_FRESH_KV=0
FDP_DEVICE=""; FDP_CHAR=""; FDP_BLK=""; FDP_CTRL=""; FDP_WANT_SERIAL=""
if [ -f "$ARMENV" ]; then
  # shellcheck disable=SC1090
  . "$ARMENV"
  echo "arm env: $ARMENV (L2=$FDP_L2 device=$FDP_DEVICE)"
else
  echo "no $ARMENV; falling back to the adapter config's device_path" >&2
  FDP_DEVICE=$(python3 -c "
import json, sys
c = json.load(open(sys.argv[1]))
d = c.get('device_path')
if not d:
    sys.exit('config %s is a %r adapter and names no device. The arm env should have supplied it; '
             're-run fdp_workload.py to regenerate it, or write %s by hand.'
             % (sys.argv[1], c.get('type', '?'), sys.argv[2]))
print(d)" "$ROOT/results/e2e/l2_${CFG}_0.json" "$ARMENV") || exit 1
fi
case "$FDP_DEVICE" in
  /dev/ng*|/dev/nvme*) : ;;
  *) echo "refusing: '$FDP_DEVICE' is not an NVMe namespace node" >&2; exit 1 ;;
esac
_base=$(basename "$FDP_DEVICE")
case "$_base" in
  ng*)   BLK="/dev/nvme${_base#ng}" ;;
  nvme*) BLK="/dev/$_base" ;;
esac
CTRL="/dev/$(echo "$(basename "$BLK")" | sed 's/n[0-9]*$//')"
[ -n "${FDP_CTRL:-}" ] && CTRL="$FDP_CTRL"
[ -n "${FDP_BLK:-}" ] && BLK="$FDP_BLK"
WANT_SERIAL="${FDP_WANT_SERIAL:-}"
# nvme0 is the OS drive on every machine this has run on, and a wrong target here is
# unrecoverable: the arm starts with a full-device discard.
case "$BLK" in
  /dev/nvme0n*) echo "refusing: $BLK is the OS drive" >&2; exit 1 ;;
esac
if [ -z "$WANT_SERIAL" ]; then
  echo "!! no expected serial for $BLK (pass --serial to fdp_workload.py)." >&2
  echo "   nvme numbering is not stable across reboots and this arm ERASES the target." >&2
  if [ "${FDP_ALLOW_NO_SERIAL:-0}" != "1" ]; then
    echo "   refusing; re-run with FDP_ALLOW_NO_SERIAL=1 to override." >&2; exit 1
  fi
fi
# The python that runs the replay. FDP_PY lets a host point at whatever interpreter has torch,
# msgspec and the rest -- a venv on an offline machine, a micromamba env here. The old hardcoded
# micromamba path silently made the harness unusable anywhere but one workstation.
PY="${FDP_PY:-python3}"

# Identity by SERIAL, never by index: nvme numbering is not stable across reboots and this
# script issues a destructive discard.
SERIAL=$(fdp-bench nvme id-ctrl "$CTRL" -o json 2>/dev/null | python3 -c "
import json,sys; print(json.load(sys.stdin).get('sn','').strip())")
if [ -n "$WANT_SERIAL" ] && [ "$SERIAL" != "$WANT_SERIAL" ]; then
  echo "REFUSING: $CTRL has serial '$SERIAL', expected '$WANT_SERIAL'. Not touching it." >&2
  exit 1
fi
for i in $(seq 0 $((INST-1))); do
  f=$(printf "$TRACE" "$i"); test -f "$f" || { echo "no such trace: $f" >&2; exit 1; }
  c="$ROOT/results/e2e/l2_${CFG}_${i}.json"
  test -f "$c" || { echo "no config $c" >&2; exit 1; }
  FDP_DEVICE="$FDP_DEVICE" FDP_BASE_DIR="$FDP_BASE_DIR" python3 - "$c" <<'PYEOF' || exit 1
import json, os, sys
c = json.load(open(sys.argv[1]))
if c.get("type") == "fs":
    base = os.environ.get("FDP_BASE_DIR", "")
    assert base, "fs config but no FDP_BASE_DIR in the arm env"
    # Every app must live under the mount point this arm formats, or the run would write onto a
    # filesystem nobody asked it to touch -- and its bytes would not be on the measured drive.
    assert os.path.commonpath([c["base_path"], base]) == os.path.normpath(base), \
        "base_path %s is outside the arm's mount point %s" % (c["base_path"], base)
    # Without a capacity the L2 eviction controller skips the adapter entirely: nothing is ever
    # deleted, no file is overwritten, and device WAF is pinned at 1.000 however long it runs.
    assert float(c.get("max_capacity_gb", 0)) > 0, \
        "max_capacity_gb is 0: this adapter is excluded from L2 eviction and cannot recycle"
    if c.get("use_fdp"):
        assert int(c.get("start_fdp_stream_id", 0)) >= 1, "FDP stream ids are 1-based"
        assert int(c.get("fdp_stream_number", 0)) >= 1, "use_fdp with no streams"
else:
    # Both nodes of the SAME namespace are allowed: FDP needs the character device
    # (io_uring_cmd), a conventional arm may use the block device (io_uring + O_DIRECT).
    dev = os.environ.get("FDP_DEVICE", "")
    assert c["device_path"].replace("/dev/ng", "/dev/nvme") == dev.replace("/dev/ng", "/dev/nvme"), \
        "config points at %s, not the arm's device %s" % (c["device_path"], dev)
    assert c["meta_total_bytes"] > c.get("block_align", 4096), \
        "meta_total_bytes=%d too small: RawBlockCore will refuse to construct" % c["meta_total_bytes"]
    assert c["capacity_bytes"] > c["meta_total_bytes"], "empty region"
PYEOF
done

# raw_block: the planner gives every instance its own metadata and data byte range, and the
# arm is only valid if the ADAPTER lays itself out there. Up to 2026-11-21 the adapter's
# from_dict silently dropped meta_base_offset / data_base_offset, all 15 instances wrote from
# the same base, and each arm logged ~1,365 read-after-write mismatches while reporting 15
# healthy instances. So push every config through the adapter's own from_dict/to_core_config
# -- the code the replay runs -- and require that the offsets survive and that no two
# instances' regions overlap. A missing or reverted adapter patch fails here, before any write.
if [ "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("type",""))' \
        "$ROOT/results/e2e/l2_${CFG}_0.json")" = "raw_block" ]; then
  $PY - "$ROOT/results/e2e" "$CFG" "$INST" <<'PYEOF' || { echo "raw_block region check FAILED; not starting" >&2; exit 1; }
import json, os, sys
from lmcache.v1.distributed.l2_adapters.raw_block_l2_adapter import RawBlockL2AdapterConfig
d, cfg, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
regions = []
for i in range(n):
    j = json.load(open(os.path.join(d, "l2_%s_%d.json" % (cfg, i))))
    core = RawBlockL2AdapterConfig.from_dict(j).to_core_config()
    for k in ("meta_base_offset", "data_base_offset"):
        got = getattr(core, k, None)
        assert got == j.get(k, 0), \
            "inst%d: %s is %r in the JSON but %r in the adapter's core config -- the LMCache " \
            "tree at %s does not honour per-instance regions" % (i, k, j.get(k), got,
                                                               os.environ.get("PYTHONPATH"))
    m0 = core.meta_base_offset; m1 = m0 + core.meta_total_bytes
    d0 = core.data_base_offset or m1; d1 = core.capacity_bytes
    assert d1 > d0, "inst%d: empty data region" % i
    regions += [(m0, m1, "inst%d meta" % i), (d0, d1, "inst%d data" % i)]
regions.sort()
for (a0, a1, an), (b0, b1, bn) in zip(regions, regions[1:]):
    assert a1 <= b0, "%s [%d, %d) overlaps %s [%d, %d)" % (an, a0, a1, bn, b0, b1)
print("raw_block regions: %d instances, %d disjoint regions, offsets honoured by the adapter"
      % (n, len(regions)))
PYEOF
fi

STALE=$(ps -eo args | grep -c "run_e2e[_]replay.py --name" || true)
[ "$STALE" = "0" ] || { echo "refusing: $STALE stale replay processes alive" >&2; exit 1; }

STOPFLAG="$ROOT/results/e2e/${ARM}.stop"
rm -f "$STOPFLAG" "$ROOT/results/e2e/${ARM}.halt"
# The stop flag must be set on EVERY exit path, not just the happy one. A supervisor that
# outlives the runner keeps writing to the drive with no arm label, corrupts the next arm's
# counters, and trips the stale-process guard forever.
trap 'touch "$STOPFLAG" 2>/dev/null || true; echo idle > "$ARMFILE" 2>/dev/null || true' EXIT INT TERM

# Instance write volumes span 1340x. With one pass each, the small apps finish in SECONDS while
# the big ones run for hours, so the APP arm's live reclaim units collapse over time (an exited
# instance's placement ids go silent) while MIX -- where every instance writes all 120 buckets --
# keeps all of them live. That is a drift in reclaim-unit parallelism, the one FDP effect this
# rig measures, appearing halfway through the arm. Queue each instance enough repeats of its own
# trace to outlast the run; the monitor's stop condition, not the queue, ends the arm.
if [ -n "${FDP_L1:-}" ]; then
  IFS=, read -r -a L1OF <<< "$FDP_L1"
else
mapfile -t L1OF < <(python3 - "$ROOT" "$CFG" "$INST" <<'PYEOF'
import json, sys


def _slot_bytes(c):
    """Bytes one object occupies, for sizing L1 and the queued work.

    Only the raw_block layout states this (its slots are fixed); an fs config stores
    variable-length files and has no equivalent field.  fdp_workload.py always passes the sizing
    it derived through FDP_L1 / FDP_PASSES, so this fallback path is for hand-run arms only.
    """
    n = int(c.get("slot_bytes", 0) or 0)
    if n <= 0:
        raise SystemExit(
            "config has no slot_bytes (fs adapter): set FDP_L1 and FDP_PASSES explicitly, or "
            "launch through fdp_workload.py, which derives both from the plan")
    return n

root, cfg, inst = sys.argv[1], sys.argv[2], int(sys.argv[3])
arm = 'APP' if cfg.endswith('app') else 'MIX'
for i in range(inst):
    c = json.load(open('%s/results/e2e/l2_%s_%d.json' % (root, cfg, i)))
    s = json.load(open('%s/results/e2e/longrun/%s-%d.json' % (root, arm, i)))
    ws = s['distinct_store_objects'] * _slot_bytes(c) / (1 << 30)
    print("%.1f" % min(48.0, max(3.0, ws / 4.0)))
PYEOF
)
fi
if [ -n "${FDP_PASSES:-}" ]; then
  IFS=, read -r -a PASSES <<< "$FDP_PASSES"
else
mapfile -t PASSES < <(python3 - "$ROOT" "$CFG" "$INST" "$QUEUE_TIB" <<'PYEOF'
import json, math, sys


def _slot_bytes(c):
    """Bytes one object occupies, for sizing L1 and the queued work.

    Only the raw_block layout states this (its slots are fixed); an fs config stores
    variable-length files and has no equivalent field.  fdp_workload.py always passes the sizing
    it derived through FDP_L1 / FDP_PASSES, so this fallback path is for hand-run arms only.
    """
    n = int(c.get("slot_bytes", 0) or 0)
    if n <= 0:
        raise SystemExit(
            "config has no slot_bytes (fs adapter): set FDP_L1 and FDP_PASSES explicitly, or "
            "launch through fdp_workload.py, which derives both from the plan")
    return n

root, cfg, inst, q = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
for i in range(inst):
    c = json.load(open('%s/results/e2e/l2_%s_%d.json' % (root, cfg, i)))
    arm = 'APP' if cfg.endswith('app') else 'MIX'
    s = json.load(open('%s/results/e2e/longrun/%s-%d.json' % (root, arm, i)))
    vol = s['reserved_keys'] * _slot_bytes(c)
    print(max(1, math.ceil(q * (1 << 40) / vol)))
PYEOF
)
fi
echo "=== $ARM : $INST instances, >=${QUEUE_TIB} TiB queued each, stop at free <= ${TARGET}%$([ "$TARGET_HOST_GIB" != "0" ] && echo " OR host >= ${TARGET_HOST_GIB} GiB") ==="
echo "passes per instance: ${PASSES[*]}"
echo "L1 GiB per instance: ${L1OF[*]}   (working_set/4, capped 48 GiB: burst headroom while staying well under the set)"
# Metrics preflight, BEFORE the drive is touched: an arm whose samples never reach Prometheus
# cannot be shown or saved afterwards. FDP_REQUIRE_METRICS=0 runs without it on purpose.
if [ "${FDP_REQUIRE_METRICS:-1}" != "0" ]; then
  python3 - "$PROM_URL" "$(basename "$CTRL")" "$ARMFILE" <<'PYEOF' || {
import json, sys, urllib.parse, urllib.request
prom, dev, armfile = sys.argv[1:4]
def q(expr):
    u = "%s/api/v1/query?%s" % (prom, urllib.parse.urlencode({"query": expr}))
    # Local Prometheus: never through an http_proxy the shell may export.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(u, timeout=10) as r:
        return json.load(r)["data"]["result"]
try:
    up = q('up{job="nvme_fdp"}')
    ok = q('fdp_exporter_collection_success{device="%s"}' % dev)
except Exception as e:
    sys.exit("Prometheus at %s is not answering (%s)" % (prom, e))
if not any(float(x["value"][1]) == 1 for x in up):
    sys.exit("Prometheus is up but the nvme_fdp exporter target is not being scraped")
if not any(float(x["value"][1]) == 1 for x in ok):
    sys.exit("the exporter is not sampling %s successfully (wrong --ctrl, or nvme errors: "
             "see fdp_grafana/run/exporter.log)" % dev)
if armfile == "/dev/null":
    sys.exit("no arm-label file: start fdp_grafana/monitor.sh or set FDP_ARMFILE")
print("metrics preflight OK: Prometheus %s scrapes %s" % (prom, dev))
PYEOF
    echo "REFUSING to start: metrics would not be recorded. Start the stack with" >&2
    echo "   ../fdp_grafana/monitor.sh start $CTRL" >&2
    echo "or run with FDP_REQUIRE_METRICS=0 to go without Grafana on purpose." >&2
    exit 1
  }
fi
if [ "${NO_DISCARD:-0}" = "1" ]; then
  # Resume an arm that was stopped early without losing its fill. Only valid for CONTINUING the
  # same arm -- starting a DIFFERENT arm without a discard reintroduces the run-order confound
  # that this script exists to remove.
  echo "NO_DISCARD=1: continuing on the current drive state (resume only, never for a new arm)"
else
  echo "discarding $BLK (serial $SERIAL) so both arms start identical ..."
  blkdiscard -f "$BLK"
  # blkdiscard returns as soon as the command is accepted; the controller frees the blocks in the
  # BACKGROUND, and how long that takes scales with how dirty the drive was. Measured after a
  # 24 TiB arm: free blocks read 60% immediately after the discard and climbed to 96% over ~120 s.
  # A fixed sleep therefore starts one arm on a dirtier drive than another -- exactly the
  # run-order confound the discard exists to remove. Wait for the number to stop moving.
  echo "waiting for free blocks to settle after the discard ..."
  FDP_BENCH="${FDP_BENCH:-$ROOT/bench}" $PY - "$CTRL" <<'PYEOF'
import os, sys, time
sys.path.insert(0, os.environ.get("FDP_BENCH", "bench"))
import waf
ctrl = sys.argv[1]
last, stable, t0 = None, 0, time.time()
while time.time() - t0 < 900:
    f = waf.snapshot(ctrl)["ocp"].get("percent_free_blocks")
    f = int(f) if f is not None else -1
    print("    free=%d%%" % f, flush=True)
    stable = stable + 1 if f == last else 0
    last = f
    if stable >= 3 and f >= 90:
        print("    settled at %d%%" % f)
        break
    time.sleep(20)
else:
    print("    WARNING: free blocks never settled >=90%%; last=%d%% -- arms may not be comparable"
          % (last if last is not None else -1))
PYEOF
fi

# ---- fs backend: put a filesystem on the drive the arm just discarded ------------------------
# The discard above wipes whatever was there, so an fs arm has to lay the filesystem down after
# it, not before. Skipping mkfs (FDP_MKFS=false) is only valid for CONTINUING the same arm --
# starting a different arm on a used filesystem measures how the previous one packed it.
if [ "$FDP_L2" = "fs" ]; then
  [ -n "$FDP_BASE_DIR" ] || { echo "fs arm without FDP_BASE_DIR" >&2; exit 1; }
  if [ "${NO_DISCARD:-0}" = "1" ] || [ "$FDP_MKFS" = "false" ]; then
    echo "reusing the filesystem already mounted at $FDP_BASE_DIR"
    mountpoint -q "$FDP_BASE_DIR" || { echo "nothing mounted at $FDP_BASE_DIR" >&2; exit 1; }
  else
    command -v mkfs.xfs >/dev/null || { echo "mkfs.xfs not found (install xfsprogs)" >&2; exit 1; }
    mountpoint -q "$FDP_BASE_DIR" && umount "$FDP_BASE_DIR"
    echo "mkfs.xfs on $BLK -> $FDP_BASE_DIR"
    mkfs.xfs -f "$BLK" >/dev/null || exit 1
    mkdir -p "$FDP_BASE_DIR"
    # discard=off: the arm measures what the DRIVE does with the writes, and online discard would
    # feed the device a stream of deallocate commands that no production XFS deployment issues by
    # default -- it would change the very thing being measured. Reclaim happens through the L2
    # adapter overwriting and deleting files, which is the workload's own behaviour.
    mount -o noatime,nodiscard "$BLK" "$FDP_BASE_DIR" || exit 1
  fi
  # Confirm the kernel really hands out write streams here. xfs_inode_set_write_stream() refuses
  # an id above its max with EINVAL, and the FS adapter swallows that and writes to the DEFAULT
  # stream, so an over-range plan produces a run that LOOKS like an FDP arm and behaves like a
  # conventional one. Check before spending hours.
  if [ "${FDP_STREAMS:-0}" != "0" ]; then
    $PY "$ROOT/bench/check_write_streams.py" "$FDP_BASE_DIR" --require "$FDP_STREAMS" || exit 1
  fi
  for i in $(seq 0 $((INST-1))); do
    d=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['base_path'])" \
        "$ROOT/results/e2e/l2_${CFG}_${i}.json")
    mkdir -p "$d"
  done
  # Re-check the sizing against the filesystem that now exists. The planner sized the regions
  # before mkfs, when XFS's own overhead (log, inodes, allocation metadata) was still unknown.
  python3 - "$ROOT/results/e2e" "$CFG" "$INST" "$FDP_BASE_DIR" "${FDP_RESERVE_FRAC:-0.03}" \
      <<'PYEOF' || exit 1
import json, os, sys
d, cfg, inst, base = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
frac = float(sys.argv[5])
GiB = 1 << 30
planned = sum(float(json.load(open("%s/l2_%s_%d.json" % (d, cfg, i)))["max_capacity_gb"])
              for i in range(inst)) * GiB
st = os.statvfs(base)
total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
# Same formula as the planner (_fs_reserve): a fraction of the filesystem, with a floor that is
# itself capped so it cannot swallow a small one.
reserve = max(int(total * frac), min(8 * GiB, int(total * 0.2)))
print("    filesystem %.1f GiB (%.1f GiB free), plan %.1f GiB + %.1f GiB reserve"
      % (total / GiB, free / GiB, planned / GiB, reserve / GiB))
if planned + reserve > free:
    sys.exit("    REFUSING: the adapters may hold %.1f GiB and eviction overshoots before it "
             "catches up, but only %.1f GiB is free. A full filesystem turns every store into "
             "ENOSPC and the replay stops reproducing the recording. Re-plan with a lower "
             "--region-frac." % (planned / GiB, free / GiB))
PYEOF
  df -h "$FDP_BASE_DIR" | tail -1
fi

$PY "$ROOT/bench/waf.py" snap "$CTRL" --tag "${ARM}-pre" --out "$ROOT/results/e2e/${ARM}-pre.json" >/dev/null
fdp-bench nvme fdp status "${CTRL/nvme/ng}n1" > "$ROOT/results/e2e/${ARM}-fdpstatus-pre.txt" 2>&1 || true
echo "$ARM" > "$ARMFILE"
sleep 3

# An instance that finishes its queue and exits takes its placement identifiers out of the arm:
# the APP arm's live reclaim-unit count would drift down mid-run while MIX -- where every
# instance writes all 120 buckets -- keeps all of them live. That is a drift in reclaim-unit
# parallelism, the one FDP effect this rig measures, and it would show up as an APP-vs-MIX
# difference having nothing to do with lifetime grouping.
#
# So each instance runs under a supervisor that relaunches it against the SAME region as soon as
# it finishes. Be precise about what a relaunch does, which differs by adapter:
#   raw_block -- the planner sets load_checkpoint_on_init=true, and since the 2026-11-21 adapter
#     patch every instance checkpoints into ITS OWN metadata region (meta_base_offset), with its
#     own magic. close() writes a final checkpoint, so generation N+1 reloads generation N's
#     index (slot headers verified on load) and continues on the same slots. Before that patch
#     all 15 instances shared [0, meta_total_bytes) for checkpoints AND the same data base,
#     which is what produced the read-after-write mismatches of the 2026-11-20 runs.
#   fs -- the planner does not set recover_existing_files, and fs_l2_adapter.py defaults it to
#     true, so generation N+1 adopts the KV files generation N left under its directory.
# Either way, keep generations rare: size the queues so the supervisor is a backstop.
instance_supervisor() {
  local i="$1" f="$2" np="$3" gen=0 _k
  # One generation can only carry so many trace paths: exec argv is bounded, and an app whose
  # pass is tiny (agentbench: 1 GiB) needs tens of thousands of passes to fill the queue, which
  # made execve fail with "Argument list too long" and silently dropped that instance. Cap the
  # passes per generation; the supervisor relaunches, so the queued work is unchanged.
  local per="$np"
  [ "$per" -gt "${FDP_MAX_PASSES_PER_GEN:-300}" ] && per="${FDP_MAX_PASSES_PER_GEN:-300}"
  local args=()
  for _k in $(seq 1 "$per"); do args+=("$f"); done
  while [ ! -f "$STOPFLAG" ]; do
    gen=$((gen+1))
    # --fresh-kv: fresh keys are derived from (seed, stream, pass); advancing the pass offset per
    # generation keeps a relaunch from regenerating keys the previous generation already stored.
    local fresh=()
    # --tolerate-l2-store-failures: LMCache's own behaviour when a store cannot be placed is to
    # drop it and continue; the harness counts those drops (l2_dropped_objects) instead of
    # aborting the generation. Read-after-write mismatches still stop it.
    [ "$FDP_FRESH_KV" = "1" ] && fresh=(--fresh-kv --seed 42 --stream-index "$i" \
                                       --pass-offset "$(((gen-1)*np))" \
                                       --tolerate-l2-store-failures)
    $PY "$ROOT/bench/run_e2e_replay.py" \
      --name "${ARM}-inst${i}-g${gen}" --trace "${args[@]}" --ctrl "$CTRL" \
      --l2-adapter "$(cat "$ROOT/results/e2e/l2_${CFG}_${i}.json")" \
      --l1-size-gb "${L1OF[$i]}" --eviction-trigger-watermark 0.5 --eviction-ratio 0.4 \
      --reserve-retry-secs 600 --l2-store-policy default \
      --fdp-hint-mode "$FDP_HINT_MODE" "${fresh[@]}" \
      --drain-timeout 3600 --outdir "$ROOT/results/e2e" \
      >> "$ROOT/results/e2e/${ARM}_inst${i}.log" 2>&1 && rc=0 || rc=$?
    # (captured with && / || because the script runs under set -e, which would otherwise end
    #  this supervisor on the first non-zero exit before rc could be read)
    if [ "$rc" = "3" ]; then
      # L1 deadlock (run_e2e_replay.py EXIT_L1_DEADLOCK). Relaunching would walk straight back
      # into it with the same L1 size, so mark the arm failed and let the monitor stop it.
      echo "  inst$i generation $gen: L1 DEADLOCK -- not relaunching; arm is invalid" \
        >> "$ROOT/results/e2e/${ARM}_inst${i}.log"
      touch "$ROOT/results/e2e/${ARM}-inst${i}.deadlock"
      break
    elif [ "$rc" != "0" ]; then
      echo "  inst$i generation $gen exited non-zero ($rc)" >> "$ROOT/results/e2e/${ARM}_inst${i}.log"
    fi
    [ -f "$STOPFLAG" ] && break
    echo "  inst$i finished generation $gen; relaunching onto its existing cache" \
      >> "$ROOT/results/e2e/${ARM}_inst${i}.log"
  done
}

declare -A PIDOF
for i in $(seq 0 $((INST-1))); do
  f=$(printf "$TRACE" "$i")
  instance_supervisor "$i" "$f" "${PASSES[$i]}" &
  PIDOF[$i]=$!
done
echo "started ${#PIDOF[@]} supervised instances: ${PIDOF[*]}"

# An instance that dies changes the arm's placement-id count and write volume without changing
# anything the runner prints, so check early and loudly rather than discovering it in the delta.
sleep 120
DEAD=0
for i in $(seq 0 $((INST-1))); do
  if ! kill -0 "${PIDOF[$i]}" 2>/dev/null; then
    # Distinguish a crash from a normal finish. With the queue sized above no instance should
    # finish this early, but writing result.json is the difference between "exited" and "died".
    if ls "$ROOT/results/e2e/${ARM}-inst${i}-g"*/result.json >/dev/null 2>&1; then
      echo "note: instance $i finished its whole queue in <120s (unexpectedly small share)"
    else
      echo "!! instance $i (pid ${PIDOF[$i]}) CRASHED within 120s:" >&2
      grep -iE "error|Traceback|raise |assert" -A3 "$ROOT/results/e2e/${ARM}_inst${i}.log" 2>/dev/null | tail -12 >&2
      DEAD=$((DEAD+1))
    fi
  fi
  # A supervisor that is alive proves nothing: it relaunches a generation that dies at once,
  # forever. On the 2026-11-21 smoke five instances given a placement id the device does not
  # have died 419 times in 8 minutes while this check reported "all 15 healthy". Any
  # non-zero generation exit this early is a broken configuration, not workload behaviour.
  nz=$(grep -c "exited non-zero" "$ROOT/results/e2e/${ARM}_inst${i}.log" 2>/dev/null || true)
  if [ "${nz:-0}" -gt 0 ]; then
    echo "!! instance $i: $nz generation(s) exited non-zero within 120s:" >&2
    grep -E "^[A-Za-z_.]+(Error|Exception)" "$ROOT/results/e2e/${ARM}_inst${i}.log" 2>/dev/null \
      | sort | uniq -c | sort -rn | head -3 >&2
    DEAD=$((DEAD+1))
  fi
done
if [ "$DEAD" != "0" ]; then
  echo "!! $DEAD of $INST instances CRASHED -- aborting, the arms would not be matched" >&2
  ps -eo pid,args | grep "run_e2e[_]replay.py --name" | grep -v grep | awk '{print $1}' | xargs -r kill 2>/dev/null || true
  echo idle > "$ARMFILE"; exit 1
fi
echo "all $INST instances healthy after 120s"

CURVE="$ROOT/results/e2e/${ARM}-curve.tsv"
$PY "$ROOT/bench/longrun_monitor.py" "$CTRL" "$TARGET" "$CURVE" "$ARM" "$INST" "$TARGET_HOST_GIB"
touch "$STOPFLAG"          # stop supervisors relaunching once the arm has ended

for _ in $(seq 1 60); do
  [ "$(ps -eo args | grep -c 'run_e2e[_]replay.py --name' || true)" = "0" ] && break; sleep 2
done
ps -eo pid,args | grep "run_e2e[_]replay.py --name" | grep -v grep | awk '{print $1}' | xargs -r kill -9 2>/dev/null || true

sleep 20
echo idle > "$ARMFILE"
fdp-bench nvme fdp status "${CTRL/nvme/ng}n1" > "$ROOT/results/e2e/${ARM}-fdpstatus-post.txt" 2>&1 || true
$PY "$ROOT/bench/waf.py" snap "$CTRL" --tag "${ARM}-post" --out "$ROOT/results/e2e/${ARM}-post.json" >/dev/null
$PY "$ROOT/bench/waf.py" delta "$ROOT/results/e2e/${ARM}-pre.json" "$ROOT/results/e2e/${ARM}-post.json"

# Freeze this arm's Grafana series to disk. Prometheus keeps 30 days and the NEXT arm reuses the
# same exporter labels, so an arm's data is only unambiguously recoverable while it is fresh.
# results/e2e/metrics/<ARM>/ is self-contained: raw series, flat CSV, the dashboards that drew
# them, the counter snapshots and the curve.
$PY "$ROOT/bench/save_arm_metrics.py" "$ARM" --snapshot || \
  echo "WARNING: metrics save failed for $ARM -- Prometheus still holds it for 30 days" >&2
$PY "$ROOT/bench/longrun_report.py" "$ARM" "$INST"
