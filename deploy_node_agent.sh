#!/bin/bash
# Deploy and start node_agent on all 3 VMs
# Run via: wsl bash deploy_node_agent.sh

PASS="legion"
USER="mili"
VMS=("192.168.175.141" "192.168.175.142" "192.168.175.143")
NODE_IDS=("node1" "node2" "node3")
SRC="/home/mili/self-healing-os/node_agent"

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
    echo ""
    echo "=========================================="
    echo "Deploying to $VM (node_id=$NODE_ID)..."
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
NODE_ID="$NODE_ID" nohup .venv/bin/python agent.py --config config.yaml > ~/node_agent.log 2>&1 &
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
