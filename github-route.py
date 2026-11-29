"""Select a recently resolved GitHub HTTPS endpoint after a credential-free Git probe."""
import concurrent.futures
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import time

host = 'github.com'
from settings import BASE as base
base.mkdir(parents=True, exist_ok=True)
cache = base / 'github-addresses.json'
config = base / 'github-route-ip'
now = time.time()
try:
    addresses = {ip: ts for ip, ts in json.loads(cache.read_text()).items() if 0 <= now - ts < 86400 and ipaddress.IPv4Address(ip).is_global}
except (OSError, ValueError):
    addresses = {}
for _ in range(3):
    try:
        for *_, address in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
            if ipaddress.IPv4Address(address[0]).is_global:
                addresses[address[0]] = now
    except OSError:
        pass
    time.sleep(.1)

def probe(ip):
    start = time.monotonic()
    response = subprocess.run([
        'curl', '--silent', '--fail', '--noproxy', '*', '--connect-timeout', '3', '--max-time', '7',
        '--resolve', f'{host}:443:{ip}',
        'https://github.com/git/git.git/info/refs?service=git-upload-pack',
    ], capture_output=True)
    valid = response.returncode == 0 and b'# service=git-upload-pack' in response.stdout[:100]
    return (time.monotonic() - start, ip) if valid else (float('inf'), ip)

if any(os.environ.get(k) for k in ('HTTPS_PROXY','https_proxy','ALL_PROXY','all_proxy')):
    config.unlink(missing_ok=True)
else:
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        elapsed, ip = min(pool.map(probe, list(addresses)[:12]), default=(float('inf'), None))
    tmp = config.with_suffix('.tmp')
    tmp.write_text(ip+'\n' if elapsed != float('inf') else '')
    tmp.replace(config)
    cache.write_text(json.dumps(addresses))
    print('GitHub TLS and Git probe:', f'{elapsed:.2f}s' if elapsed!=float('inf') else 'use normal DNS',flush=True)
