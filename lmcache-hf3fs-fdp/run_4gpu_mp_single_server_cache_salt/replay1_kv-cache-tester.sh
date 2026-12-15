#!/bin/bash
# Workload 1 replay: kv-cache-tester
# Port: 7780
# ./log_4gpu/results
    # --output-dir /mnt/sdd/zyx/benchmarks/run_4gpu_workloads/kv-cache-tester \
cd /home/csy/lmcache/gost/kv-cache-tester
echo "replay1:  DURATION=${DURATION}"
python trace_replay_tester.py \
    --api-endpoint http://localhost:7780 \
    --trace-directory traces \
    --output-dir ${OUT_FILE_DIR}/kv-cache-tester \
    --start-users 4 \
    --max-users 32 \
    --max-ttft 120.0 \
    --max-new-tokens-per-period 1000000 \
    --test-duration "${DURATION:-100}" \
    --seed 42 \
    --max-prefill-concurrent 8 \
    --max-decode-concurrent 8 \
    --cache-salt wk1_kv
