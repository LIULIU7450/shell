#!/bin/bash
# LMCache Server for Workload 2 (agentic)
# Port 5557, SSD: /mnt/fdp_161/offload_GPU1/, FDP streams 7-12

lmcache server \
    --host 127.0.0.1 \
    --port 5557 \
    --http-port 8082 \
    --chunk-size 256 \
    --l1-size-gb 40 \
    --eviction-policy LRU \
    --l2-adapter '{"type":"fs","base_path":"/mnt/fdp_161/offload_GPU1/","use_odirect":true,"use_fdp":true,"fdp_stream_number":1,"start_fdp_stream_id":3,"fdp_hint_source":"request_id"}'
