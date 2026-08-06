import requests
import json
import sys
import time

nodes = ["192.168.56.101", "192.168.56.102", "192.168.56.103"]
results = {}

for ip in nodes:
    print(f"=== {ip} ===")
    try:
        r_health = requests.get(f"http://{ip}:8000/health", timeout=5)
        health_data = r_health.json()
        print(f"Health: {health_data['status']} (uptime: {health_data['uptime_sec']}s)")
        
        r_metrics = requests.get(f"http://{ip}:8000/metrics", timeout=5)
        metrics_data = r_metrics.json()
        procs = metrics_data.get("processes", [])
        names = {p["name"] for p in procs}
        print(f"Metrics: {len(procs)} processes, {len(names)} unique names.")
        print(f"Sample names: {list(names)[:5]}")
        
    except Exception as e:
        print(f"Error: {e}")
    print()
