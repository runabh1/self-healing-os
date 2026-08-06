#!/bin/bash
# =============================================================
# setup_aggregator.sh — NO SUDO REQUIRED
# Uses pip --break-system-packages + nohup (no systemd).
# =============================================================

INSTALL_DIR="$HOME/causal-selfheal"
PORT="${1:-9000}"
LOG_FILE="$INSTALL_DIR/aggregator.log"
PID_FILE="$INSTALL_DIR/aggregator.pid"

echo ""
echo "=============================================="
echo "  Aggregator Setup (port $PORT)"
echo "=============================================="

# ── 1. Kill existing aggregator ───────────────────────────────
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    echo "[1/4] Stopping old aggregator (pid=$OLD_PID) ..."
    kill "$OLD_PID" 2>/dev/null || true
    rm -f "$PID_FILE"
    sleep 1
else
    echo "[1/4] No existing aggregator to stop."
fi

# ── 2. Install deps (no sudo, no venv) ───────────────────────
echo "[2/4] Installing Python dependencies (may take 3-5 min for causal-learn) ..."
cd "$INSTALL_DIR/aggregator"

python3 -m pip install --quiet --break-system-packages --upgrade pip 2>/dev/null || true
python3 -m pip install --quiet --break-system-packages -r requirements.txt

# causal-learn separately (large package)
python3 -m pip install --quiet --break-system-packages "causal-learn==0.1.3.8" 2>/dev/null || \
    echo "  [WARN] causal-learn unavailable -- Granger only mode"

echo "  Dependencies installed."

# ── 3. Show config ────────────────────────────────────────────
echo "[3/4] Config:"
cat config.yaml

# ── 4. Start aggregator ───────────────────────────────────────
echo "[4/4] Starting aggregator in background (dry-run) ..."
nohup python3 main.py --config config.yaml --dry-run \
    > "$LOG_FILE" 2>&1 &
echo $! > "$PID_FILE"
echo "  PID=$(cat $PID_FILE)  Log=$LOG_FILE"

echo ""
echo "  Waiting for aggregator on port $PORT ..."
for i in $(seq 1 25); do
    sleep 3
    if curl -sf "http://localhost:$PORT/health" > /dev/null 2>&1; then
        echo "  Aggregator is UP!"
        curl -s "http://localhost:$PORT/health"
        echo ""
        break
    fi
    echo "  ... ($i/25) checking..."
    if [ $i -eq 25 ]; then
        echo "  Did not start in time. Check log:"
        tail -25 "$LOG_FILE"
    fi
done

echo ""
echo "=============================================="
echo "  AGGREGATOR READY"
echo "  Health : http://$(hostname -I | awk '{print $1}'):$PORT/health"
echo "  Graph  : http://$(hostname -I | awk '{print $1}'):$PORT/graph"
echo "  Log    : tail -f $LOG_FILE"
echo "  Stop   : kill \$(cat $PID_FILE)"
echo "=============================================="
