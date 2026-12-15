#!/bin/bash
# Workload 2 replay: agentic
# Port: 7781
# --output-artifact-dir /home/csy/lmcache/benchmark/run_agentic/artifacts \
# --output-artifact-dir /mnt/sdd/zyx/benchmarks/run_4gpu_workloads/run_agentic \

echo "replay2:  DURATION=${DURATION}"
aiperf profile \
    --model /home/csy/model/Meta-Llama-3.1-8B-Instruct/ \
    --url http://localhost:7781 \
    --endpoint-type chat \
    --streaming \
    --input-file /home/csy/lmcache/benchmark/agentic-dataset/results/lmcache_traces_clean.jsonl \
    --custom-dataset-type mooncake_trace \
    --concurrency 20 \
    --request-count 24880 \
    --request-timeout-seconds 3600 \
    --output-artifact-dir ${OUT_FILE_DIR}/run_agentic \
    --extra-inputs ignore_eos:true cache_salt:wk2_agentic \
    --export-level records \
    --random-seed 42  \
    --benchmark-duration "${DURATION:-100}"

