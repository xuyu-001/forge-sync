#!/usr/bin/python3
"""Discover repositories on both services and reconcile Git refs and releases."""
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote
import requests
import sync as core

STATE=core.BASE/'pairs.json'
GH=core.GH
GT=core.LOCAL
GH_USER=core.ACCOUNT
GT_USER=core.OWNER
log=core.log

def owned():
    gh=core.pages(GH,'/user/repos?affiliation=owner')
    gt=core.pages(GT,'/api/v1/user/repos')
    def allowed(side, repo, owner):
        include = core.CONFIG.get('include_names', {}).get(side, [])
        exclude = core.CONFIG.get('exclude_names', {}).get(side, [])
        ids = core.CONFIG.get('exclude_ids', {}).get(side, [])
        name = repo['name'].casefold()
        return (repo['owner']['login'].casefold() == owner
                and (not include or name in [v.casefold() for v in include])
                and name not in [v.casefold() for v in exclude] and repo['id'] not in ids)
    return ([r for r in gh if allowed('gh', r, GH_USER)],
            [r for r in gt if allowed('gt', r, GT_USER)])


def route(side,repo):
    prefix='' if side=='gh' else '/api/v1'
    return prefix+'/repos/'+repo['full_name']

def service(side):
    return GH if side=='gh' else GT

def opposite(side):
    return 'gt' if side=='gh' else 'gh'

def create(side,src,name):
    desc=src.get('description') or ''
    if side=='gt':
        return core.make_repo(name,src['private'],desc,src['default_branch'] or 'main')
    return core.api(GH,'/user/repos',method='POST',data={
        'name':name,'private':src['private'],'description':desc[:350],'auto_init':False})

def discover(state):
    gh,gt=owned()
    byid={'gh':{r['id']:r for r in gh},'gt':{r['id']:r for r in gt}}
    occupied={'gh':{r['name'].lower() for r in gh},'gt':{r['name'].lower() for r in gt}}
    pairs=state['pairs']
    def remember(h,t):
        pairs.append({'gh':h,'gt':t,'refs':{},'releases':{}})
        core.store_json(STATE,state)
    for row in core.CONFIG.get('explicit_pairs', []):
        if row['gh'] not in byid['gh'] or row['gt'] not in byid['gt']:
            raise ValueError('explicit pair not visible in configured account selection')
        matching = [p for p in pairs if p['gh']==row['gh'] or p['gt']==row['gt']]
        if matching and any(p['gh']!=row['gh'] or p['gt']!=row['gt'] for p in matching):
            raise ValueError('explicit pair conflicts with existing repository identity')
        if not matching:
            if byid['gh'][row['gh']]['private'] != byid['gt'][row['gt']]['private']:
                raise ValueError('explicit pair has different visibility')
            remember(row['gh'],row['gt'])
    if not core.CONFIG.get('auto_discover', False):
        return byid, []
    pending=[]
    for side,rows in [('gt',gt),('gh',gh)]:
        other=opposite(side)
        for r in rows:
            if any(x[side]==r['id'] for x in pairs):continue
            creating=state.setdefault('creating',{})
            if any(k.startswith(other+':') and v['name'].lower()==r['name'].lower() for k,v in creating.items()):
                continue
            key=side+':'+str(r['id'])
            intent=creating.get(key)
            if not intent:
                name=r['name']
                if name.lower() in occupied[other]:name=('gitea-' if side=='gt' else 'github-')+name
                if name.lower() in occupied[other]:
                    pending.append('unpaired repository name collision '+r['full_name']);continue
                intent=creating[key]={'name':name,'marker':'Repository synchronization '+uuid.uuid4().hex}
                core.store_json(STATE,state)
            try:
                candidate=next((a for a in byid[other].values() if a['name'].lower()==intent['name'].lower()),None)
                if candidate:
                    if (candidate['private']!=r['private'] or any(x[other]==candidate['id'] for x in pairs)
                        or not (candidate['id']==intent.get('id') or (intent.get('marker') and candidate.get('description')==intent['marker']))):
                        pending.append('review interrupted creation '+candidate['full_name']);continue
                    made=candidate
                else:
                    intent.setdefault('marker','Repository synchronization '+uuid.uuid4().hex)
                    core.store_json(STATE,state)
                    made=create(other,{**r,'description':intent['marker']},intent['name'])
                intent['id']=made['id']
                core.store_json(STATE,state)
                if made.get('description')==intent.get('marker'):
                    core.api(service(other),route(other,made),method='PATCH',data={'description':(r.get('description') or '')[:350]})
            except Exception as exc:
                pending.append(r['full_name']+' creation: '+str(exc));continue
            occupied[other].add(made['name'].lower());byid[other][made['id']]=made
            del state['creating'][key]
            remember(r['id'] if side=='gh' else made['id'],r['id'] if side=='gt' else made['id'])
            log('Created '+made['full_name']+' from '+r['full_name'])
    return byid,pending

def cmd(args,path,**opts):
    return core.git(args,path,**opts)

def listrefs(side,path):
    prefix='refs/sides/'+side+'/'
    result=core.refs(cmd(['for-each-ref','--format=%(objectname) %(refname)',prefix],path))
    return {'refs/'+k[len(prefix):]:v for k,v in result.items()}

def ancestor(a,b,path):
    try:cmd(['merge-base','--is-ancestor',a,b],path);return True
    except RuntimeError:return False

def fetch(side,url,path):
    specs=['+refs/'+kind+'/*:refs/sides/'+side+'/'+kind+'/*' for kind in ('heads','notes','tags')]
    cmd(['fetch','--atomic','--prune','--no-tags',url,*specs],path,attempts=4)

def check_github_blob_limit(path, changes, current):
    revisions=sorted({sha for _,sha in changes})
    if current:
        revisions+=['--not',*sorted(set(current.values()))]
    names=cmd(['rev-list','--objects','--no-object-names',*revisions],path)
    if not names:return
    sizes=subprocess.run(['git','cat-file','--batch-check=%(objecttype) %(objectsize) %(objectname)'],
                         cwd=path,input=names+'\n',text=True,capture_output=True,check=True)
    for line in sizes.stdout.splitlines():
        kind,size,oid=line.split()
        if kind=='blob' and int(size)>100*1024**2:
            raise ValueError('GitHub ordinary Git blob exceeds 100 MiB: '+oid+' ('+size+' bytes); migrate to LFS')

def reconcile_git(h,t,rec,path):
    urls={'gh':'https://github.com/'+h['full_name']+'.git','gt':core.repo_url(t['name'])}
    if not path.exists():core.git(['init','--bare',str(path)])
    for side in ('gt','gh'):
        cmd(['config','remote.'+side+'.url',urls[side]],path)
        fetch(side,urls[side],path)
    gh,gt=listrefs('gh',path),listrefs('gt',path)
    plans={'gt':[],'gh':[]};conflicts=[]
    for ref in sorted(gh.keys()|gt.keys()):
        left,right=gh.get(ref),gt.get(ref)
        if left==right:continue
        if right is None:plans['gt'].append((ref,left))
        elif left is None:plans['gh'].append((ref,right))
        elif ref.startswith('refs/tags/'):conflicts.append(ref)
        elif ancestor(left,right,path):plans['gh'].append((ref,right))
        elif ancestor(right,left,path):plans['gt'].append((ref,left))
        else:conflicts.append(ref)
    for side,changes in plans.items():
        if not changes:continue
        other=opposite(side)
        if side=='gh':check_github_blob_limit(path,changes,gh)
        if cmd(['lfs','ls-files','--all','--name-only'],path):
            refs=['refs/sides/'+other+'/'+ref[5:] for ref,_ in changes]
            cmd(['-c','lfs.url='+urls[other]+'/info/lfs','lfs','fetch','--all',other,*refs],path,attempts=3,timeout=1800)
            cmd(['-c','lfs.url='+urls[side]+'/info/lfs','lfs','push','--all',side,*refs],path,attempts=3,timeout=1800)
        cmd(['push','--atomic',side]+[sha+':'+ref for ref,sha in changes],path,attempts=3,timeout=900)
        log('  pushed '+str(len(changes))+' refs to '+side)
    for side,changes in plans.items():
        if changes:
            seen=core.refs(cmd(['ls-remote','--refs',urls[side],'refs/heads/*','refs/tags/*','refs/notes/*'],path,attempts=3))
            if any(seen.get(ref)!=sha for ref,sha in changes):raise ValueError('remote verification failed '+side)
    return conflicts

def online_assets(side,repo,rel):
    return core.pages(service(side),route(side,repo)+'/releases/'+str(rel['id'])+'/assets')

def release_fields(row,tag):
    return {'tag_name':tag,'name':row.get('name') or tag,'body':(row.get('body') or '').replace('\r\n','\n'),
            'draft':bool(row.get('draft')),'prerelease':bool(row.get('prerelease'))}

def checksum(data):
    return hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def asset_to(side,repo,tag,asset,path):
    if side=='gh':return core.download_asset(asset,path)
    url=GT+'/'+GT_USER+'/'+repo['name']+'/releases/download/'+quote(tag,safe='')+'/'+quote(asset['name'],safe='')
    with requests.get(url,headers=core.DST_HEADERS,stream=True,timeout=(8,120)) as res:
        res.raise_for_status();digest=hashlib.sha256()
        with path.open('wb') as out:
            for chunk in res.iter_content(1048576):out.write(chunk);digest.update(chunk)
    if path.stat().st_size!=asset['size']:raise ValueError('incomplete attachment')
    return digest.hexdigest()

def upload(side,repo,rel,name,path):
    api_path=route(side,repo)+'/releases/'+str(rel['id'])+'/assets?name='+quote(name,safe='')
    if side=='gt':url=GT+api_path
    else:url='https://uploads.github.com'+api_path
    with tempfile.TemporaryDirectory(dir=core.BASE) as work:
        header=Path(work)/'header'
        header.write_text('Authorization: '+(core.SRC_HEADERS if side=='gh' else core.DST_HEADERS)['Authorization']+'\n')
        args=['curl','-fsS','--connect-timeout','10','--max-time','1200','-H','@'+str(header)]
        if side=='gt':args+=['--noproxy','*','-F','attachment=@'+str(path)]
        else:args+=['-H','Content-Type: application/octet-stream','--data-binary','@'+str(path)]
        p=subprocess.run(args+[url],capture_output=True,timeout=1210)
        if p.returncode:raise RuntimeError('attachment upload failed on '+side+' ('+str(p.returncode)+')')
        dest=json.loads(p.stdout)
        if dest['size']!=path.stat().st_size or dest['name']!=name:raise ValueError('uploaded asset mismatch')
        return dest

def release_sync(repos,rec):
    listings={side:{r['tag_name']:r for r in core.pages(service(side),route(side,repo)+'/releases')} for side,repo in repos.items()}
    conflicts=[]
    for tag in sorted(listings['gh'].keys()|listings['gt'].keys()):
        entry=rec.setdefault('releases',{}).setdefault(tag,{})
        if any(listings[s].get(tag,{}).get('draft') for s in repos):
            continue
        current={s:release_fields(listings[s][tag],tag) if tag in listings[s] else None for s in repos}
        changes=[side for side in repos if current[side] and entry.get('hash')!=checksum(current[side])]
        if current['gh']!=current['gt']:
            if current['gh'] is None:source='gt'
            elif current['gt'] is None:source='gh'
            elif len(changes)==1:source=changes[0]
            else:source=None;conflicts.append('release '+tag)
            if source:
                dst=opposite(source);matches=listings[dst].get(tag)
                path=route(dst,repos[dst])+'/releases'
                if matches:path+='/'+str(matches['id'])
                listings[dst][tag]=core.api(service(dst),path,method='PATCH' if matches else 'POST',data=current[source])
                current[dst]=current[source]
        if current['gh']==current['gt']:entry['hash']=checksum(current['gh'])
        assets={s:{a['name']:a for a in online_assets(s,repos[s],listings[s][tag])} for s in repos}
        assetstate=entry.setdefault('assets',{})
        for name in sorted(assets['gh'].keys()|assets['gt'].keys()):
            rows={side:assets[side].get(name) for side in repos}
            sig=lambda a:[a['id'],a.get('updated_at'),a['size']] if a else None
            signatures={s:sig(row) for s,row in rows.items()}
            if assetstate.get(name)==signatures:continue
            if shutil.disk_usage(core.BASE).free<2*max(r['size'] for r in rows.values() if r)+1024**3:raise OSError('asset disk reserve')
            with tempfile.TemporaryDirectory(dir=core.BASE) as tmp:
                digests={}
                for side,row in rows.items():
                    if row:digests[side]=asset_to(side,repos[side],tag,row,Path(tmp)/side)
                if len(digests)==1:
                    src=next(iter(digests));dst=opposite(src)
                    a=upload(dst,repos[dst],listings[dst][tag],name,Path(tmp)/src)
                    signatures[dst]=sig(a)
                    digests[dst]=asset_to(dst,repos[dst],tag,a,Path(tmp)/dst)
                if digests['gh']!=digests['gt']:conflicts.append('attachment '+tag+'/'+name)
                else:assetstate[name]=signatures
        core.store_json(STATE,state_global)
    return conflicts

def main():
    global state_global
    state_global=json.loads(STATE.read_text()) if STATE.exists() else {'pairs':[]}
    byid,errors=discover(state_global)
    rows=[]
    pairs=sorted(state_global['pairs'],key=lambda p:byid['gh'].get(p['gh'],{}).get('size',0))
    for rec in pairs:
        h=byid['gh'].get(rec['gh']);t=byid['gt'].get(rec['gt'])
        if not h or not t:
            errors.append('paired repository missing or hidden: '+str((rec['gh'],rec['gt'])));continue
        label=h['name']+' <-> '+t['name'];log(label)
        try:
            if h['private']!=t['private']:raise ValueError('repository visibility differs')
            if shutil.disk_usage(core.BASE).free<2*1024**3:raise OSError('less than 2 GiB free')
            conflicts=reconcile_git(h,t,rec,core.BASE/(str(h['id'])+'.git'))
            conflicts+=release_sync({'gh':h,'gt':t},rec)
            if conflicts:raise ValueError('conflicts: '+', '.join(conflicts))
            rows.append(label);log('OK '+label)
        except Exception as exc:
            error=label+' '+re.sub(r'https?://\S+','[remote]',str(exc))[:500]
            errors.append(error);log('FAILED '+error)
        core.store_json(STATE,state_global)
    core.store_json(core.BASE/'bidirectional-result.json',{'time':time.strftime('%F %T %z'),'ok':rows,'errors':errors})
    log(f'{len(rows)} pairs verified, {len(errors)} errors')
    return bool(errors)

if __name__=='__main__':
    sys.exit(main())
