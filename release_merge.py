"""Import published releases from verified local archives into existing repositories.

The caller must hold run.lock. Git tags must already resolve to the manifest's
commit on every destination. This module never moves refs or deletes releases.
"""
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

import sync as core
import bidirectional as bi


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def safe_name(name):
    if not isinstance(name, str) or not name or name in ('.', '..') or len(name.encode()) > 180:
        raise ValueError('invalid attachment name')
    if any(c in name for c in '/\\') or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError('invalid attachment name')
    return name


def conflict_name(name, sha):
    p = Path(name)
    # Full hash avoids truncation collisions; preserve the extension for downloads.
    stem = p.stem.encode()[:100].decode(errors='ignore')
    return stem + '--' + sha + p.suffix[:12]


def read_manifest(path):
    path = Path(path).resolve()
    doc = json.loads(path.read_text(encoding='utf-8'))
    if doc.get('version') != 1 or not isinstance(doc.get('releases'), list):
        raise ValueError('unsupported release manifest')
    targets = doc.get('targets', {})
    if not targets or set(targets) - {'gh', 'gt'}:
        raise ValueError('targets must contain gh and/or gt')
    for row in targets.values():
        if not isinstance(row.get('id'), int) or not re.fullmatch(r'[\w.-]+/[\w.-]+', row.get('full_name', ''), re.ASCII):
            raise ValueError('invalid destination repository identity')
    keys = set()
    for rel in doc['releases']:
        source = rel['source']
        if not isinstance(source.get('private'), bool) or not source.get('repository') or not source.get('key'):
            raise ValueError('source identity and visibility are required')
        if source['key'] in keys:
            raise ValueError('duplicate source release key')
        keys.add(source['key'])
        if rel.get('draft'):
            raise ValueError('draft imports are not supported')
        if not re.fullmatch(r'[0-9a-f]{40,64}', rel.get('commit', '')):
            raise ValueError('exact destination commit is required')
        tag = rel.get('tag_name')
        if not isinstance(tag, str) or not tag or any(ord(c)<32 for c in tag):
            raise ValueError('invalid destination tag')
        names = {}
        for asset in rel.get('assets', []):
            name = safe_name(asset['name'])
            sha = asset['sha256']
            if not re.fullmatch(r'[0-9a-f]{64}', sha):
                raise ValueError('SHA-256 is required for every local attachment')
            file = (path.parent / asset['file']).resolve()
            if not file.is_relative_to(path.parent) or not file.is_file():
                raise ValueError('attachment must be inside the manifest directory')
            if file.stat().st_size != asset['size'] or digest(file) != sha:
                raise ValueError('local attachment checksum mismatch: ' + name)
            if name in names and names[name] != sha:
                raise ValueError('duplicate local attachment name has different bytes')
            names[name] = sha
            asset['_path'] = file
    return doc


def tag_commit(side, repo, tag):
    root = bi.route(side, repo)
    if side == 'gt':
        row = core.api(bi.service(side), root+'/tags/'+quote(tag, safe=''))
        return row['commit']['sha']
    row = core.api(core.GH, root+'/git/ref/tags/'+quote(tag, safe='/'))['object']
    for _ in range(10):
        if row['type'] == 'commit':
            return row['sha']
        if row['type'] != 'tag':
            break
        row = core.api(core.GH, root+'/git/tags/'+row['sha'])['object']
    raise ValueError('release tag does not resolve to a commit')


def key_for(source):
    return hashlib.sha256(source['key'].encode()).hexdigest()


def fingerprint(rel):
    clean = {k:v for k,v in rel.items() if k != 'assets'}
    clean['assets'] = [{k:v for k,v in a.items() if k not in ('_path', 'file')}
                       for a in rel.get('assets', [])]
    return bi.checksum(clean)


def source_section(rel):
    source = rel['source']
    marker = '<!-- forge-sync-release-import:' + key_for(source) + ' -->'
    details = [
        marker,
        '> Imported release: ' + source['repository'] + ' / ' + source.get('tag', rel['tag_name']),
        '> Original publication: ' + str(source.get('published_at') or 'unknown'),
        '> Original commit: ' + str(source.get('commit') or rel['commit']),
        '',
        rel.get('body') or '',
    ]
    return marker, '\n'.join(details).rstrip()


class Importer:
    def __init__(self, state_file=None):
        self.state_file = state_file or core.BASE/'release-imports.json'
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        self.report = []

    def existing_digest(self, side, repo, release, asset):
        if shutil.disk_usage(core.BASE).free < 2*asset['size']+1024**3:
            raise OSError('asset disk reserve')
        with tempfile.TemporaryDirectory(dir=core.BASE) as tmp:
            return bi.asset_to(side, repo, release['tag_name'], asset, Path(tmp)/'asset')

    def check_targets(self, doc):
        repos = {}
        for side, expected in doc['targets'].items():
            repo = core.api(bi.service(side), bi.route(side, expected))
            if repo['id'] != expected['id'] or repo['full_name'].casefold() != expected['full_name'].casefold():
                raise ValueError('destination repository identity changed')
            if repo['owner']['login'].casefold() != (core.ACCOUNT if side=='gh' else core.OWNER):
                raise ValueError('destination is not owned by the configured account')
            for rel in doc['releases']:
                if rel['source']['private'] != repo['private']:
                    raise ValueError('source and destination visibility differ')
                if tag_commit(side, repo, rel['tag_name']) != rel['commit']:
                    raise ValueError('destination tag points to a different commit: ' + rel['tag_name'])
            repos[side] = repo
        return repos

    def execute(self, doc, apply=False):
        # Validate every destination and immutable source before making any write.
        repos = self.check_targets(doc)
        for side, repo in repos.items():
            for rel in doc['releases']:
                state_key = side+':'+str(repo['id'])+':'+key_for(rel['source'])
                previous = self.state.get(state_key)
                if previous and (previous['fingerprint'] != fingerprint(rel) or previous['tag'] != rel['tag_name']):
                    raise ValueError('import source changed; use a new source key and explicit tag')
        for side, repo in repos.items():
            listing = core.pages(bi.service(side), bi.route(side, repo)+'/releases')
            by_tag = {r['tag_name']:r for r in listing}
            for rel in doc['releases']:
                tag = rel['tag_name']
                marker, section = source_section(rel)
                key = side+':'+str(repo['id'])+':'+key_for(rel['source'])
                release = by_tag.get(tag)
                previous = self.state.get(key)
                if previous and (not release or previous['release_id'] != release['id']):
                    raise ValueError('previously imported release was removed or replaced')
                if release and release.get('draft'):
                    raise ValueError('destination release is a draft')
                endpoint = bi.route(side, repo)+'/releases'
                if not release:
                    self.report.append({'side':side,'tag':tag,'action':'create-release'})
                    if apply:
                        data = bi.release_fields(rel, tag)
                        data.update(body=section, target_commitish=rel['commit'])
                        release = core.api(bi.service(side), endpoint, method='POST', data=data)
                        by_tag[tag] = release
                elif not previous and marker not in (release.get('body') or ''):
                    self.report.append({'side':side,'tag':tag,'action':'append-source-notes'})
                    if apply:
                        body = (release.get('body') or '').rstrip()+'\n\n---\n\n'+section
                        release = core.api(bi.service(side),endpoint+'/'+str(release['id']),method='PATCH',data={'body':body})
                        by_tag[tag] = release
                assets = {a['name']:a for a in bi.online_assets(side, repo, release)} if release else {}
                cached = {}
                for asset in rel.get('assets', []):
                    name = asset['name']
                    def remote_hash(n):
                        if n not in cached:
                            cached[n] = self.existing_digest(side, repo, release, assets[n])
                        return cached[n]
                    if name in assets and remote_hash(name) != asset['sha256']:
                        name = conflict_name(name, asset['sha256'])
                    if name in assets:
                        if remote_hash(name) != asset['sha256']:
                            raise ValueError('hash-qualified asset name is already occupied')
                        self.report.append({'side':side,'tag':tag,'name':name,'action':'verified-existing'})
                        continue
                    self.report.append({'side':side,'tag':tag,'name':name,'action':'upload-asset'})
                    if apply:
                        # Recheck local data immediately before publishing.
                        if digest(asset['_path']) != asset['sha256']:
                            raise ValueError('local attachment changed during import')
                        row = bi.upload(side, repo, release, name, asset['_path'])
                        if self.existing_digest(side, repo, release, row) != asset['sha256']:
                            raise ValueError('uploaded attachment checksum mismatch')
                        assets[name] = row
                        cached[name] = asset['sha256']
                if apply:
                    self.state[key] = {'fingerprint':fingerprint(rel), 'tag':tag,'release_id':release['id']}
                    core.store_json(self.state_file, self.state)
        return self.report


def run(manifest, apply=False):
    core.BASE.mkdir(parents=True, exist_ok=True)
    return Importer().execute(read_manifest(manifest), apply)
