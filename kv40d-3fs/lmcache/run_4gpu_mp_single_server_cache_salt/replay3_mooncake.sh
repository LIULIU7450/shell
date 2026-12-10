#!/bin/bash
# Workload 3 replay: mooncake
# Port: 7782
# --output-artifact-dir /mnt/sdd/zyx/benchmarks/run_4gpu_workloads/run_mooncake \
echo "replay3:  DURATION=${DURATION}"
aiperf profile \
    --model /home/csy/model/Meta-Llama-3.1-8B-Instruct/ \
    --endpoint-type chat \
    --streaming \
    --url localhost:7782 \
    --input-file /home/csy/lmcache/benchmark/mooncake_trace.jsonl \
    --output-artifact-dir ${OUT_FILE_DIR}/run_mooncake \
    --custom-dataset-type mooncake_trace \
    --fixed-schedule \
    --extra-inputs cache_salt:wk3_mooncake \
    --benchmark-duration "${DURATION:-100}"
