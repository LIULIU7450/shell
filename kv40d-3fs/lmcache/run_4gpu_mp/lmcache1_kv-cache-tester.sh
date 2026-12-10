#!/bin/bash
# LMCache Server for Workload 1 (kv-cache-tester)
# Port 5556, SSD: /mnt/fdp_161/offload_GPU0/, FDP streams 1-6

lmcache server \
    --host 127.0.0.1 \
    --port 5556 \
    --http-port 8081 \
    --chunk-size 256 \
    --l1-size-gb 40 \
    --eviction-policy LRU \
    --l2-adapter '{"type":"fs","base_path":"/mnt/fdp_161/offload_GPU0/","use_odirect":true,"use_fdp":true,"fdp_stream_number":1,"start_fdp_stream_id":2,"fdp_hint_source":"request_id"}'
