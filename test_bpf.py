import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect('192.168.56.101', username='arunabh', password='Runabh1', timeout=5)
stdin, stdout, stderr = ssh.exec_command("echo Runabh1 | sudo -S bpftrace -e 'BEGIN { printf(\"bpf ok\\n\"); exit(); }'")
print(stdout.read().decode())
print("STDERR:", stderr.read().decode())
ssh.close()
