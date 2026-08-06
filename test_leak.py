import paramiko
import time

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect('192.168.56.102', username='arunabh', password='Runabh1', timeout=5)

leak_script = '''
import time
l = []
while True:
    l.append('A' * 1024 * 1024)
    time.sleep(0.5)
'''

# Escape quotes for echo
ssh.exec_command(f'echo "{leak_script}" > /tmp/leak.py')
ssh.exec_command('nohup python3 /tmp/leak.py > /dev/null 2>&1 &')
time.sleep(3)

stdin, stdout, stderr = ssh.exec_command('top -b -o %MEM -n 1 | head -n 15')
print(stdout.read().decode())
ssh.close()
