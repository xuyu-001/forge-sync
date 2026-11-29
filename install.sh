#!/bin/sh
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo.' >&2; exit 1; }
cd "$(dirname "$0")"
for command in python3 git curl systemctl; do command -v "$command" >/dev/null; done
git lfs version >/dev/null
python3 -c 'import requests'
install -d -m 755 /usr/local/lib/forge-sync
install -m 644 settings.py sync.py bidirectional.py collaboration.py release_merge.py run.py github-route.py /usr/local/lib/forge-sync/
install -m 755 credential-helper /usr/local/lib/forge-sync/
install -d -m 700 /etc/forge-sync
if [ ! -f /etc/forge-sync/config.json ]; then
    install -m 600 config.example.json /etc/forge-sync/config.json
fi
install -m 644 systemd/forge-sync.service systemd/forge-sync.timer /etc/systemd/system/
systemctl daemon-reload
echo 'Installed. Configure /etc/forge-sync/config.json and the two token files, inspect inventory, then enable the timer.'
