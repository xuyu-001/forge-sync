#!/usr/bin/python3
"""Reconcile editable GitHub/Gitea issues, pull requests and their discussions."""
import argparse
import fcntl
import hashlib
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import bidirectional as git_sync
import sync as core

SIDES = ('gh', 'gt')
OTHER = {'gh': 'gt', 'gt': 'gh'}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_error(exc):
    return re.sub(r'https?://\S+', '[remote]', str(exc))[:350]


class Pair:
    def __init__(self, repos, state_file):
        self.repos = repos
        self.file = state_file
        self.records = json.loads(state_file.read_text()) if state_file.exists() else []
        self.errors = []
        self.writes = 0

    def save(self):
        core.store_json(self.file, self.records)

    def call(self, side, path, method='GET', data=None, listing=False):
        url = git_sync.route(side, self.repos[side]) + path
        host = git_sync.service(side)
        if listing:
            return core.pages(host, url)
        result = core.api(host, url, method=method, data=data)
        self.writes += method != 'GET'
        return result

    def listing(self, side, kind, parent):
        if kind == 'issue':
            if not self.repos[side].get('has_issues', True):
                return []
            rows = self.call(side, '/issues?state=all', listing=True)
            return [r for r in rows if not r.get('pull_request')]
        if kind == 'pr':
            if not self.repos[side].get('has_pull_requests', True) or (side=='gt' and self.repos[side].get('empty')):
                return []
            return self.call(side, '/pulls?state=all', listing=True)
        n = str(parent['ids'][side])
        if kind == 'comment':
            return self.call(side, '/issues/' + n + '/comments', listing=True)
        prefix = '/pulls/' + n
        if side == 'gh':
            return self.call(side, prefix + '/comments', listing=True)
        rows = []
        for review in self.call(side, prefix + '/reviews', listing=True):
            if review.get('state') == 'PENDING' or review.get('comments_count') == 0:
                continue
            rows.extend(self.call(side, prefix + '/reviews/' + str(review['id']) + '/comments', listing=True))
        return rows

    @staticmethod
    def key(kind, row):
        return row['number' if kind in ('issue', 'pr') else 'id']

    @staticmethod
    def suffix(record):
        return '\n\n<!-- ' + core.CONFIG.get('marker_prefix', 'forge-sync') + ':' + record['key'] + ' -->'

    def fields(self, record, side, row):
        body = (row.get('body') or '').replace('\r\n', '\n')
        if side != record['origin']:
            body = body.removesuffix(self.suffix(record))
        values = {'body': body}
        if record['kind'] in ('issue', 'pr'):
            values.update(title=row['title'], state=row['state'])
        if record['kind'] == 'pr':
            values['base'] = row['base']['ref']
        return values

    def create(self, record, src, row, parent):
        dst = OTHER[src]
        kind = record['kind']
        fields = self.fields(record, src, row)
        payload = {'body': fields['body'] + self.suffix(record)}
        if kind == 'issue':
            payload['title'] = fields['title']
            return self.call(dst, '/issues', 'POST', payload)
        if kind == 'pr':
            head = row['head']
            if (head.get('repo') or {}).get('id') != self.repos[src]['id']:
                raise ValueError('fork head needs a mapped source repository')
            if row.get('merged') or row.get('merged_at'):
                raise ValueError('historical merged PR cannot be created as a native merged PR')
            if row.get('draft') and dst == 'gt':
                raise ValueError('draft PR cannot safely be opened as ready for review')
            target = self.call(dst, '/branches/' + quote(head['ref'], safe=''))
            if target['commit']['id' if dst == 'gt' else 'sha'] != head['sha']:
                raise ValueError('waiting for matching PR head commit on both hosts')
            payload.update(title=fields['title'], head=head['ref'], base=fields['base'])
            if dst == 'gh':
                payload['draft'] = bool(row.get('draft'))
            return self.call(dst, '/pulls', 'POST', payload)
        n = str(parent['ids'][dst])
        if kind == 'comment':
            return self.call(dst, '/issues/' + n + '/comments', 'POST', payload)
        commit = row.get('commit_id')
        if not commit or not row.get('path'):
            raise ValueError('inline anchor unavailable')
        if row.get('in_reply_to_id') and dst == 'gh':
            previous = next((r for r in self.records if r['kind'] == 'inline' and
                             r['parent'] == parent['key'] and r['ids'].get(src) == row['in_reply_to_id']), None)
            if not previous or dst not in previous['ids']:
                raise ValueError('waiting for inline thread root')
            return self.call(dst, '/pulls/'+n+'/comments/'+str(previous['ids'][dst])+'/replies', 'POST', payload)
        path = '/pulls/' + n
        if dst == 'gh':
            pos = row.get('position')
            if not pos:
                raise ValueError('inline anchor is outdated or missing')
            payload.update(path=row['path'], commit_id=commit, line=abs(pos), side='LEFT' if pos < 0 else 'RIGHT')
            return self.call(dst, path + '/comments', 'POST', payload)
        if not row.get('line') or row.get('subject_type') == 'file' or row.get('start_line') not in (None, row.get('line')):
            raise ValueError('inline anchor is outdated, file-level, or spans multiple lines')
        payload.update(path=row['path'])
        payload['old_position' if row['side'] == 'LEFT' else 'new_position'] = row['line']
        review = self.call(dst, path + '/reviews', 'POST', {'event':'COMMENT','commit_id':commit,'comments':[payload]})
        rows = self.call(dst, path + '/reviews/' + str(review['id']) + '/comments', listing=True)
        return self.recover(record, dst, rows)

    def recover(self, record, dst, rows):
        login = self.repos[dst]['owner']['login'].casefold()
        hits = [r for r in rows if (r.get('body') or '').replace('\r\n','\n').endswith(self.suffix(record))
                and r['user']['login'].casefold() == login]
        if len(hits) > 1:
            raise ValueError('multiple objects contain the same creation marker')
        return hits[0] if hits else None

    def read(self, rec, side, path):
        if rec['kind']=='inline' and side=='gt':
            parent=next(r for r in self.records if r['key']==rec['parent'])
            return next(r for r in self.listing(side,'inline',parent) if r['id']==rec['ids'][side])
        return self.call(side,path)

    def patch(self, rec, side, row, values):
        kind = rec['kind']
        prefix = {'issue':'/issues/', 'pr':'/pulls/', 'comment':'/issues/comments/',
                  'inline':'/pulls/comments/' if side=='gh' else '/issues/comments/'}[kind]
        path = prefix + str(rec['ids'][side])
        fresh = self.read(rec, side, path)
        if any(self.fields(rec, side, fresh)[k] != self.fields(rec, side, row)[k] for k in values):
            raise ValueError('object changed during synchronization; retry with fresh data')
        payload = dict(values)
        if side != rec['origin'] and 'body' in payload:
            payload['body'] += self.suffix(rec)
        if fresh.get('content_version') is not None and kind in ('issue','pr') and side == 'gt':
            payload['content_version'] = fresh['content_version']
        self.call(side, path, 'PATCH', payload)
        fresh = self.read(rec, side, path)
        if any(self.fields(rec, side, fresh)[k] != v for k,v in values.items()):
            raise ValueError('remote did not retain edited fields')

    def reconcile(self, rec, rows, parent):
        origin = rec['origin']
        dst = OTHER[origin]
        kind = rec['kind']
        source = rows[origin].get(rec['ids'][origin])
        if source is None:
            raise ValueError('original removed or hidden')
        new = dst not in rec['ids']
        if new:
            other = self.recover(rec, dst, rows[dst].values())
            if other is None:
                other = self.create(rec, origin, source, parent)
            if not other:
                raise ValueError('created object could not be located')
            num = self.key(kind, other)
            rows[dst][num] = other
            rec['ids'][dst] = num
            self.save()
        remote = rows[dst].get(rec['ids'][dst])
        if remote is None:
            raise ValueError('counterpart removed or hidden')
        objects = {origin:source, dst:remote}
        vals = {s:self.fields(rec, s, objects[s]) for s in SIDES}
        actions = {s:{} for s in SIDES}
        common = {}
        for field in vals[origin]:
            a, b = vals[origin][field], vals[dst][field]
            if a == b:
                common[field] = digest(a)
                continue
            base = rec['base'].get(field)
            if field == 'state' and kind == 'pr' and any(r.get('merged_at') or r.get('merged') for r in objects.values()):
                if 'open' in (a,b):
                    closed = origin if a=='closed' else dst
                    actions[OTHER[closed]][field] = 'closed'
                    common[field] = digest('closed')
                continue
            if base == digest(b):
                actions[dst][field] = a
                common[field] = digest(a)
            elif base == digest(a):
                actions[origin][field] = b
                common[field] = digest(b)
            else:
                self.errors.append(f"{kind} {rec['ids']} conflict in {field}")
        for side, values in actions.items():
            if values:
                self.patch(rec, side, objects[side], values)
        if any(rec['base'].get(k) != v for k,v in common.items()):
            rec['base'].update(common)
            self.save()

    def group(self, kind, parent=None):
        parent_key = parent['key'] if parent else None
        rows = {s:{self.key(kind,r):r for r in self.listing(s,kind,parent)} for s in SIDES}
        selected = [r for r in self.records if r['kind']==kind and r['parent']==parent_key]
        handled = {s:set() for s in SIDES}
        # Resume interrupted creations before treating any candidate as an independent object.
        def process(rec):
            try:
                self.reconcile(rec, rows, parent)
            except Exception as exc:
                self.errors.append(f"{kind} {rec['ids']}: {safe_error(exc)}")
            for side, num in rec['ids'].items():
                handled[side].add(num)
        for rec in selected:
            process(rec)
        for side in SIDES:
            for num,row in list(rows[side].items()):
                if num in handled[side]:
                    continue
                # A remotely created object may be visible despite an interrupted POST.
                if any(r['origin']!=side and side not in r['ids'] and self.recover(r,side,[row]) for r in selected):
                    continue
                rec = {'key':uuid.uuid4().hex, 'origin':side, 'parent':parent_key,
                       'ids':{side:num}, 'kind':kind, 'base':{}}
                rec['base'] = {k:digest(v) for k,v in self.fields(rec,side,row).items()}
                # Both APIs create open objects; the original status wins on first creation.
                if kind in ('issue','pr'):
                    rec['base']['state'] = digest('open')
                self.records.append(rec)
                selected.append(rec)
                self.save()
                process(rec)
        return [r for r in selected if len(r['ids'])==2]

    def run(self):
        if self.repos['gh']['private'] != self.repos['gt']['private']:
            raise ValueError('repository visibility differs')
        for kind in ('issue','pr'):
            parents = self.group(kind)
            for parent in parents:
                for child in (('comment','inline') if kind=='pr' else ('comment',)):
                    try:
                        self.group(child,parent)
                    except Exception as exc:
                        self.errors.append(f"{child} of {parent['ids']}: {safe_error(exc)}")


def main():
    base = core.BASE / 'collaboration'
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    pairs = json.loads(git_sync.STATE.read_text())['pairs'] if git_sync.STATE.exists() else []
    inventory = git_sync.owned()
    repos = {s:{r['id']:r for r in rows} for s,rows in zip(SIDES,inventory)}
    results = []
    for pair in pairs:
        result = {'gh':pair['gh'],'gt':pair['gt'],'errors':[]}
        try:
            selected = {s:repos[s][pair[s]] for s in SIDES}
            result['name'] = selected['gh']['name']
            work = Pair(selected, base/(str(pair['gh'])+'.json'))
            work.run()
            result.update(writes=work.writes, errors=work.errors, objects=len(work.records))
        except Exception as exc:
            result['errors'].append(safe_error(exc))
        results.append(result)
        core.log(json.dumps(result,ensure_ascii=False))
    report = 'result.json'
    core.store_json(base/report, {'time':datetime.now(timezone.utc).isoformat(),'pairs':results})
    return int(any(r['errors'] for r in results))


if __name__ == '__main__':
    sys.exit(main())
