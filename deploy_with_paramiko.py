import paramiko
import os
import time
import tarfile

password = "Runabh1"
username = "arunabh"
vms = [
    {"ip": "192.168.56.101", "node_id": "node1"},
    {"ip": "192.168.56.102", "node_id": "node2"},
    {"ip": "192.168.56.103", "node_id": "node3"},
]
src_dir = r"C:\Users\aruna\OneDrive\Desktop\new hackathon\node_agent"

def deploy():
    # compress node_agent
    tar_path = "node_agent.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(src_dir, arcname="node_agent")
    
    for vm in vms:
        ip = vm["ip"]
        node_id = vm["node_id"]
        print(f"\n--- Deploying to {ip} ({node_id}) ---")
        try:
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(ip, username=username, password=password, timeout=5)
            
            sftp = ssh.open_sftp()
            print("Uploading files...")
            sftp.put(tar_path, "node_agent.tar.gz")
            sftp.close()
            
            print("Extracting & Starting...")
            commands = [
                "pkill -f 'python.*agent.py' || true",
                "rm -rf ~/node_agent && tar -xzf node_agent.tar.gz",
                "cd node_agent && pip3 install -r requirements.txt",
                f"cd node_agent && NODE_ID={node_id} nohup python3 agent.py --config config.yaml --skip-baseline > ~/node_agent.log 2>&1 &"
            ]
            for cmd in commands:
                stdin, stdout, stderr = ssh.exec_command(cmd)
                stdout.channel.recv_exit_status() # wait for command to finish
                
            print("Checking health...")
            time.sleep(2)
            stdin, stdout, stderr = ssh.exec_command("curl -sf http://localhost:8000/health")
            out = stdout.read().decode()
            if out:
                print(f"Health OK: {out}")
            else:
                print("Health check failed (may still be starting up).")
                
            ssh.close()
        except Exception as e:
            print(f"Error on {ip}: {e}")

if __name__ == "__main__":
    deploy()
