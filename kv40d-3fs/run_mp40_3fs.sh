#!/usr/bin/env bash
# kv40d: replay 40 days of production agent traffic (WEKA kvlab capture, ten models) through one
# LMCache MP server whose L2 tier is a directory on a 3FS FUSE mount. See HOWTO.md.
#
#   run_mp40_3fs.sh --check <name> <base_dir> <region_gib> [extra kv40d_mp_replay.py args]
#   run_mp40_3fs.sh         <name> <base_dir> <region_gib> [extra kv40d_mp_replay.py args]
#
# --check  verifies everything and writes NOTHING: not on 3FS, not under results/.
# base_dir a NEW, EMPTY directory on the 3FS mount, created by you (the script never creates or
#          deletes anything on 3FS). Example: /3fs/<your area>/kv40d-<name>
# region_gib  L2 region for all ten models together (quotas split by write volume, as in the
#          paper's XFS pair: 13,589 GiB = 0.95 x the 14,304 GiB XFS file system). 3FS's statvfs is
#          the whole cluster, so the size must be given.
# The replay has no drive here (--ctrl none): device WAF, latency and per-stream bytes come from
# the storage nodes (HOWTO.md section 4). A run ends when the trace ends (about 2.6 days on the
# XFS pair), or on: touch results/mp/<name>/STOP
set -u
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$here"
CHECK=0
[ "${1:-}" = "--check" ] && { CHECK=1; shift; }
name="${1:?name}"; base="${2:?base_dir on the 3FS mount}"; region="${3:?region_gib}"; shift 3
PY="${PY:-/home/cdk/venv/bin/python}"
TRACES="${TRACES:-traces/kv40d-d40-mp}"
L1="${L1_GIB:-800}"
fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok    $*"; }

# ---- preflight (read-only) ------------------------------------------------------------------
[ -x "$PY" ] || fail "no python at $PY (set PY=)"
[ -s "$TRACES/convert.json" ] || fail "no $TRACES/convert.json (HOWTO.md section 2)"
n=$(ls "$TRACES"/traces/*.lct 2>/dev/null | wc -l); [ "$n" = 10 ] || fail "$TRACES/traces has $n .lct files, want 10"
ok "traces: $TRACES, 10 models"
PYTHONPATH="$here/lmcache" "$PY" -c 'import lmcache.v1.distributed.l2_adapters.fs_l2_adapter as m, inspect, sys
sys.exit(0 if "LMCACHE_LIFETIME_LOG_DIR" in inspect.getsource(m) else 3)' 2>/dev/null \
  || fail "lmcache in $here/lmcache does not import, or its fs adapter has no lifetime log"
ok "lmcache: $here/lmcache (fs adapter with lifetime log)"
fstype=$(findmnt -no FSTYPE -T "$base" 2>/dev/null)
[ "$fstype" = fuse.hf3fs ] || fail "$base is on '$fstype', not a 3FS (fuse.hf3fs) mount"
[ -d "$base" ] || fail "$base does not exist: create it yourself (mkdir), the script does not write to 3FS"
[ -z "$(ls -A "$base")" ] || fail "$base is not empty"
ok "base dir: $base on $(findmnt -no SOURCE,TARGET -T "$base" | tr '\n' ' ')"
avail=$(df -B1G --output=avail "$base" | tail -1 | tr -d ' ')
awk -v r="$region" -v a="$avail" 'BEGIN{exit !(r > 0 && r < a)}' || fail "region $region GiB vs $avail GiB free on 3FS"
ok "region $region GiB, 3FS free $avail GiB"
shm=$(df -B1G --output=size /dev/shm | tail -1 | tr -d ' ')
[ "$shm" -ge $(( L1 + 50 )) ] || fail "/dev/shm is $shm GiB; L1 $L1 GiB needs it larger (mount -o remount,size=900G /dev/shm)"
memfree=$(awk '/MemAvailable/{print int($2/1048576)}' /proc/meminfo)
[ "$memfree" -ge $(( L1 + 64 )) ] || fail "MemAvailable $memfree GiB < L1 $L1 GiB + 64"
ok "memory: /dev/shm $shm GiB, available $memfree GiB, L1 $L1 GiB"
[ "$(ps -eo args | grep -c '[k]v40d_mp_replay.py')" = 0 ] || fail "another kv40d replay runs on this host"
[ -e "results/mp/$name" ] && fail "results/mp/$name exists: pick another name"
homefree=$(df -B1G --output=avail "$here" | tail -1 | tr -d ' ')
[ "$homefree" -ge 30 ] || fail "only $homefree GiB free under $here (lifetime log ~9 GB, curve, logs)"
ok "local: $homefree GiB free under $here"
if [ "$CHECK" = 1 ]; then echo "--check done: nothing written"; exit 0; fi

# ---- run ------------------------------------------------------------------------------------
out="$here/results/mp/$name"
mkdir -p "$out" "$here/logs"
export PYTHONPATH="$here/lmcache" LMCACHE_HOME="$here/lmcache" LMCACHE_LIFETIME_LOG_DIR="$out/lifetime"
{
  echo "date_utc $(date -u +%FT%TZ)"; echo "host $(hostname)"; echo "kernel $(uname -r)"
  echo "base $base"; echo "region_gib $region"; echo "l1_gib $L1"; echo "args $*"
  findmnt -no SOURCE,TARGET,FSTYPE,OPTIONS -T "$base"; df -B1G "$base" | tail -1
  md5sum kv40d_mp_replay.py check_run.py lmcache/lmcache/v1/distributed/l2_adapters/fs_l2_adapter.py
  ls -la "$TRACES"/traces/
} > "$out/env.txt" 2>&1
echo "start $(date -u +%FT%TZ): log $here/logs/$name.log"
"$PY" kv40d_mp_replay.py --traces "$TRACES" --bench "$here/bench" --base-dir "$base" --ctrl none \
  --name "$name" --outdir results/mp --l1-gib "$L1" --quota volume --region-gib "$region" "$@" \
  > "$here/logs/$name.log" 2>&1
rc=$?
"$PY" check_run.py results/mp "$name" --no-drive | tee "$out/check_run.txt"
echo "replay exit $rc; the objects stay in $base until you delete them"
exit $rc
