#!/usr/bin/env bash
# Launch a long arm from a FROZEN COPY of the scripts.
#
#   start_arm.sh <ARM> <TRACE-with-%d> <INSTANCES> <CFG> [QUEUE_TIB] [TARGET_FREE_PCT]
#
# WHY THIS EXISTS. bash reads a script incrementally, by byte offset, while it runs. Editing the
# file underneath a running shell moves every later line: the interpreter resumes at a shifted
# offset, executes whatever text now sits there, and dies on a syntax error. That is not
# hypothetical -- it destroyed a 1.3 hour LR-APP arm mid-flight on 2026-09-14, because the
# shifted resume point landed inside the teardown block and killed all 15 instances before
# erroring out. The arm had written 9.8 TiB and was 40% of the way down the free-block curve.
#
# So an arm never runs from the working tree. Every launch snapshots the scripts it needs into
# results/e2e/<ARM>-scripts/ and runs from there, leaving the originals free to edit.
set -euo pipefail
ARM="${1:?arm name}"
# Derive the folder from this script's own location so the tree can be moved.
ROOT="${FDP_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SNAP="$ROOT/results/e2e/${ARM}-scripts"

rm -rf "$SNAP"; mkdir -p "$SNAP"
for f in run_longrun.sh longrun_monitor.py longrun_report.py save_arm_metrics.py \
         fresh_kv.py fresh_kv_reads.py recorded_reads.py fresh_kv_profile.py weka_fresh_profile.json replay_safety.py \
         run_e2e_replay.py waf.py check_write_streams.py run_lustre.sh lustre_monitor.py; do
  cp "$ROOT/bench/$f" "$SNAP/$f"
done
chmod +x "$SNAP"/*.sh "$SNAP"/*.py
# The snapshot must call its own copies, not the live tree.
sed -i "s#\$ROOT/bench/#$SNAP/#g" "$SNAP/run_longrun.sh"
sed -i "s#save_arm_metrics.py#$SNAP/save_arm_metrics.py#g" "$SNAP/longrun_monitor.py" 2>/dev/null || true
# FDP_RUNNER=run_lustre.sh for a filesystem-client arm (fdp_workload.py --lustre sets it).
RUNNER="${FDP_RUNNER:-run_longrun.sh}"
bash -n "$SNAP/$RUNNER" || { echo "snapshot does not parse; refusing to launch" >&2; exit 1; }

# The snapshot lives under results/e2e/<ARM>-scripts/, so a script inside it CANNOT derive the
# folder root from its own location -- it would land on results/e2e. Pin it explicitly.
echo "running $ARM from frozen snapshot $SNAP"
export FDP_ROOT="$ROOT"
export FDP_BENCH="$SNAP"   # snapshot's own copies
exec bash "$SNAP/$RUNNER" "$@"
