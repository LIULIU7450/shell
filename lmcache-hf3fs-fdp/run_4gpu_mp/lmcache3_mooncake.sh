#!/bin/bash
# LMCache Server for Workload 3 (mooncake)
# Port 5558, SSD: /mnt/fdp_161/offload_GPU2/, FDP streams 13-18

lmcache server \
    --host 127.0.0.1 \
    --port 5558 \
    --http-port 8083 \
    --chunk-size 256 \
    --l1-size-gb 40 \
    --eviction-policy LRU \
    --l2-adapter '{"type":"fs","base_path":"/mnt/fdp_161/offload_GPU2/","use_odirect":true,"use_fdp":true,"fdp_stream_number":1,"start_fdp_stream_id":4,"fdp_hint_source":"request_id"}'
