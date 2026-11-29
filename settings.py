"""Configuration contains account names and URLs; tokens are separate files."""
import ipaddress
import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

CONFIG_PATH = Path(os.environ.get('FORGE_SYNC_CONFIG', '/etc/forge-sync/config.json'))
CONFIG = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
ACCOUNT = CONFIG['github_user'].casefold()
OWNER = CONFIG['gitea_user'].casefold()
for value in (ACCOUNT, OWNER):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_.-]*', value):
        raise ValueError('invalid personal account name')
LOCAL = CONFIG['gitea_url'].rstrip('/')
parsed = urlparse(LOCAL)
if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
    raise ValueError('gitea_url must be an HTTP(S) URL without credentials, query or fragment')
try:
    loopback = ipaddress.ip_address(parsed.hostname).is_loopback
except ValueError:
    loopback = parsed.hostname == 'localhost'
if parsed.scheme == 'http' and not loopback:
    raise ValueError('unencrypted Gitea connections are only supported on loopback')
BASE = Path(CONFIG.get('state_dir', '/var/lib/forge-sync'))
if not BASE.is_absolute():
    raise ValueError('state_dir must be absolute')
CREDS = Path(os.environ.get('CREDENTIALS_DIRECTORY', '/etc/forge-sync'))
if not re.fullmatch(r'[a-zA-Z0-9_-]+', CONFIG.get('marker_prefix','forge-sync')):
    raise ValueError('invalid marker_prefix')
