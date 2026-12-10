#!/bin/bash
# Workload 4 replay: User-Centric
# Port: 7783
# --output-artifact-dir /mnt/sdd/zyx/benchmarks/run_4gpu_workloads/User-Centric \
echo "replay4:  DURATION=${DURATION}"
aiperf profile \
    --model /home/csy/model/Meta-Llama-3.1-8B-Instruct/ \
    --url localhost:7783 \
    --endpoint-type chat \
    --streaming \
    --user-centric-rate 1.0 \
    --num-users 15 \
    --output-artifact-dir ${OUT_FILE_DIR}/User-Centric \
    --session-turns-mean 20 \
    --shared-system-prompt-length 1000 \
    --user-context-prompt-length 20000 \
    --synthetic-input-tokens-mean 26 \
    --osl 100 \
    --num-dataset-entries 1000 \
    --extra-inputs cache_salt:wk4_uc \
    --benchmark-duration "${DURATION:-100}"