#!/bin/bash
# LMCache Server (shared mode: 4 workloads share 1 lmcache server)
# Port 5556, HTTP Port 8081
# Shared directory: /home/wyf/kimi-ssd/offload_shared/
# FDP: stream 2-6 (NVMe /dev/nvme3n1 driver only supports stream 1-6, 7+ returns EINVAL)
# fdp_hint_source=cache_salt: each distinct cache_salt maps directly to one stream (round-robin)
# Each workload's cache_salt maps to a fixed stream, no collisions

lmcache server \
    --host 127.0.0.1 \
    --port 5556 \
    --http-port 8081 \
    --chunk-size 1024 \
    --l1-size-gb 160 \
    --eviction-policy LRU \
    --l2-adapter '{"type":"fs","base_path":"/home/wyf/kimi-ssd/offload_shared/","use_odirect":true,"use_fdp":true,"fdp_stream_number":5,"start_fdp_stream_id":2,"fdp_hint_source":"cache_salt"}'
