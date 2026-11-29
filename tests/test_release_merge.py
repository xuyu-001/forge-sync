"""Release migration tests use in-memory services and real local checksums."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_sync import core, bi, repo
import release_merge as merge


class ReleaseMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root/'download.zip'
        self.file.write_bytes(b'original package')
        self.sha = merge.digest(self.file)
        self.rel = {'tag_name':'archive/old/v1','commit':'a'*40,'name':'old release',
                    'body':'original notes','source':{'key':'old:v1','repository':'alice/old',
                    'private':True,'tag':'v1','commit':'a'*40},
                    'assets':[{'name':'download.zip','file':'download.zip','size':16,'sha256':self.sha}]}
        self.doc = {'version':1,'targets':{s:{'id':repo(s)['id'],'full_name':'alice/project'} for s in ('gh','gt')},
                    'releases':[self.rel]}
        self.manifest = self.root/'manifest.json'
        self.db = {'gh':{},'gt':{}}
        self.blobs = {}
        self.writes = 0
        self.lose_reply = False
        for target, replacement in (
            ('api', self.api), ('pages', self.pages)):
            p = patch.object(core, target, side_effect=replacement);p.start();self.addCleanup(p.stop)
        for target, replacement in (('online_assets', self.assets),('upload', self.upload),('asset_to', self.download)):
            p = patch.object(bi, target, side_effect=replacement);p.start();self.addCleanup(p.stop)
        p = patch.object(merge, 'tag_commit', return_value='a'*40);self.tag=p.start();self.addCleanup(p.stop)
        p = patch.object(core,'BASE',self.root);p.start();self.addCleanup(p.stop)

    def side(self, base):
        return 'gh' if base == core.GH else 'gt'

    def api(self, base, path, method='GET', data=None, **kwargs):
        side = self.side(base)
        if path == bi.route(side, repo(side)):
            return repo(side)
        self.writes += 1
        if method == 'POST':
            row = {**data, 'id':len(self.db[side])+1}
            self.db[side][data['tag_name']] = row
            if self.lose_reply:
                self.lose_reply = False
                raise TimeoutError('response lost after creation')
        elif method == 'PATCH':
            row = next(r for r in self.db[side].values() if str(r['id']) == path.rsplit('/',1)[-1])
            row.update(data)
        else:
            raise AssertionError((method,path))
        return copy.deepcopy(row)

    def pages(self, base, path):
        return copy.deepcopy(list(self.db[self.side(base)].values()))

    def assets(self, side, repo, release):
        return [{'id':i+1,'name':k[2],'size':len(v)} for i,(k,v) in enumerate(self.blobs.items())
                if k[:2] == (side,release['tag_name'])]

    def upload(self, side, repo, release, name, path):
        self.writes += 1
        self.blobs[side,release['tag_name'],name] = path.read_bytes()
        return next(a for a in self.assets(side,repo,release) if a['name']==name)

    def download(self, side, repo, tag, asset, path):
        path.write_bytes(self.blobs[side,tag,asset['name']])
        return merge.digest(path)

    def run_import(self, apply=True):
        self.manifest.write_text(json.dumps(self.doc))
        return merge.Importer(self.root/'state.json').execute(merge.read_manifest(self.manifest),apply)

    def test_two_destinations_and_repeat_are_idempotent(self):
        self.run_import(); before=self.writes
        self.run_import()
        self.assertEqual(self.writes,before)
        self.assertEqual(len(self.blobs),2)
        self.assertEqual(self.db['gh'][self.rel['tag_name']]['body'],self.db['gt'][self.rel['tag_name']]['body'])

    def test_preview_does_not_write_remote_or_state(self):
        report=self.run_import(False)
        self.assertEqual(self.writes,0)
        self.assertFalse((self.root/'state.json').exists())
        self.assertEqual(len(report),4)

    def test_lost_post_response_recovers_without_duplicate(self):
        self.lose_reply=True
        with self.assertRaises(TimeoutError):self.run_import()
        self.run_import()
        self.assertEqual(len(self.db['gh']),1)
        self.assertEqual(len(self.db['gt']),1)

    def test_same_name_different_bytes_preserved_and_renamed(self):
        tag=self.rel['tag_name']
        self.db['gh'][tag]={'id':10,'tag_name':tag,'name':'existing','body':'keep me'}
        self.blobs['gh',tag,'download.zip']=b'other'
        self.run_import()
        self.assertEqual(self.blobs['gh',tag,'download.zip'],b'other')
        renamed=merge.conflict_name('download.zip',self.sha)
        self.assertEqual(self.blobs['gh',tag,renamed],b'original package')
        self.assertTrue(self.db['gh'][tag]['body'].startswith('keep me'))
        before=self.writes;self.run_import();self.assertEqual(before,self.writes)

    def test_edits_after_import_are_preserved(self):
        self.run_import()
        self.db['gh'][self.rel['tag_name']]['body']='user edit without marker'
        self.run_import()
        self.assertEqual(self.db['gh'][self.rel['tag_name']]['body'],'user edit without marker')

    def test_changed_source_is_rejected(self):
        self.run_import();before=self.writes
        self.rel['body']='changed archive'
        with self.assertRaisesRegex(ValueError,'source changed'):self.run_import()
        self.assertEqual(self.writes,before)

    def test_missing_imported_release_is_not_recreated(self):
        self.run_import();self.db['gt'].clear();before=self.writes
        with self.assertRaisesRegex(ValueError,'removed or replaced'):self.run_import()
        self.assertEqual(self.writes,before)

    def test_visibility_and_tag_mismatch_block_writes(self):
        self.rel['source']['private']=False
        with self.assertRaisesRegex(ValueError,'visibility'):self.run_import()
        self.assertEqual(self.writes,0)
        self.rel['source']['private']=True;self.tag.return_value='b'*40
        with self.assertRaisesRegex(ValueError,'different commit'):self.run_import()
        self.assertEqual(self.writes,0)

    def test_corrupt_local_asset_blocks_all_writes(self):
        self.file.write_bytes(b'corruption')
        with self.assertRaisesRegex(ValueError,'checksum'):self.run_import()
        self.assertEqual(self.writes,0)

    def test_path_escape_and_unsafe_names_rejected(self):
        self.rel['assets'][0]['file']='../outside'
        with self.assertRaisesRegex(ValueError,'inside'):self.run_import()
        self.rel['assets'][0]['file']='download.zip'
        self.rel['assets'][0]['name']='../file'
        with self.assertRaisesRegex(ValueError,'attachment name'):self.run_import()
        self.assertEqual(self.writes,0)


if __name__=='__main__':
    unittest.main()
