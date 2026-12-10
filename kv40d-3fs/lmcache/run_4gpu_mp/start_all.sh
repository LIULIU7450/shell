#!/bin/bash
# Run four workloads in parallel on four GPUs (LMCache MP mode)
# Each workload has its own lmcache server + vllm server
#
# Workload 1 (kv-cache-tester): GPU 0, vLLM Port 7780, LMCache Port 5556, SSD: offload_GPU0
# Workload 2 (agentic):          GPU 1, vLLM Port 7781, LMCache Port 5557, SSD: offload_GPU1
# Workload 3 (mooncake):         GPU 2, vLLM Port 7782, LMCache Port 5558, SSD: offload_GPU2
# Workload 4 (User-Centric):     GPU 3, vLLM Port 7783, LMCache Port 5559, SSD: offload_GPU3

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Clean up leftover offload directories from the previous run
rm -rf /mnt/fdp_161/offload_GPU0
rm -rf /mnt/fdp_161/offload_GPU1
rm -rf /mnt/fdp_161/offload_GPU2
rm -rf /mnt/fdp_161/offload_GPU3

# Create log directory
LOG_DIR="$SCRIPT_DIR/log"
FILE_NAME="$LOG_DIR/mp_$(date +%m%d_%H%M)"
FDP_SSD="/dev/nvme3n1"
mkdir -p "$FILE_NAME"

# Copy scripts and configs into the log directory for later reference
cp "$SCRIPT_DIR"/server*.sh "$SCRIPT_DIR"/lmcache*.sh "$SCRIPT_DIR"/replay*.sh "$FILE_NAME"/

# SERVER_LOG_DIR="$LOG_DIR/server"
# REPLAY_LOG_DIR="$LOG_DIR/replay"
# mkdir -p "$SERVER_LOG_DIR" "$REPLAY_LOG_DIR"

QPS=32
TEXT="lru_mp"
# Unified run duration (seconds) for all four replays
DURATION="${DURATION:-100}"
DURATION=1000
export DURATION
echo "QPS=${QPS}, DURATION=${DURATION}"

# Replay output directory
OUT_FILE_DIR=/mnt/sdd/zyx/benchmarks/run_4gpu_mp_$(date +%m%d_%H%M)
export OUT_FILE_DIR
mkdir -p "$OUT_FILE_DIR"
echo "OUT_FILE_DIR=$OUT_FILE_DIR"

# IO statistics
iostat -xmt 1 -d "$FDP_SSD" >${FILE_NAME}/io_qps${QPS}_${TEXT}.log &
IOSTAT_PID=$!

python measure_dev -d "$FDP_SSD" -i 60 > ${FILE_NAME}/waf_qps${QPS}_${TEXT}.csv &
MEASURE_PID=$!

# Function: wait for a port to become ready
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

# Function: wait for lmcache server to be ready
# Note: lmcache --port (ZMQ) cannot be detected by ss, so we check --http-port (standard TCP) instead
# Usage: wait_for_lmcache_port <http_port>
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
# Note: trapping only EXIT means hard exits caused by Ctrl+C (SIGINT) / closing the
# terminal (SIGHUP) / kill (SIGTERM) often skip the EXIT trap. Instead we trap
# INT/TERM/HUP/EXIT together, with an idempotent guard to prevent re-entry.
CLEANUP_DONE=0
cleanup() {
    [ "$CLEANUP_DONE" = 1 ] && return 0
    CLEANUP_DONE=1
    # Disable traps first to prevent re-entry if another signal arrives during cleanup
    trap - INT TERM HUP EXIT
    echo "Cleaning up all processes..."
    # Stop the four replays first (send SIGINT to let aiperf shut down gracefully)
    [ -n "${REPLAY1_PID:-}" ] && kill -INT $REPLAY1_PID 2>/dev/null || true
    [ -n "${REPLAY2_PID:-}" ] && kill -INT $REPLAY2_PID 2>/dev/null || true
    [ -n "${REPLAY3_PID:-}" ] && kill -INT $REPLAY3_PID 2>/dev/null || true
    [ -n "${REPLAY4_PID:-}" ] && kill -INT $REPLAY4_PID 2>/dev/null || true
    # Stop the four vllm server main processes
    [ -n "${SERVER1_PID:-}" ] && kill $SERVER1_PID 2>/dev/null || true
    [ -n "${SERVER2_PID:-}" ] && kill $SERVER2_PID 2>/dev/null || true
    [ -n "${SERVER3_PID:-}" ] && kill $SERVER3_PID 2>/dev/null || true
    [ -n "${SERVER4_PID:-}" ] && kill $SERVER4_PID 2>/dev/null || true
    # Stop the four lmcache servers
    [ -n "${LMCACHE1_PID:-}" ] && kill $LMCACHE1_PID 2>/dev/null || true
    [ -n "${LMCACHE2_PID:-}" ] && kill $LMCACHE2_PID 2>/dev/null || true
    [ -n "${LMCACHE3_PID:-}" ] && kill $LMCACHE3_PID 2>/dev/null || true
    [ -n "${LMCACHE4_PID:-}" ] && kill $LMCACHE4_PID 2>/dev/null || true
    # Stop iostat and measure_dev
    [ -n "${IOSTAT_PID:-}" ] && kill $IOSTAT_PID 2>/dev/null || true
    [ -n "${MEASURE_PID:-}" ] && kill $MEASURE_PID 2>/dev/null || true
    sleep 3
    # Fallback: clean up leftovers by command name (vllm-forked EngineCore, aiperf workers, etc.)
    pkill -f "vllm serve" 2>/dev/null || true
    # pkill -f "VLLM::EngineCore" 2>/dev/null || true
    pkill -f "lmcache server" 2>/dev/null || true
    pkill -f "aiperf" 2>/dev/null || true
    pkill -f "trace_replay_tester" 2>/dev/null || true
    pkill -f "iostat" 2>/dev/null || true
    pkill -f "measure_dev" 2>/dev/null || true
    pkill -f "zyx_lmcache_0.5.5" 2>/dev/null || true
    sleep 2
    # Force kill any stubborn processes
    pkill -9 -f "vllm" 2>/dev/null || true
    pkill -9 -f "lmcache" 2>/dev/null || true
    pkill -9 -f "aiperf" 2>/dev/null || true
    pkill -9 -f "iostat" 2>/dev/null || true
    pkill -9 -f "measure_dev" 2>/dev/null || true
    echo "Cleanup complete"
}
trap cleanup INT TERM HUP EXIT

# ========== Step 1: Start four LMCache servers ==========
echo "=== Step 1: Start four LMCache servers ==="
echo "lmcache logs: $FILE_NAME"

# Note: lmcache's uvicorn background process exits on stdin close / SIGHUP,
# so it must be isolated with setsid + < /dev/null, otherwise lmcache exits
# when start_all exits.
setsid bash lmcache1_kv-cache-tester.sh > "$FILE_NAME/lmcache1_kv-cache-tester.log" 2>&1 < /dev/null &
LMCACHE1_PID=$!
echo "LMCache1 (Port 5556, offload_GPU0) PID: $LMCACHE1_PID"

setsid bash lmcache2_agentic.sh > "$FILE_NAME/lmcache2_agentic.log" 2>&1 < /dev/null &
LMCACHE2_PID=$!
echo "LMCache2 (Port 5557, offload_GPU1) PID: $LMCACHE2_PID"

setsid bash lmcache3_mooncake.sh > "$FILE_NAME/lmcache3_mooncake.log" 2>&1 < /dev/null &
LMCACHE3_PID=$!
echo "LMCache3 (Port 5558, offload_GPU2) PID: $LMCACHE3_PID"

setsid bash lmcache4_User-Centric.sh > "$FILE_NAME/lmcache4_User-Centric.log" 2>&1 < /dev/null &
LMCACHE4_PID=$!
echo "LMCache4 (Port 5559, offload_GPU3) PID: $LMCACHE4_PID"

# Wait for all four LMCache servers to be ready (check HTTP ports)
wait_for_lmcache_port 8081
wait_for_lmcache_port 8082
wait_for_lmcache_port 8083
wait_for_lmcache_port 8084

# ========== Step 2: Start four vLLM servers ==========
echo "=== Step 2: Start four vLLM servers ==="
echo "vllm logs: $FILE_NAME"

setsid bash server1_kv-cache-tester.sh > "$FILE_NAME/server1_kv-cache-tester.log" 2>&1 < /dev/null &
SERVER1_PID=$!
echo "Server1_kv-cache-tester (GPU 0, Port 7780) PID: $SERVER1_PID"

setsid bash server2_agentic.sh > "$FILE_NAME/server2_agentic.log" 2>&1 < /dev/null &
SERVER2_PID=$!
echo "Server2_agentic (GPU 1, Port 7781) PID: $SERVER2_PID"

setsid bash server3_mooncake.sh > "$FILE_NAME/server3_mooncake.log" 2>&1 < /dev/null &
SERVER3_PID=$!
echo "Server3_mooncake (GPU 2, Port 7782) PID: $SERVER3_PID"

setsid bash server4_User-Centric.sh > "$FILE_NAME/server4_User-Centric.log" 2>&1 < /dev/null &
SERVER4_PID=$!
echo "Server4_User-Centric (GPU 3, Port 7783) PID: $SERVER4_PID"

# Wait for all vLLM servers to be ready
wait_for_port 7780
wait_for_port 7781
wait_for_port 7782
wait_for_port 7783

# ========== Step 3: Start four replays ==========
echo "=== Step 3: Start four replays ==="
echo "replay logs: $FILE_NAME"

bash replay1_kv-cache-tester.sh > "$FILE_NAME/replay1_kv-cache-tester.log" 2>&1 &
REPLAY1_PID=$!
echo "Replay1_kv-cache-tester PID: $REPLAY1_PID"

bash replay2_agentic.sh > "$FILE_NAME/replay2_agentic.log" 2>&1 &
REPLAY2_PID=$!
echo "Replay2_agentic PID: $REPLAY2_PID"

bash replay3_mooncake.sh > "$FILE_NAME/replay3_mooncake.log" 2>&1 &
REPLAY3_PID=$!
echo "Replay3_mooncake PID: $REPLAY3_PID"

bash replay4_User-Centric.sh > "$FILE_NAME/replay4_User-Centric.log" 2>&1 &
REPLAY4_PID=$!
echo "Replay4_User-Centric PID: $REPLAY4_PID"

# Wait for all replays to finish
# Note: once SIGINT is trapped, wait is interrupted and the trap handler runs
# immediately, without blocking on child graceful shutdown, so Ctrl+C triggers
# cleanup right away.
echo "=== Waiting for all replays to finish ==="
wait $REPLAY1_PID 2>/dev/null || true
echo "Replay1_kv-cache-tester finished"
wait $REPLAY2_PID 2>/dev/null || true
echo "Replay2_agentic finished"
wait $REPLAY3_PID 2>/dev/null || true
echo "Replay3_mooncake finished"
wait $REPLAY4_PID 2>/dev/null || true
echo "Replay4_User-Centric finished"

echo "=== All done ==="
echo "Log directory: $FILE_NAME"
echo "Output directory: $OUT_FILE_DIR"
