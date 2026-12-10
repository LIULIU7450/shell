#!/usr/bin/env bash
# Run one long multi-application arm from a CLIENT of a shared filesystem (Lustre).
#
#   run_lustre.sh <ARM> <TRACE-with-%d> <INSTANCES> <CFG-family> [QUEUE_TIB] [unused] [TARGET_CLIENT_GIB]
#
# Same replay as run_longrun.sh (supervised instances, fresh-KV generations, halt/deadlock
# handling), minus everything that belongs to a local drive: there is no device to discard,
# format, mount, snapshot or scrape here. The storage side (OST drives: sanitize, FDP on/off,
# pool + filesystem, WAF logging) is prepared and measured by the orchestrator on the storage
# servers, which also ends the arm at equal OST host bytes by touching results/e2e/<ARM>.halt.
#
# TARGET_CLIENT_GIB (>0) is a fallback stop on bytes this client wrote to Lustre (llite stats).
set -euo pipefail

ARM="${1:?arm name}"
TRACE="${2:?trace pattern with %d}"
INST="${3:?instances}"
CFG="${4:?cfg family}"
QUEUE_TIB="${5:-15}"
TARGET_CLIENT_GIB="${7:-0}"

ROOT="${FDP_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
E2E="$ROOT/results/e2e"
export FDP_E2E="${FDP_E2E:-$E2E}"
ARMENV="$E2E/${ARM}-arm.env"
[ -f "$ARMENV" ] || { echo "no $ARMENV (run fdp_workload.py --lustre first)" >&2; exit 1; }
FDP_LUSTRE=0; FDP_BASE_DIR=""; FDP_HINT_MODE=object_group_id; FDP_FRESH_KV=0; FDP_STREAM_BASE=1
# shellcheck disable=SC1090
. "$ARMENV"
[ "$FDP_LUSTRE" = "1" ] || { echo "$ARMENV is not a --lustre arm; use run_longrun.sh" >&2; exit 1; }
[ -n "$FDP_BASE_DIR" ] || { echo "no FDP_BASE_DIR in $ARMENV" >&2; exit 1; }
PY="${FDP_PY:-python3}"
BENCH="${FDP_BENCH:-$ROOT/bench}"
ARMFILE="${FDP_ARMFILE:-$E2E/arm.txt}"

# The base dir must sit on the shared filesystem, or the arm writes to local disk nobody measures.
_p="$FDP_BASE_DIR"; while [ ! -d "$_p" ]; do _p=$(dirname "$_p"); done
FSTYPE=$(stat -f -c %T "$_p")
if [ "$FSTYPE" != "lustre" ] && [ "${FDP_ALLOW_NON_LUSTRE:-0}" != "1" ]; then
  echo "refusing: $FDP_BASE_DIR is on '$FSTYPE', not lustre (FDP_ALLOW_NON_LUSTRE=1 for a smoke test)" >&2
  exit 1
fi

[ -n "${FDP_L1:-}" ] && [ -n "${FDP_PASSES:-}" ] || {
  echo "FDP_L1 / FDP_PASSES not set: launch through fdp_workload.py --lustre" >&2; exit 1; }
IFS=, read -r -a L1OF <<< "$FDP_L1"
IFS=, read -r -a PASSES <<< "$FDP_PASSES"

for i in $(seq 0 $((INST-1))); do
  f=$(printf "$TRACE" "$i"); test -f "$f" || { echo "no such trace: $f" >&2; exit 1; }
  c="$E2E/l2_${CFG}_${i}.json"
  test -f "$c" || { echo "no config $c" >&2; exit 1; }
  FDP_BASE_DIR="$FDP_BASE_DIR" FDP_STREAM_BASE="$FDP_STREAM_BASE" python3 - "$c" <<'PYEOF' || exit 1
import json, os, sys
c = json.load(open(sys.argv[1]))
assert c.get("type") == "fs", "not an fs config"
base = os.environ["FDP_BASE_DIR"]
assert os.path.commonpath([c["base_path"], base]) == os.path.normpath(base), \
    "base_path %s is outside the arm's base dir %s" % (c["base_path"], base)
assert float(c.get("max_capacity_gb", 0)) > 0, "max_capacity_gb is 0: adapter cannot recycle"
if c.get("use_fdp"):
    assert int(c["start_fdp_stream_id"]) >= int(os.environ["FDP_STREAM_BASE"]), \
        "stream %s below the arm's stream base" % c["start_fdp_stream_id"]
PYEOF
done

STALE=$(ps -eo args | grep -c "run_e2e[_]replay.py --name" || true)
[ "$STALE" = "0" ] || { echo "refusing: $STALE stale replay processes alive" >&2; exit 1; }

# A new arm starts on an empty directory. Leftover files would be adopted by the adapters as
# already-cached data and change the workload; the orchestrator reformats Lustre per arm, so a
# non-empty dir here means something is off. NO_DISCARD=1 resumes the SAME arm on purpose.
if [ "${NO_DISCARD:-0}" != "1" ] && [ -d "$FDP_BASE_DIR" ] && \
   [ -n "$(ls -A "$FDP_BASE_DIR" 2>/dev/null)" ]; then
  if [ "${FDP_CLEAN_BASE:-0}" = "1" ]; then
    echo "removing leftovers in $FDP_BASE_DIR ..."; rm -rf "${FDP_BASE_DIR:?}"/*
  else
    echo "refusing: $FDP_BASE_DIR is not empty (FDP_CLEAN_BASE=1 to wipe, NO_DISCARD=1 to resume)" >&2
    exit 1
  fi
fi
for i in $(seq 0 $((INST-1))); do
  d=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['base_path'])" "$E2E/l2_${CFG}_${i}.json")
  mkdir -p "$d"
done
python3 - "$E2E" "$CFG" "$INST" "$FDP_BASE_DIR" "${FDP_RESERVE_FRAC:-0.03}" <<'PYEOF' || exit 1
import json, os, sys
d, cfg, inst, base, frac = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], float(sys.argv[5])
GiB = 1 << 30
planned = sum(float(json.load(open("%s/l2_%s_%d.json" % (d, cfg, i)))["max_capacity_gb"])
              for i in range(inst)) * GiB
st = os.statvfs(base)
total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
reserve = max(int(total * frac), min(8 * GiB, int(total * 0.2)))
print("    filesystem %.1f GiB (%.1f GiB free), plan %.1f GiB + %.1f GiB reserve"
      % (total / GiB, free / GiB, planned / GiB, reserve / GiB))
if planned + reserve > free:
    sys.exit("    REFUSING: plan + reserve exceeds free space; re-plan with a lower --region-frac")
PYEOF

STOPFLAG="$E2E/${ARM}.stop"
rm -f "$STOPFLAG" "$E2E/${ARM}.halt"
trap 'touch "$STOPFLAG" 2>/dev/null || true; echo idle > "$ARMFILE" 2>/dev/null || true' EXIT INT TERM

echo "=== $ARM (lustre client $(hostname)): $INST instances, >=${QUEUE_TIB} TiB queued each, stop on halt$([ "$TARGET_CLIENT_GIB" != "0" ] && echo " OR client >= ${TARGET_CLIENT_GIB} GiB") ==="
echo "base dir $FDP_BASE_DIR   streams from $FDP_STREAM_BASE (FDP_STREAMS=${FDP_STREAMS:-0})   hint=$FDP_HINT_MODE fresh_kv=$FDP_FRESH_KV"
echo "passes per instance: ${PASSES[*]}"
echo "L1 GiB per instance: ${L1OF[*]}"

lctl get_param llite.*.stats > "$E2E/${ARM}-llite-pre.txt" 2>&1 || true
lfs df "$FDP_BASE_DIR" > "$E2E/${ARM}-lfsdf-pre.txt" 2>&1 || true
echo "$ARM" > "$ARMFILE"
date -u +%FT%TZ > "$E2E/${ARM}.started"

instance_supervisor() {
  local i="$1" f="$2" np="$3" gen=0 _k
  # Same rules as run_longrun.sh (kept in step on purpose -- the Lustre arms must replay exactly
  # what the XFS/raw_block arms replay):
  #  - passes per generation capped at FDP_MAX_PASSES_PER_GEN: argv is bounded, and an app with a
  #    tiny pass (agentbench) otherwise fails execve with "Argument list too long"
  #  - --tolerate-l2-store-failures: LMCache drops a store it cannot place and carries on; the
  #    harness counts it instead of aborting the generation (read mismatches still stop it)
  local per="$np"
  [ "$per" -gt "${FDP_MAX_PASSES_PER_GEN:-300}" ] && per="${FDP_MAX_PASSES_PER_GEN:-300}"
  local args=()
  for _k in $(seq 1 "$per"); do args+=("$f"); done
  while [ ! -f "$STOPFLAG" ]; do
    gen=$((gen+1))
    local fresh=()
    [ "$FDP_FRESH_KV" = "1" ] && fresh=(--fresh-kv --seed 42 --stream-index "$i" \
                                       --pass-offset "$(((gen-1)*np))" \
                                       --tolerate-l2-store-failures)
    $PY "$BENCH/run_e2e_replay.py" \
      --name "${ARM}-inst${i}-g${gen}" --trace "${args[@]}" \
      --l2-adapter "$(cat "$E2E/l2_${CFG}_${i}.json")" \
      --l1-size-gb "${L1OF[$i]}" --eviction-trigger-watermark 0.5 --eviction-ratio 0.4 \
      --reserve-retry-secs 600 --l2-store-policy default \
      --fdp-hint-mode "$FDP_HINT_MODE" "${fresh[@]}" \
      --drain-timeout 3600 --outdir "$E2E" \
      >> "$E2E/${ARM}_inst${i}.log" 2>&1 && rc=0 || rc=$?
    if [ "$rc" = "3" ]; then
      echo "  inst$i generation $gen: L1 DEADLOCK -- not relaunching; arm is invalid" >> "$E2E/${ARM}_inst${i}.log"
      touch "$E2E/${ARM}-inst${i}.deadlock"
      break
    elif [ "$rc" != "0" ]; then
      echo "  inst$i generation $gen exited non-zero ($rc)" >> "$E2E/${ARM}_inst${i}.log"
    fi
    [ -f "$STOPFLAG" ] && break
    echo "  inst$i finished generation $gen; relaunching onto its existing cache" >> "$E2E/${ARM}_inst${i}.log"
  done
}

declare -A PIDOF
for i in $(seq 0 $((INST-1))); do
  instance_supervisor "$i" "$(printf "$TRACE" "$i")" "${PASSES[$i]}" &
  PIDOF[$i]=$!
done
echo "started ${#PIDOF[@]} supervised instances: ${PIDOF[*]}"

sleep 120
DEAD=0
for i in $(seq 0 $((INST-1))); do
  if ! kill -0 "${PIDOF[$i]}" 2>/dev/null; then
    if ls "$E2E/${ARM}-inst${i}-g"*/result.json >/dev/null 2>&1; then
      echo "note: instance $i finished its whole queue in <120s (unexpectedly small share)"
    else
      echo "!! instance $i (pid ${PIDOF[$i]}) CRASHED within 120s:" >&2
      grep -iE "error|Traceback|raise |assert" -A3 "$E2E/${ARM}_inst${i}.log" 2>/dev/null | tail -12 >&2
      DEAD=$((DEAD+1))
    fi
  fi
  # A live supervisor proves nothing: it relaunches a generation that dies at once, forever
  # (run_longrun.sh, 2026-11-21: 419 deaths in 8 minutes reported as "all 15 healthy").
  nz=$(grep -c "exited non-zero" "$E2E/${ARM}_inst${i}.log" 2>/dev/null || true)
  if [ "${nz:-0}" -gt 0 ]; then
    echo "!! instance $i: $nz generation(s) exited non-zero within 120s:" >&2
    grep -E "^[A-Za-z_.]+(Error|Exception)" "$E2E/${ARM}_inst${i}.log" 2>/dev/null \
      | sort | uniq -c | sort -rn | head -3 >&2
    DEAD=$((DEAD+1))
  fi
done
if [ "$DEAD" != "0" ]; then
  echo "!! $DEAD of $INST instances CRASHED -- aborting" >&2
  ps -eo pid,args | grep "run_e2e[_]replay.py --name" | awk '{print $1}' | xargs -r kill 2>/dev/null || true
  exit 1
fi
echo "all $INST instances healthy after 120s"

$PY "$BENCH/lustre_monitor.py" "$FDP_BASE_DIR" "$E2E/${ARM}-curve.tsv" "$ARM" "$TARGET_CLIENT_GIB"
touch "$STOPFLAG"

for _ in $(seq 1 60); do
  [ "$(ps -eo args | grep -c 'run_e2e[_]replay.py --name' || true)" = "0" ] && break; sleep 2
done
ps -eo pid,args | grep "run_e2e[_]replay.py --name" | awk '{print $1}' | xargs -r kill -9 2>/dev/null || true
wait || true

lctl get_param llite.*.stats > "$E2E/${ARM}-llite-post.txt" 2>&1 || true
lfs df "$FDP_BASE_DIR" > "$E2E/${ARM}-lfsdf-post.txt" 2>&1 || true
echo idle > "$ARMFILE"
date -u +%FT%TZ > "$E2E/${ARM}.finished"
$PY "$BENCH/longrun_report.py" "$ARM" "$INST" || true
