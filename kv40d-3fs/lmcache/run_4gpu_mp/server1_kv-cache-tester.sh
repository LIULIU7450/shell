#!/bin/bash
# Workload 1: kv-cache-tester
# GPU 0, vLLM Port 7780, LMCache Port 5556, SSD: /mnt/fdp_161/offload_GPU0/

export VLLM_USE_V1=1
export LMCACHE_USE_EXPERIMENTAL=True
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export LMCACHE_LOG_LEVEL="INFO"
export NUM_LOG_INTERVAL_REQUESTS=50
export CUDA_VISIBLE_DEVICES=0

vllm serve \
    /home/csy/model/Meta-Llama-3.1-8B-Instruct/ \
    --port 7780 \
    --tensor-parallel-size 1 \
    --enable-prefix-caching \
    --kv-transfer-config \
    '{"kv_connector":"LMCacheMPConnector", "kv_role":"kv_both", "kv_load_failure_policy":"recompute", "kv_connector_extra_config": {"lmcache.mp.host": "localhost", "lmcache.mp.port": 5556}}'
