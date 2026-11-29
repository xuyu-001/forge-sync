"""Transport and storage primitives shared by the synchronization workers."""
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import signal
import subprocess as sp
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlparse
import requests
from settings import CONFIG, BASE, ACCOUNT, OWNER, LOCAL, CREDS

GH = 'https://api.github.com'
GH_TOKEN = (CREDS / 'github-token').read_text().strip()
LOCAL_TOKEN = (CREDS / 'gitea-token').read_text().strip()
SRC_HEADERS = {'Authorization': 'Bearer ' + GH_TOKEN, 'Accept': 'application/vnd.github+json'}
DST_HEADERS = {'Authorization': 'token ' + LOCAL_TOKEN}
HELPER = str(Path(__file__).with_name('credential-helper'))


def log(s):
    print(s, flush=True)


def api(base, path, *, method='GET', data=None, missing=False):
    for attempt in range(4):
        try:
            resp = requests.request(method, base + path, headers=SRC_HEADERS if base == GH else DST_HEADERS,
                                    json=data, timeout=(6,45), allow_redirects=False)
            if missing and resp.status_code == 404:
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                raise RuntimeError(f'{resp.status_code} {path.split("?")[0]}')
            if not 200 <= resp.status_code < 300:
                raise ValueError(f'{method} {path.split("?")[0]}: HTTP {resp.status_code}')
            return resp.json() if resp.content else {}
        except (requests.ConnectionError, requests.Timeout, RuntimeError):
            if attempt == 3 or method != 'GET':
                raise
            time.sleep(2 ** attempt)


def pages(base,path):
    result = []
    key = 'per_page' if base == GH else 'limit'
    limit = 100 if base == GH else 50
    for n in range(1,10001):
        part = api(base, path + ('&' if '?' in path else '?') + f'{key}={limit}&page={n}')
        result.extend(part)
        if len(part) < limit:
            return result
    raise RuntimeError('pagination exceeded')


def git(args, cwd=None, attempts=1, timeout=420):
    for i in range(attempts):
        route = BASE / 'github-route-ip'
        extra = []
        if i % 2 == 0 and route.is_file() and time.time()-route.stat().st_mtime<86400:
            try:
                addr = ipaddress.IPv4Address(route.read_text().strip())
                if addr.is_global: extra = ['-c','http.curloptResolve=github.com:443:'+str(addr)]
            except ValueError:
                pass
        p = run_process(['git',*extra,'-c','credential.helper=','-c','credential.helper='+HELPER,
                    '-c','http.version=HTTP/1.1',
                    '-c','http.lowSpeedLimit=1024','-c','http.lowSpeedTime=35',
                    '-c','http.followRedirects=false','-c','protocol.allow=never',
                    '-c','protocol.https.allow=always','-c','protocol.http.allow=always',*args],
                   cwd=cwd, capture_output=True,text=True,timeout=timeout,
                   env={**os.environ,'GIT_TERMINAL_PROMPT':'0','GIT_CONFIG_NOSYSTEM':'1',
                        'GIT_CONFIG_GLOBAL':'/dev/null','GIT_LFS_SKIP_SMUDGE':'1'})
        if p.returncode==0:
            return p.stdout.strip()
        if i+1<attempts:
            time.sleep(2**i)
    # URLs use no userinfo. Never log credential helper output or signed asset URLs.
    text = re.sub(r'https?://\S+', '[remote]', p.stderr)
    raise RuntimeError('git '+args[0]+' '+text[-420:].strip())


def store_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    b=json.dumps(value,ensure_ascii=False,indent=1,sort_keys=True)+'\n'
    tmp=path.with_suffix('.partial')
    tmp.write_text(b, encoding='utf-8')
    tmp.replace(path)


def dest_api(name,tail=''):
    return '/api/v1/repos/'+OWNER+'/'+quote(name,safe='')+tail


def repo_url(name):
    return LOCAL+'/'+OWNER+'/'+quote(name,safe='')+'.git'


def make_repo(name,private,desc,branch):
    data=api(LOCAL,'/api/v1/user/repos',method='POST',data={'name':name,'private':private,
             'description':desc,'default_branch':branch,'auto_init':False})
    # Imported Gitea workflows are disabled on newly created repositories.
    api(LOCAL,dest_api(name),method='PATCH',data={'has_actions':False})
    return data


def refs(text):
    return {ref:sha for sha,ref in (line.split() for line in text.splitlines()) if not ref.endswith('^{}')}


def download_asset(asset,path):
    expected=asset.get('digest') or ''
    for i in range(4):
        try:
            with requests.get(asset['url'],headers={**SRC_HEADERS,'Accept':'application/octet-stream'},
                              stream=True,timeout=(8,60)) as res:
                res.raise_for_status()
                h=hashlib.sha256()
                with path.open('wb') as out:
                    for chunk in res.iter_content(1024*1024):
                        out.write(chunk); h.update(chunk)
            if path.stat().st_size!=asset['size'] or (expected and expected!='sha256:'+h.hexdigest()):
                raise RuntimeError('upstream digest or size mismatch')
            return h.hexdigest()
        except (requests.RequestException,RuntimeError):
            if i==3:raise RuntimeError('upstream asset download failed')
            time.sleep(2**i)


def run_process(argv, **kwargs):
    """Kill the entire Git/LFS process group on timeout; never echo its arguments."""
    timeout = kwargs.pop('timeout', 420)
    kwargs.pop('capture_output', None)
    proc = sp.Popen(argv, stdout=sp.PIPE, stderr=sp.PIPE, start_new_session=True, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except sp.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return sp.CompletedProcess(argv, 124, '', 'operation timed out')
    return sp.CompletedProcess(argv, proc.returncode, stdout, stderr)


def account_check():
    if api(GH, '/user')['login'].casefold() != ACCOUNT:
        raise ValueError('GitHub token does not belong to configured personal account')
    if api(LOCAL, '/api/v1/user')['login'].casefold() != OWNER:
        raise ValueError('Gitea token does not belong to configured personal account')
