#!/usr/bin/env python3
"""
Dashboard — Flask server for the Causal Self-Healing OS dashboard.

Serves the static SPA and proxies API calls to the aggregator.
Fault injection is performed via SSH directly into real VM nodes.
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
from pathlib import Path
from typing import Optional

import requests
from flask import Flask, jsonify, render_template, request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dashboard")

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.jinja_env.auto_reload = True
app.jinja_env.cache.clear()

import os

def _load_env_file():
    for env_path in [Path(".env"), Path(__file__).parent.parent / ".env"]:
        if env_path.exists():
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            break

_load_env_file()

AGGREGATOR_URL = os.environ.get("AGGREGATOR_URL") or f"http://{os.environ.get('MAIN_HOST', 'localhost')}:{os.environ.get('AGGREGATOR_PORT', '9000')}"

default_user = os.environ.get("SSH_USER", "mili")
default_pass = os.environ.get("SSH_PASS", "legion")

VM_SSH_CONFIG = {
    os.environ.get("NODE1_ID", "node1"): {
        "host": os.environ.get("NODE1_HOST", "192.168.175.141"),
        "user": os.environ.get("NODE1_USER") or default_user,
        "password": os.environ.get("NODE1_PASS") or default_pass,
    },
    os.environ.get("NODE2_ID", "node2"): {
        "host": os.environ.get("NODE2_HOST", "192.168.175.142"),
        "user": os.environ.get("NODE2_USER") or default_user,
        "password": os.environ.get("NODE2_PASS") or default_pass,
    },
    os.environ.get("NODE3_ID", "node3"): {
        "host": os.environ.get("NODE3_HOST", "192.168.175.143"),
        "user": os.environ.get("NODE3_USER") or default_user,
        "password": os.environ.get("NODE3_PASS") or default_pass,
    },
}

# Fault injection scripts that run on the VM
FAULT_SCRIPTS = {
    "memory_leak": """
import time, signal, sys
l = []
def stop(s, f): sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while True:
    l.append('A' * 1024 * 1024 * 5)  # 5MB per tick
    time.sleep(0.05)
""",
    "fd_exhaustion": """
import time, signal, sys, os
fds = []
def stop(s, f):
    for fd in fds:
        try: os.close(fd)
        except: pass
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while True:
    for _ in range(100):
        try: fds.append(os.open('/dev/null', os.O_RDONLY))
        except OSError: pass
    time.sleep(0.05)
""",
    "cpu_spike": """
import time, signal, sys, threading
running = True
def stop(s, f):
    global running
    running = False
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
def spin():
    while running: pass
threads = [threading.Thread(target=spin, daemon=True) for _ in range(4)]
for t in threads: t.start()
while running: time.sleep(1)
""",
}

# Active injections: { node_id: { "pid": int, "fault": str, "started_at": float } }
_active_injections: dict[str, dict] = {}
_injection_lock = threading.Lock()


def _ssh_exec(node_id: str, cmd: str, timeout: int = 10) -> tuple[str, str, int]:
    """Run a command on a VM via SSH. Returns (stdout, stderr, exit_code)."""
    try:
        import paramiko
        cfg = VM_SSH_CONFIG[node_id]
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg["host"], username=cfg["user"], password=cfg["password"], timeout=timeout)
        stdin, stdout, stderr = ssh.exec_command(cmd)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode().strip()
        err = stderr.read().decode().strip()
        ssh.close()
        return out, err, exit_code
    except Exception as e:
        logger.error("SSH exec failed for %s: %s", node_id, e)
        return "", str(e), 1


def _proxy(path: str, timeout: int = 15):
    """Proxy a GET request to the aggregator."""
    try:
        resp = requests.get(f"{AGGREGATOR_URL}/{path.lstrip('/')}", timeout=timeout)
        resp.raise_for_status()
        return jsonify(resp.json())
    except requests.exceptions.RequestException as e:
        logger.warning("Aggregator proxy failed for %s: %s", path, e)
        return jsonify({"error": str(e)}), 503


@app.route("/")
def index():
    return render_template("index.html", aggregator_url=AGGREGATOR_URL)


@app.route("/api/graph")
def graph():
    return _proxy("/graph")


@app.route("/api/incidents")
def incidents():
    return _proxy("/incidents")


@app.route("/api/health")
def health():
    return _proxy("/health")


@app.route("/api/inject", methods=["POST"])
def inject():
    """Inject or stop a fault on a real VM via SSH."""
    body = request.get_json(force=True) or {}
    node_id   = body.get("node_id", "node1")
    fault     = body.get("fault", "none")
    duration  = int(body.get("duration_sec", 60))

    if node_id not in VM_SSH_CONFIG:
        return jsonify({"error": f"Unknown node_id: {node_id}"}), 400

    # ── STOP ──────────────────────────────────────────────────────────
    if fault == "none":
        with _injection_lock:
            active = _active_injections.pop(node_id, None)

        if active:
            pid = active.get("pid")
            if pid:
                out, err, rc = _ssh_exec(node_id, f"kill {pid} 2>/dev/null || true")
            # Also kill any lingering fault scripts
            _ssh_exec(node_id, "pkill -f 'fault_run.py' 2>/dev/null || true")
            logger.info("Fault stopped on %s (was: %s, pid=%s)", node_id, active.get("fault"), pid)
            return jsonify({"ok": True, "stopped": active.get("fault"), "node_id": node_id})
        else:
            return jsonify({"ok": True, "stopped": None, "node_id": node_id, "note": "nothing active"})

    # ── INJECT ────────────────────────────────────────────────────────
    if fault not in FAULT_SCRIPTS:
        return jsonify({"error": f"Unknown fault type: {fault}. Valid: {list(FAULT_SCRIPTS)}"}), 400

    # Kill any existing injection first
    with _injection_lock:
        existing = _active_injections.get(node_id)
    if existing:
        _ssh_exec(node_id, f"kill {existing.get('pid', 0)} 2>/dev/null; pkill -f 'fault_run.py' 2>/dev/null || true")

    # Write the fault script to the VM
    script = FAULT_SCRIPTS[fault]
    escaped = script.replace("'", "'\\''")
    write_cmd = f"printf '%s' '{escaped}' > /tmp/fault_run.py"
    _ssh_exec(node_id, write_cmd)

    # Launch it in background, capture PID
    launch_cmd = (
        f"nohup python3 /tmp/fault_run.py > /tmp/fault_run.log 2>&1 & echo $!"
    )
    out, err, rc = _ssh_exec(node_id, launch_cmd)
    pid = int(out.strip()) if out.strip().isdigit() else None

    with _injection_lock:
        _active_injections[node_id] = {
            "fault": fault,
            "pid": pid,
            "started_at": time.time(),
            "duration_sec": duration,
        }

    logger.info("Fault injected: node=%s fault=%s pid=%s duration=%ss", node_id, fault, pid, duration)

    # Auto-stop after duration in a background thread
    def _auto_stop():
        time.sleep(duration)
        with _injection_lock:
            still_active = _active_injections.get(node_id)
        if still_active and still_active.get("pid") == pid:
            _ssh_exec(node_id, f"kill {pid} 2>/dev/null || true")
            _ssh_exec(node_id, "pkill -f 'fault_run.py' 2>/dev/null || true")
            with _injection_lock:
                _active_injections.pop(node_id, None)
            logger.info("Auto-stopped fault %s on %s after %ss", fault, node_id, duration)

    t = threading.Thread(target=_auto_stop, daemon=True)
    t.start()

    return jsonify({"ok": True, "node_id": node_id, "fault": fault, "pid": pid, "duration_sec": duration})


@app.route("/api/inject/status")
def inject_status():
    """Return active fault state + online status for all nodes."""
    statuses = {}
    for node_id, cfg in VM_SSH_CONFIG.items():
        # Quick TCP reachability check
        try:
            import socket
            s = socket.create_connection((cfg["host"], 8000), timeout=2)
            s.close()
            online = True
        except Exception:
            online = False

        with _injection_lock:
            active = _active_injections.get(node_id)

        statuses[node_id] = {
            "online": online,
            "active_fault": active["fault"] if active else None,
            "pid": active.get("pid") if active else None,
            "elapsed_sec": round(time.time() - active["started_at"], 1) if active else None,
        }

    return jsonify(statuses)


if __name__ == "__main__":
    import os
    from flask_socketio import SocketIO
    socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--aggregator", default=os.environ.get("AGGREGATOR_URL", "http://localhost:9000"))
    args = parser.parse_args()

    AGGREGATOR_URL = args.aggregator
    logger.info(f"Dashboard starting on {args.host}:{args.port}, aggregator={AGGREGATOR_URL}")
    socketio.run(app, host=args.host, port=args.port, debug=False, allow_unsafe_werkzeug=True)


