"""Offline regression checks. All credentials and repository identities are fixtures."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
RUNTIME = tempfile.TemporaryDirectory()
BASE = Path(RUNTIME.name)
(BASE/'github-token').write_text('test-github-secret')
(BASE/'gitea-token').write_text('test-gitea-secret')
CONFIG = {'github_user':'alice','gitea_user':'alice','gitea_url':'http://127.0.0.1:3000',
          'state_dir':str(BASE),'auto_discover':False}
(BASE/'config.json').write_text(json.dumps(CONFIG))
os.environ['FORGE_SYNC_CONFIG']=str(BASE/'config.json')
os.environ['CREDENTIALS_DIRECTORY']=str(BASE)
import sync as core
import bidirectional as bi
import collaboration as co


def repo(side):
    return {'id':1 if side=='gh' else 2,'name':'project','full_name':'alice/project',
            'html_url':'https://github.com/alice/project','owner':{'login':'alice'},'private':True}


class MemoryPair(co.Pair):
    def __init__(self, path, db=None):
        super().__init__({s:repo(s) for s in co.SIDES},path)
        self.db = db if db is not None else {'gh':{},'gt':{}}
        self.lose_reply = False

    def listing(self, side, kind, parent):
        return copy.deepcopy(list(self.db[side].values())) if kind=='issue' else []

    def create(self, rec, src, row, parent):
        dst=co.OTHER[src]
        number=max(self.db[dst],default=0)+1
        value={'number':number,'title':row['title'],'body':row['body']+self.suffix(rec),
               'state':'open','user':{'login':'alice'}}
        self.db[dst][number]=value
        self.writes+=1
        if self.lose_reply:
            self.lose_reply=False
            raise TimeoutError('server committed but response lost')
        return copy.deepcopy(value)

    def read(self, rec, side, path):
        return copy.deepcopy(self.db[side][rec['ids'][side]])

    def call(self, side, path, method='GET', data=None, listing=False):
        number=int(path.rsplit('/',1)[-1])
        if method=='PATCH':
            self.db[side][number].update(data)
            self.writes+=1
        return copy.deepcopy(self.db[side][number])


class DiscussionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.p=MemoryPair(Path(self.temp.name)/'records.json')

    def seed(self, side='gh', number=7, closed=False):
        self.p.db[side][number]={'number':number,'title':'initial','body':'body',
                                'state':'closed' if closed else 'open','user':{'login':'alice'}}

    def test_bidirectional_creation_and_idempotence(self):
        self.seed(); self.seed('gt',22,True)
        self.p.run()
        self.assertFalse(self.p.errors)
        self.assertEqual(len(self.p.records),2)
        self.assertEqual(len(self.p.db['gh']),2)
        before=copy.deepcopy(self.p.db); self.p.writes=0
        self.p.run()
        self.assertEqual(self.p.writes,0); self.assertEqual(self.p.db,before)

    def test_different_fields_merge_both_ways_and_reopen(self):
        self.seed(closed=True); self.p.run()
        r=self.p.records[0]
        self.p.db['gh'][r['ids']['gh']]['title']='github title'
        self.p.db['gt'][r['ids']['gt']].update(body='gitea body without marker',state='open')
        self.p.run(); self.assertFalse(self.p.errors)
        for side in co.SIDES:
            values=self.p.fields(r,side,self.p.db[side][r['ids'][side]])
            self.assertEqual(values,{'title':'github title','body':'gitea body without marker','state':'open'})

    def test_same_field_conflict_preserves_edits_and_resolves(self):
        self.seed(); self.p.run(); r=self.p.records[0]
        for s in co.SIDES:self.p.db[s][r['ids'][s]]['title']=s
        self.p.run()
        self.assertTrue(any('conflict in title' in e for e in self.p.errors))
        for s in co.SIDES:
            self.assertEqual(self.p.db[s][r['ids'][s]]['title'],s)
            self.p.db[s][r['ids'][s]]['title']='resolved'
        self.p.errors=[]; self.p.writes=0; self.p.run()
        self.assertFalse(self.p.errors); self.assertEqual(self.p.writes,0)

    def test_interrupted_post_recovers_without_duplicate(self):
        self.seed(); self.p.lose_reply=True; self.p.run()
        self.assertTrue(self.p.errors)
        resumed=MemoryPair(self.p.file,self.p.db); resumed.run()
        self.assertFalse(resumed.errors); self.assertEqual(resumed.writes,0)
        self.assertEqual(len(resumed.records),1); self.assertEqual(len(resumed.db['gt']),1)

    def test_missing_object_is_reported_not_recreated(self):
        self.seed(); self.p.run(); self.p.db['gt'].clear(); self.p.writes=0
        self.p.run()
        self.assertTrue(any('counterpart removed' in e for e in self.p.errors))
        self.assertEqual(self.p.writes,0)

    def test_visibility_mismatch_blocks_all_writes(self):
        self.seed(); self.p.repos['gt']['private']=False
        with self.assertRaisesRegex(ValueError,'visibility'):self.p.run()
        self.assertEqual(self.p.writes,0)


class TransportTests(unittest.TestCase):
    def test_mutation_is_not_retried_after_unknown_response(self):
        with patch.object(core.requests,'request',side_effect=core.requests.Timeout) as request:
            with self.assertRaises(core.requests.Timeout):core.api(core.GH,'/user/repos',method='POST',data={})
            self.assertEqual(request.call_count,1)

    def test_get_retries_then_succeeds(self):
        reply=unittest.mock.Mock(status_code=200,content=b'{}'); reply.json.return_value={}
        with patch.object(core.requests,'request',side_effect=[core.requests.Timeout,reply]) as request, patch.object(core.time,'sleep'):
            self.assertEqual(core.api(core.GH,'/user'),{})
            self.assertEqual(request.call_count,2)

    def test_credential_helper_rejects_other_hosts_and_protocols(self):
        for host,scheme in [('github.com.attacker.invalid','https'),('github.com','http'),('git.example.org','https')]:
            run=subprocess.run([sys.executable,str(ROOT/'credential-helper'),'get'],
                 input=f'protocol={scheme}\nhost={host}\n\n',capture_output=True,text=True,check=True)
            self.assertEqual(run.stdout,'')

    def test_invalid_public_http_is_rejected(self):
        cfg=BASE/'invalid.json'; cfg.write_text(json.dumps({**CONFIG,'gitea_url':'http://git.example.org'}))
        run=subprocess.run([sys.executable,'-c','import settings'],cwd=ROOT,
            env={**os.environ,'FORGE_SYNC_CONFIG':str(cfg)},capture_output=True)
        self.assertNotEqual(run.returncode,0)

    def test_explicit_pairs_do_not_silently_repair_conflicting_identity(self):
        state={'pairs':[{'gh':1,'gt':99}]}
        with patch.object(bi,'owned',return_value=([repo('gh')],[repo('gt')])), patch.dict(core.CONFIG,{'explicit_pairs':[{'gh':1,'gt':2}]}):
            with self.assertRaisesRegex(ValueError,'identity'):bi.discover(state)


class GitTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.remote={s:self.root/(s+'.git') for s in co.SIDES}
        self.work=self.root/'work'; self.cache=self.root/'cache.git'
        for path in self.remote.values():self.git(['init','--bare',str(path)])
        self.git(['init','-b','main',str(self.work)])
        self.git(['config','user.name','Test'],self.work)
        self.git(['config','user.email','test@example.invalid'],self.work)
        self.commit('base')
        self.git(['push',str(self.remote['gh']),'main'],self.work)

    @staticmethod
    def git(args,cwd=None,**kwargs):
        if 'lfs' in args:return ''  # LFS is covered by the private live fixture, not these ref tests.
        p=subprocess.run(['git',*args],cwd=cwd,capture_output=True,text=True)
        if p.returncode:raise RuntimeError(p.stderr)
        return p.stdout.strip()

    def commit(self,text):
        (self.work/'file.txt').write_text(text)
        self.git(['add','.'],self.work);self.git(['commit','-m',text],self.work)
        return self.git(['rev-parse','HEAD'],self.work)

    def reconcile(self):
        h=repo('gh'); t=repo('gt')
        original=self.git
        def translate(args,cwd=None,**opts):
            return original([str(self.remote['gh']) if a=='https://github.com/alice/project.git' else a for a in args],cwd)
        with patch.object(core,'git',side_effect=translate), patch.object(core,'repo_url',return_value=str(self.remote['gt'])):
            return bi.reconcile_git(h,t,{},self.cache)

    def ref(self,side,ref='refs/heads/main'):
        return self.git(['--git-dir='+str(self.remote[side]),'rev-parse',ref])

    def test_fast_forward_in_both_directions_tags_and_notes(self):
        self.assertEqual(self.reconcile(),[])
        self.assertEqual(self.ref('gh'),self.ref('gt'))
        sha=self.commit('gitea change')
        self.git(['tag','v1'],self.work)
        self.git(['notes','add','-m','note'],self.work)
        self.git(['push',str(self.remote['gt']),'main','refs/tags/v1','refs/notes/commits'],self.work)
        self.assertEqual(self.reconcile(),[])
        self.assertEqual(self.ref('gh'),sha)
        for ref in ['refs/tags/v1','refs/notes/commits']:self.assertEqual(self.ref('gh',ref),self.ref('gt',ref))
        self.assertEqual(self.reconcile(),[])

    def test_divergence_is_reported_and_never_force_pushed(self):
        self.reconcile(); base=self.ref('gh')
        a=self.commit('github branch');self.git(['push',str(self.remote['gh']),'main'],self.work)
        self.git(['reset','--hard',base],self.work)
        b=self.commit('gitea branch');self.git(['push',str(self.remote['gt']),'main'],self.work)
        self.assertEqual(self.reconcile(),['refs/heads/main'])
        self.assertEqual(self.ref('gh'),a);self.assertEqual(self.ref('gt'),b)

    def test_tags_with_same_name_different_target_are_preserved(self):
        self.reconcile();a=self.ref('gh')
        self.git(['tag','same'],self.work);self.git(['push',str(self.remote['gh']),'refs/tags/same'],self.work)
        b=self.commit('new');self.git(['tag','-f','same'],self.work)
        self.git(['push',str(self.remote['gt']),'main','refs/tags/same'],self.work)
        self.assertEqual(self.reconcile(),['refs/tags/same'])
        self.assertEqual(self.ref('gh','refs/tags/same'),a);self.assertEqual(self.ref('gt','refs/tags/same'),b)


if __name__=='__main__':unittest.main()
