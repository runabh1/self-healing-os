#!/bin/bash
# Deploy and start node_agent on all 3 VMs
# Run via: wsl bash deploy_node_agent.sh

# Load environment variables from .env if present
if [ -f ".env" ]; then
    set -a; source .env; set +a
elif [ -f "../.env" ]; then
    set -a; source "../.env"; set +a
fi

GLOBAL_PASS="${SSH_PASS:-legion}"
GLOBAL_USER="${SSH_USER:-mili}"

VMS=("${NODE1_HOST:-192.168.175.141}" "${NODE2_HOST:-192.168.175.142}" "${NODE3_HOST:-192.168.175.143}")
NODE_IDS=("${NODE1_ID:-node1}" "${NODE2_ID:-node2}" "${NODE3_ID:-node3}")
USERS=("${NODE1_USER:-$GLOBAL_USER}" "${NODE2_USER:-$GLOBAL_USER}" "${NODE3_USER:-$GLOBAL_USER}")
PASSES=("${NODE1_PASS:-$GLOBAL_PASS}" "${NODE2_PASS:-$GLOBAL_PASS}" "${NODE3_PASS:-$GLOBAL_PASS}")

SRC="${NODE_AGENT_SRC:-/home/$GLOBAL_USER/self-healing-os/node_agent}"

if [ ! -d "$SRC" ]; then
    echo "ERROR: Source directory does not exist:"
    echo "  $SRC"
    exit 1
fi

# Install sshpass if missing
if ! command -v sshpass &>/dev/null; then
    sudo apt-get install -y sshpass 2>/dev/null || true
fi

for i in "${!VMS[@]}"; do
    VM="${VMS[$i]}"
    NODE_ID="${NODE_IDS[$i]}"
    USER="${USERS[$i]}"
    PASS="${PASSES[$i]}"
    echo ""
    echo "=========================================="
    echo "Deploying to $VM (node_id=$NODE_ID, user=$USER)..."
    echo "=========================================="

    # Copy node_agent directory
    sshpass -p "$PASS" scp -o StrictHostKeyChecking=no -r "$SRC" "$USER@$VM:~/node_agent" 2>&1
    if [ $? -ne 0 ]; then
        echo "ERROR: scp failed for $VM"
        continue
    fi

    # Install deps and start agent in background (nohup)
    sshpass -p "$PASS" ssh -o StrictHostKeyChecking=no "$USER@$VM" bash <<EOF
set -e
echo "--- Installing requirements on $NODE_ID ---"
cd ~/node_agent

python3 -m venv .venv

source .venv/bin/activate

python -m pip install --upgrade pip

python -m pip install -r requirements.txt

echo "--- Killing any existing agent ---"
pkill -f "python.*agent.py" || true
sleep 1

echo "--- Starting node agent as $NODE_ID on port 8000 ---"
NODE_ID="$NODE_ID" nohup .venv/bin/python agent.py --config config.yaml --skip-baseline > ~/node_agent.log 2>&1 &
echo "Agent PID: \$!"
sleep 2
# Quick health check
curl -sf http://localhost:8000/health && echo "HEALTH OK" || echo "HEALTH CHECK FAILED (may still be starting)"
EOF

    if [ $? -eq 0 ]; then
        echo "SUCCESS: $VM deployed"
    else
        echo "ERROR: failed on $VM"
    fi
done

echo ""
echo "All done. Check each VM's ~/node_agent.log for startup logs."
