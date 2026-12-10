#!/bin/bash
# Run 4 workloads in parallel on 4 GPUs (LMCache MP shared mode)
# All 4 workloads share 1 lmcache server and write to the same shared directory
# FDP: stream 1-6, cache_salt mode direct mapping
#
# Architecture:
#   1 lmcache server (Port 5556, HTTP 8081)
#     └── /mnt/fdp_161/offload_shared/ (FDP stream 1-6)
#   4 vLLM servers (GPU 0-3, Port 7780-7783) all connect to lmcache 5556
#   4 replays (each connects to its own vLLM)
#
# Workload 1 (kv-cache-tester): GPU 0, vLLM Port 7780
# Workload 2 (agentic):          GPU 1, vLLM Port 7781
# Workload 3 (mooncake):         GPU 2, vLLM Port 7782
# Workload 4 (User-Centric):     GPU 3, vLLM Port 7783

# No `set -e`: a single server/replay failure should NOT abort the whole script,
# otherwise one workload crashing would kill all the healthy ones too.
# Each step checks return values and decides whether to continue.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Clean up the shared offload directory from the previous run
rm -rf /mnt/fdp_161/offload_shared

# Create log directory
LOG_DIR="$SCRIPT_DIR/log"
FILE_NAME="$LOG_DIR/mp_shared_$(date +%m%d_%H%M)"
FDP_SSD="/dev/nvme3n1"
mkdir -p "$FILE_NAME"

# Copy this run's scripts and configs into the log dir for later reference
cp "$SCRIPT_DIR"/server*.sh "$SCRIPT_DIR"/lmcache*.sh "$SCRIPT_DIR"/replay*.sh "$FILE_NAME"/

QPS=32
TEXT="lru_mp_shared"
# Unified run duration for all 4 replays (seconds)
DURATION="${DURATION:-100}"
DURATION=1000
export DURATION
echo "QPS=${QPS}, DURATION=${DURATION}"

# Replay output directory
OUT_FILE_DIR=/mnt/sdd/zyx/benchmarks/run_4gpu_mp_shared_$(date +%m%d_%H%M)
export OUT_FILE_DIR
mkdir -p "$OUT_FILE_DIR"
echo "OUT_FILE_DIR=$OUT_FILE_DIR"

# # IO statistics
# iostat -xmt 1 -d "$FDP_SSD" >${FILE_NAME}/io_qps${QPS}_${TEXT}.log &
# IOSTAT_PID=$!

# python measure_dev -d "$FDP_SSD" -i 60 > ${FILE_NAME}/waf_qps${QPS}_${TEXT}.csv &
# MEASURE_PID=$!

# Check whether GPU has enough free memory to start vllm (~40 GiB needed)
# Usage: check_gpu_free <gpu_index>  returns 0=OK, 1=insufficient
check_gpu_free() {
    local gpu_idx=$1
    local min_free_mb=40000  # 40 GiB; vllm 0.92 utilization needs ~40.84 GiB
    if ! command -v nvidia-smi >/dev/null 2>&1; then
        echo "WARNING: nvidia-smi not available, skipping GPU $gpu_idx memory check"
        return 0
    fi
    local free_mb
    free_mb=$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i "$gpu_idx" 2>/dev/null | tr -d '[:space:]')
    if [ -z "$free_mb" ]; then
        echo "WARNING: cannot read GPU $gpu_idx memory, skipping check"
        return 0
    fi
    echo "GPU $gpu_idx free memory: ${free_mb} MiB (need ${min_free_mb} MiB)"
    if [ "$free_mb" -lt "$min_free_mb" ]; then
        echo "WARNING: GPU $gpu_idx free memory insufficient (${free_mb} < ${min_free_mb} MiB), this workload will be skipped"
        # Print the processes occupying the GPU
        nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader -i "$gpu_idx" 2>/dev/null | head -5
        return 1
    fi
    return 0
}

# Wait for a port to become ready
# Usage: wait_for_port <port>  returns 0=ready, 1=timeout
wait_for_port() {
    local port=$1
    local timeout=300
    local elapsed=0
    echo "Waiting for port $port to be ready..."
    while ! curl -s http://localhost:$port/v1/models > /dev/null 2>&1; do
        sleep 5
        elapsed=$((elapsed + 5))
        if [ $elapsed -ge $timeout ]; then
            echo "ERROR: port $port not ready within ${timeout}s"
            return 1
        fi
    done
    echo "Port $port is ready"
}

# Wait for lmcache server to be ready
# NOTE: lmcache --port (ZMQ) cannot be detected by ss, so use --http-port (standard TCP)
# Usage: wait_for_lmcache_port <http_port>  returns 0=ready, 1=timeout
wait_for_lmcache_port() {
    local http_port=$1
    local timeout=120
    local elapsed=0
    echo "Waiting for LMCache server HTTP port $http_port to be ready..."
    while ! curl -s http://localhost:$http_port/ > /dev/null 2>&1; do
        sleep 2
        elapsed=$((elapsed + 2))
        if [ $elapsed -ge $timeout ]; then
            echo "ERROR: LMCache server HTTP port $http_port not ready within ${timeout}s"
            return 1
        fi
    done
    echo "LMCache server HTTP port $http_port is ready"
}

# Cleanup function
# NOTE: trapping only EXIT often skips the trap on hard exits triggered by
# Ctrl+C (SIGINT), terminal close (SIGHUP), or kill (SIGTERM). Instead we trap
# INT/TERM/HUP/EXIT together, with an idempotent guard against re-entry.
#
# Process-group kill: vllm/lmcache launched via setsid leave start_all's process
# group, so Ctrl+C SIGINT never reaches them. A single-PID kill in cleanup only
# kills the top-level bash, leaving vllm/EngineCore as orphans that keep holding
# the GPU. We must kill the entire process group: sending a signal to a negative
# PGID kills every process in that group.
# - setsid bash xxx.sh &  → $! is the new session leader PID (= PGID)
# - kill -- -PGID          → kills the whole group (vllm + EngineCore + workers)
CLEANUP_DONE=0
cleanup() {
    [ "$CLEANUP_DONE" = 1 ] && return 0
    CLEANUP_DONE=1
    # Untrap first to prevent re-entry if a signal arrives during cleanup
    trap - INT TERM HUP EXIT
    echo "Cleaning up all processes..."
    # Stop the 4 replays first (send SIGINT for aiperf graceful shutdown)
    [ -n "${REPLAY1_PID:-}" ] && kill -INT $REPLAY1_PID 2>/dev/null || true
    [ -n "${REPLAY2_PID:-}" ] && kill -INT $REPLAY2_PID 2>/dev/null || true
    [ -n "${REPLAY3_PID:-}" ] && kill -INT $REPLAY3_PID 2>/dev/null || true
    [ -n "${REPLAY4_PID:-}" ] && kill -INT $REPLAY4_PID 2>/dev/null || true
    # Wait 1s for replays to stop so they don't keep sending requests to vllm
    sleep 1
    # Stop the 4 vLLM servers — kill the whole process group (new session via setsid)
    # kill -- -PGID kills all processes in the group: vllm + EngineCore + GPU workers
    [ -n "${SERVER1_PID:-}" ] && kill -- -${SERVER1_PID} 2>/dev/null || true
    [ -n "${SERVER2_PID:-}" ] && kill -- -${SERVER2_PID} 2>/dev/null || true
    [ -n "${SERVER3_PID:-}" ] && kill -- -${SERVER3_PID} 2>/dev/null || true
    [ -n "${SERVER4_PID:-}" ] && kill -- -${SERVER4_PID} 2>/dev/null || true
    # Stop the 1 lmcache server (shared mode has only one) — kill its group too
    [ -n "${LMCACHE_PID:-}" ] && kill -- -${LMCACHE_PID} 2>/dev/null || true
    # Stop iostat and measure_dev
    [ -n "${IOSTAT_PID:-}" ] && kill $IOSTAT_PID 2>/dev/null || true
    [ -n "${MEASURE_PID:-}" ] && kill $MEASURE_PID 2>/dev/null || true
    sleep 3
    # Fallback: clean up stragglers by command name (EngineCore forked by vllm, aiperf workers, etc.)
    pkill -f "vllm serve" 2>/dev/null || true
    # EngineCore is the process that actually holds the GPU; its name is "VLLM::EngineCor" (truncated)
    pkill -f "VLLM::EngineCore" 2>/dev/null || true
    pkill -f "lmcache server" 2>/dev/null || true
    pkill -f "aiperf" 2>/dev/null || true
    pkill -f "trace_replay_tester" 2>/dev/null || true
    pkill -f "iostat" 2>/dev/null || true
    pkill -f "measure_dev" 2>/dev/null || true
    pkill -f "zyx_lmcache_0.5.5" 2>/dev/null || true
    sleep 2
    # Force-kill any stubborn survivors
    pkill -9 -f "vllm" 2>/dev/null || true
    pkill -9 -f "VLLM::EngineCore" 2>/dev/null || true
    pkill -9 -f "lmcache" 2>/dev/null || true
    pkill -9 -f "aiperf" 2>/dev/null || true
    pkill -9 -f "trace_replay_tester" 2>/dev/null || true
    pkill -9 -f "iostat" 2>/dev/null || true
    pkill -9 -f "measure_dev" 2>/dev/null || true
    pkill -9 -f "zyx_lmcache_0.5.5" 2>/dev/null || true
    # Final check: report any GPU residuals
    if command -v nvidia-smi >/dev/null 2>&1; then
        local gpu_procs
        gpu_procs=$(nvidia-smi --query-compute-apps=pid,process_name --format=csv,noheader 2>/dev/null | grep -i "vllm\|lmcache\|python.*serve" || true)
        if [ -n "$gpu_procs" ]; then
            echo "WARNING: residual processes still on GPU:"
            echo "$gpu_procs"
        fi
    fi
    echo "Cleanup complete"
}
trap cleanup INT TERM HUP EXIT

# ========== Step 1: Start 1 LMCache server (shared) ==========
echo "=== Step 1: Start 1 LMCache server (shared mode) ==="
echo "lmcache log: $FILE_NAME"

# NOTE: lmcache's uvicorn background process exits when stdin is closed or SIGHUP
# is received. Must isolate with setsid + < /dev/null, otherwise lmcache dies when
# start_all exits.
setsid bash lmcache_shared.sh > "$FILE_NAME/lmcache_shared.log" 2>&1 < /dev/null &
LMCACHE_PID=$!
echo "LMCache (Port 5556, offload_shared, FDP stream 1-6) PID: $LMCACHE_PID"

# Wait for LMCache server to be ready (detect HTTP port)
# lmcache is the shared dependency for all workloads; abort if it fails to start
if ! wait_for_lmcache_port 8081; then
    echo "ERROR: LMCache server failed to start, aborting"
    exit 1
fi

# ========== Step 2: Start 4 vLLM servers (all connect to lmcache 5556) ==========
echo "=== Step 2: Start 4 vLLM servers (all connect to shared lmcache 5556) ==="
echo "vllm log: $FILE_NAME"

# Before launching, check each GPU has enough free memory; skip the workload if not
# SERVERn_STARTED marks which servers launched successfully, used later to start
# only the corresponding replays
SERVER1_STARTED=0
SERVER2_STARTED=0
SERVER3_STARTED=0
SERVER4_STARTED=0

if check_gpu_free 0; then
    setsid bash server1_kv-cache-tester.sh > "$FILE_NAME/server1_kv-cache-tester.log" 2>&1 < /dev/null &
    SERVER1_PID=$!
    SERVER1_STARTED=1
    echo "Server1_kv-cache-tester (GPU 0, Port 7780) PID: $SERVER1_PID"
else
    echo "Skip Server1_kv-cache-tester (GPU 0 insufficient memory)"
fi

if check_gpu_free 1; then
    setsid bash server2_agentic.sh > "$FILE_NAME/server2_agentic.log" 2>&1 < /dev/null &
    SERVER2_PID=$!
    SERVER2_STARTED=1
    echo "Server2_agentic (GPU 1, Port 7781) PID: $SERVER2_PID"
else
    echo "Skip Server2_agentic (GPU 1 insufficient memory)"
fi

if check_gpu_free 2; then
    setsid bash server3_mooncake.sh > "$FILE_NAME/server3_mooncake.log" 2>&1 < /dev/null &
    SERVER3_PID=$!
    SERVER3_STARTED=1
    echo "Server3_mooncake (GPU 2, Port 7782) PID: $SERVER3_PID"
else
    echo "Skip Server3_mooncake (GPU 2 insufficient memory)"
fi

if check_gpu_free 3; then
    setsid bash server4_User-Centric.sh > "$FILE_NAME/server4_User-Centric.log" 2>&1 < /dev/null &
    SERVER4_PID=$!
    SERVER4_STARTED=1
    echo "Server4_User-Centric (GPU 3, Port 7783) PID: $SERVER4_PID"
else
    echo "Skip Server4_User-Centric (GPU 3 insufficient memory)"
fi

# Wait for the launched vLLM servers to be ready (failures only warn, don't affect others)
echo "=== Wait for vLLM servers to be ready ==="
if [ "$SERVER1_STARTED" = 1 ]; then
    wait_for_port 7780 || { echo "WARNING: Server1 (7780) not ready, will skip its replay"; SERVER1_STARTED=0; }
fi
if [ "$SERVER2_STARTED" = 1 ]; then
    wait_for_port 7781 || { echo "WARNING: Server2 (7781) not ready, will skip its replay"; SERVER2_STARTED=0; }
fi
if [ "$SERVER3_STARTED" = 1 ]; then
    wait_for_port 7782 || { echo "WARNING: Server3 (7782) not ready, will skip its replay"; SERVER3_STARTED=0; }
fi
if [ "$SERVER4_STARTED" = 1 ]; then
    wait_for_port 7783 || { echo "WARNING: Server4 (7783) not ready, will skip its replay"; SERVER4_STARTED=0; }
fi

echo "=== vLLM ready status: S1=$SERVER1_STARTED S2=$SERVER2_STARTED S3=$SERVER3_STARTED S4=$SERVER4_STARTED ==="

# ========== Step 3: Start 4 replays ==========
echo "=== Step 3: Start 4 replays ==="
echo "replay log: $FILE_NAME"

# Only launch replays whose vLLM server is ready, to avoid sending requests to a dead server
if [ "$SERVER1_STARTED" = 1 ]; then
    bash replay1_kv-cache-tester.sh > "$FILE_NAME/replay1_kv-cache-tester.log" 2>&1 &
    REPLAY1_PID=$!
    echo "Replay1_kv-cache-tester PID: $REPLAY1_PID"
else
    echo "Skip Replay1_kv-cache-tester (Server1 not ready)"
fi

if [ "$SERVER2_STARTED" = 1 ]; then
    bash replay2_agentic.sh > "$FILE_NAME/replay2_agentic.log" 2>&1 &
    REPLAY2_PID=$!
    echo "Replay2_agentic PID: $REPLAY2_PID"
else
    echo "Skip Replay2_agentic (Server2 not ready)"
fi

if [ "$SERVER3_STARTED" = 1 ]; then
    bash replay3_mooncake.sh > "$FILE_NAME/replay3_mooncake.log" 2>&1 &
    REPLAY3_PID=$!
    echo "Replay3_mooncake PID: $REPLAY3_PID"
else
    echo "Skip Replay3_mooncake (Server3 not ready)"
fi

if [ "$SERVER4_STARTED" = 1 ]; then
    bash replay4_User-Centric.sh > "$FILE_NAME/replay4_User-Centric.log" 2>&1 &
    REPLAY4_PID=$!
    echo "Replay4_User-Centric PID: $REPLAY4_PID"
else
    echo "Skip Replay4_User-Centric (Server4 not ready)"
fi

# Wait for all replays to finish
# NOTE: once bash traps SIGINT, wait is interrupted and the trap handler runs
# immediately instead of blocking for graceful child shutdown, so Ctrl+C
# triggers cleanup right away.
echo "=== Wait for all replays to finish ==="
[ -n "${REPLAY1_PID:-}" ] && { wait $REPLAY1_PID 2>/dev/null || true; echo "Replay1_kv-cache-tester done"; } || echo "Replay1_kv-cache-tester not started"
[ -n "${REPLAY2_PID:-}" ] && { wait $REPLAY2_PID 2>/dev/null || true; echo "Replay2_agentic done"; } || echo "Replay2_agentic not started"
[ -n "${REPLAY3_PID:-}" ] && { wait $REPLAY3_PID 2>/dev/null || true; echo "Replay3_mooncake done"; } || echo "Replay3_mooncake not started"
[ -n "${REPLAY4_PID:-}" ] && { wait $REPLAY4_PID 2>/dev/null || true; echo "Replay4_User-Centric done"; } || echo "Replay4_User-Centric not started"

echo "=== All done ==="
echo "Log directory: $FILE_NAME"
echo "Output directory: $OUT_FILE_DIR"
