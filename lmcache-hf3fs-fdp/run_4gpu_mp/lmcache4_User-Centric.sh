#!/bin/bash
# LMCache Server for Workload 4 (User-Centric)
# Port 5559, SSD: /mnt/fdp_161/offload_GPU3/, FDP streams 19-24

lmcache server \
    --host 127.0.0.1 \
    --port 5559 \
    --http-port 8084 \
    --chunk-size 256 \
    --l1-size-gb 40 \
    --eviction-policy LRU \
    --l2-adapter '{"type":"fs","base_path":"/mnt/fdp_161/offload_GPU3/","use_odirect":true,"use_fdp":true,"fdp_stream_number":1,"start_fdp_stream_id":5,"fdp_hint_source":"request_id"}'
