#!/bin/bash
# =============================================================
# setup_node.sh — No sudo. Uses ~/.local/bin/pip (get-pip.py).
# =============================================================

NODE_ID="${1:-node1}"
PORT="${2:-8000}"
INSTALL_DIR="$HOME/causal-selfheal"
AGENT_DIR="$INSTALL_DIR/node_agent"
LOG_FILE="$INSTALL_DIR/node_agent_${NODE_ID}.log"
PID_FILE="$INSTALL_DIR/node_agent_${NODE_ID}.pid"
PIP="$HOME/.local/bin/pip3"

echo ""
echo "=============================================="
echo "  Node Setup: $NODE_ID  (port $PORT)"
echo "=============================================="

# ── 1. Kill old agent ─────────────────────────────────────────
if [ -f "$PID_FILE" ]; then
    OLD=$(cat "$PID_FILE")
    echo "[1/5] Stopping old agent (pid=$OLD)..."
    kill "$OLD" 2>/dev/null || true
    sleep 1
    rm -f "$PID_FILE"
else
    echo "[1/5] No old agent running."
fi

# ── 2. Ensure pip is available ────────────────────────────────
echo "[2/5] Checking pip..."
if [ ! -f "$PIP" ]; then
    echo "  pip not found at $PIP — installing via get-pip.py..."
    curl -sS https://bootstrap.pypa.io/get-pip.py | python3 - --break-system-packages 2>/dev/null || \
    curl -sS https://bootstrap.pypa.io/get-pip.py | python3 -
fi

if [ ! -f "$PIP" ]; then
    # Try system pip3 as fallback
    PIP=$(which pip3 2>/dev/null || which pip 2>/dev/null || echo "python3 -m pip")
fi
echo "  Using pip: $PIP"

# ── 3. Install Python deps ────────────────────────────────────
echo "[3/5] Installing Python dependencies..."
cd "$AGENT_DIR"
$PIP install --quiet --break-system-packages \
    "fastapi==0.111.0" \
    "uvicorn[standard]==0.30.1" \
    "psutil==5.9.8" \
    "pyyaml==6.0.1" \
    "httpx==0.27.0" \
    "networkx==3.2.1" \
    2>/dev/null || \
$PIP install --quiet \
    "fastapi==0.111.0" \
    "uvicorn[standard]==0.30.1" \
    "psutil==5.9.8" \
    "pyyaml==6.0.1" \
    "httpx==0.27.0" \
    "networkx==3.2.1"
echo "  Dependencies installed."

# ── 4. Write config ───────────────────────────────────────────
echo "[4/5] Writing config.yaml..."
cat > "$AGENT_DIR/config.yaml" << YAML
node_id: "$NODE_ID"
collection_interval_sec: 1.0
baseline_minutes: 1.0
anomaly_threshold: 0.6
host: "0.0.0.0"
port: $PORT
YAML

# ── 5. Start agent ────────────────────────────────────────────
echo "[5/5] Starting node agent..."
cd "$AGENT_DIR"
nohup python3 agent.py --config config.yaml --skip-baseline \
    > "$LOG_FILE" 2>&1 &
echo $! > "$PID_FILE"
echo "  PID=$(cat $PID_FILE)  Log=$LOG_FILE"

# Wait for HTTP
echo ""
echo "  Waiting for agent on port $PORT..."
for i in $(seq 1 20); do
    sleep 2
    if curl -sf "http://localhost:$PORT/health" > /dev/null 2>&1; then
        echo "  ✓ Agent is UP!"
        curl -s "http://localhost:$PORT/health"
        echo ""
        break
    fi
    if [ "$i" -eq 20 ]; then
        echo "  ✗ Agent did not start. Last log:"
        tail -25 "$LOG_FILE"
    fi
done

echo ""
echo "=============================================="
echo "  $NODE_ID ready"
echo "  URL  : http://$(hostname -I | awk '{print $1}'):$PORT/health"
echo "  Stop : kill \$(cat $PID_FILE)"
echo "  Log  : tail -f $LOG_FILE"
echo "=============================================="
