#!/bin/bash
# deploy_node.sh — copy files + install deps + start agent
# Usage: bash deploy_node.sh <node_id> <node_ip> <port>

set -e

NODE_ID="${1:-node1}"
NODE_IP="${2:-192.168.56.101}"
PORT="${3:-8000}"
USER="arunabh"
REMOTE="$USER@$NODE_IP"
REMOTE_DIR="/home/$USER/causal-selfheal"
SRC_DIR="$(dirname "$0")/.."

echo "==========================================="
echo "  Deploying $NODE_ID → $NODE_IP:$PORT"
echo "==========================================="

# 1. Copy files
echo "[1/4] Copying files..."
scp -o StrictHostKeyChecking=no -r "$SRC_DIR/node_agent" "$REMOTE:$REMOTE_DIR/"
scp -o StrictHostKeyChecking=no "$SRC_DIR/scripts/setup_node.sh" "$REMOTE:$REMOTE_DIR/scripts/setup_node.sh"

# 2. Run setup remotely
echo "[2/4] Running remote setup..."
ssh -o StrictHostKeyChecking=no "$REMOTE" "bash $REMOTE_DIR/scripts/setup_node.sh $NODE_ID $PORT"

echo "==========================================="
echo "  DONE: $NODE_ID"
echo "  Health: http://$NODE_IP:$PORT/health"
echo "==========================================="
