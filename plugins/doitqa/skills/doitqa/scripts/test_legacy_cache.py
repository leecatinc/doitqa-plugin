import json
import os
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import local_history as lh
import managed_purge
import test_reference_cache as fixture


class Legacy(unittest.TestCase):
    publish = fixture.Cache.publish

    def setUp(self):
        fixture.Cache.setUp(self)
        self.cache = self.root/'.doitqa'
        self.folder = self.cache/'references'/lh.sha(self.account.encode())/self.project/self.board/lh.sha(b'all')
        generation = str(uuid.uuid4())
        self.gen = self.folder/generation
        self.legacy = self.gen/'plan'/(self.doc+'.md')
        for group,body in [('base',b'original'), ('server',b'original'), ('plan',b'unsent')]:
            (self.gen/group).mkdir(parents=True)
            (self.gen/group/(self.doc+'.md')).write_bytes(body)
        row = dict(category='plan',state='current',base_hash=lh.sha(b'original'),
                   sha256=lh.sha(b'original'),version=1,edit_revision=1)
        (self.folder/'current.json').write_text(json.dumps(dict(generation=generation,items={self.doc:row})))

        for path in [self.cache,*self.cache.rglob("*")]:
            path.chmod(0o700 if path.is_dir() else 0o600)

    @unittest.skipUnless(hasattr(os,"geteuid"),"POSIX ownership")
    def test_shared_and_link(self):
        self.legacy.chmod(0o660)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b"original")
        self.legacy.unlink()
        self.legacy.symlink_to(self.gen/"base"/self.legacy.name)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b"original")
        self.assertFalse((self.cache/".git").exists())

    def test_transfer_once_and_purge(self):
        lh.git(self.root,'init','--quiet')
        (self.root/'.git').chmod(0o700)
        (self.root/'.git/info').chmod(0o700)
        (self.root/'.git/info/exclude').chmod(0o600)
        result = self.publish(b'original')
        self.assertTrue(result['history_created'])
        row = result['items'][self.doc]
        self.assertEqual(row['state'],'local')
        work = Path(row['work'])
        self.assertEqual(work.read_bytes(),b'unsent')
        self.assertEqual(self.legacy.read_bytes(),b'unsent')
        self.assertFalse(self.legacy.stat().st_mode & 0o200)
        work.write_bytes(b'next')
        self.publish(b'remote')
        self.assertEqual(work.read_bytes(),b'next')
        self.assertTrue(lh.git(self.root,'check-ignore','.doitqa'))
        managed_purge.purge_work(self.cache,self.project,self.board)
        self.assertFalse(self.legacy.exists())
        self.assertFalse(work.exists())

    def test_revoke(self):
        self.publish(b'original')
        self.publish(b'original',allowed=False)
        self.assertFalse(self.legacy.exists())

    def test_interruption(self):
        put = lh.put
        def fail(path,*args,**kwargs):
            if 'work' in path.parts and path.name==self.doc+'.md':
                raise OSError
            return put(path,*args,**kwargs)
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        self.assertEqual(self.legacy.read_bytes(),b'unsent')
        row = self.publish(b'original')['items'][self.doc]
        self.assertEqual(Path(row['work']).read_bytes(),b'unsent')

    def test_unknown_ref_is_preserved_without_enrollment(self):
        other=self.cache/'ref'
        other.mkdir(mode=0o700)
        original=other/'manual.md'
        original.write_bytes(b'unattributed')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original')
        self.assertEqual(original.read_bytes(),b'unattributed')
        self.assertEqual(self.legacy.read_bytes(),b'unsent')
        self.assertFalse((self.cache/'.git').exists())

    def test_unknown_or_active(self):
        for path in [self.gen/'extra',self.folder/'sync.lock',self.cache/'.git']:
            path.mkdir()
            with self.assertRaises(lh.UnsafeWorkspace):
                self.publish(b'original')
            path.rmdir()
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original',allowed=False)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'different')
        (self.gen/'base'/self.legacy.name).write_bytes(b'bad')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original')
        self.assertFalse((self.cache/'.git').exists())
        self.assertEqual(self.legacy.read_bytes(),b'unsent')

    def test_before_git(self):
        with patch.object(lh,'initialize',side_effect=OSError), self.assertRaises(OSError):
            self.publish(b'original')
        row = self.publish(b'original')['items'][self.doc]
        self.assertEqual(Path(row['work']).read_bytes(),b'unsent')

    def interrupted(self):
        put = lh.put
        def fail(path,data,*args):
            if path.name=='legacy.json' and json.loads(data)['complete']:
                raise OSError
            return put(path,data,*args)
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        return self.cache/lh.work_path('reference',self.project,self.board,self.doc,'md')

    def test_interrupted_revoke(self):
        path = self.interrupted()
        self.assertTrue(path.exists())
        self.publish(b'original',allowed=False)
        self.assertFalse(path.exists())
        self.assertFalse(self.legacy.exists())

    def test_mixed_work(self):
        path = self.interrupted()
        path.write_bytes(b'user')
        with self.assertRaises(lh.UnsafeWorkspace):
            managed_purge.purge_work(self.cache,self.project,self.board)
        self.assertEqual(path.read_bytes(),b'user')
        self.assertEqual(self.legacy.read_bytes(),b'unsent')

    def test_partial(self):
        extra = str(uuid.uuid4())
        path = self.folder/'current.json'
        manifest = json.loads(path.read_bytes())
        manifest['items'][extra] = manifest['items'][self.doc]
        path.write_text(json.dumps(manifest))
        for group in ('base','server','plan'):
            lh.put(self.gen/group/(extra+'.md'),b'original')
        self.publish(b'original',extra=(extra,True))
        self.publish(b'original',extra=(extra,False))
        self.assertFalse((self.gen/'plan'/(extra+'.md')).exists())
        self.assertEqual(self.legacy.read_bytes(),b'unsent')

    def after_server(self):
        put = lh.put
        def fail(path,data,*args):
            put(path,data,*args)
            if path.parent.parent.parent.name=='server' and path.suffix=='.md':
                raise OSError
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        return self.cache/lh.work_path('reference',self.project,self.board,self.doc,'md')

    def test_post_server_revoke(self):
        work = self.after_server()
        self.publish(b'original',allowed=False)
        self.assertFalse(work.exists())

    def test_post_server_purge(self):
        work = self.after_server()
        managed_purge.purge_work(self.cache,self.project,self.board)
        self.assertFalse(work.exists())

    def test_restart_mixed(self):
        with patch.object(lh,'initialize',side_effect=OSError), self.assertRaises(OSError):
            self.publish(b'original')
        (self.gen/'user').write_bytes(b'mine')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original')
        self.assertFalse((self.cache/'.git').exists())

    def test_old_lock_retry(self):
        lock = self.folder/'sync.lock'
        lock.mkdir()
        lh.put(self.cache/'.history-lock',b'')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original')
        lock.rmdir()
        self.assertTrue(self.publish(b'original')['history_created'])

    def test_published_receipt_retry(self):
        put = lh.put
        def fail(path,data,*args):
            put(path,data,*args)
            if path.name=='legacy.json':
                raise OSError
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        self.assertTrue((self.folder/'sync.lock').exists())
        self.assertTrue(self.publish(b'original')['history_created'])

    def test_mixed_parent(self):
        self.interrupted()
        user = self.folder.parent/'user'
        user.write_bytes(b'user')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.publish(b'original')
        self.assertEqual(user.read_bytes(),b'user')

    def test_unenrolled_purge(self):
        with self.assertRaises(lh.UnsafeWorkspace):
            managed_purge.apply(self.root,None,[dict(action='purge')])
        self.assertFalse((self.cache/'.history-lock').exists())
        self.assertEqual(self.legacy.read_bytes(),b'unsent')

    def test_enrollment_after_init_interruption(self):
        import managed_device as device
        import legacy_cache
        home = self.root/'home'
        home.mkdir(mode=0o700)
        with patch.object(device.connect,'HOME',str(home)), patch.object(device.connect,'BASE','https://doitqa.com'):
            client = device.Device(self.root,self.account)
            client.id = self.device
            items = {self.doc: (dict(version=1,edit_revision=1,policy_revision=1), b'original')}
            with patch.object(client,'request',return_value=[]), patch.object(client,'verify_workspace',side_effect=OSError):
                with self.assertRaises(OSError):
                    legacy_cache.adopt(self.root,client,client.binding,self.project,self.board,'all',items)
            client.id = str(uuid.uuid4())
            with self.assertRaises(lh.UnsafeWorkspace):
                client.verify_workspace(self.cache)
            client.id = self.device
            client.verify_workspace(self.cache)
            self.assertTrue((self.cache/('.device-'+client.binding)).exists())

    def test_withdrawal_after_enrollment_before_seed(self):
        self.withdraw_before_seed(False)

    def add_second_document(self):
        other=str(uuid.uuid4())
        item=self.folder/'current.json'
        data=json.loads(item.read_bytes())
        data['items'][other]=data['items'][self.doc]
        item.write_bytes(lh.encode(data))
        for group in ('base','server','plan'):
            lh.put(self.gen/group/(other+'.md'),b'other edit' if group=='plan' else b'original')
        return other

    def test_partial_withdrawal_after_files_before_completion(self):
        import reference_cache
        from unittest.mock import Mock
        other=self.add_second_document()
        put=lh.put
        def stop(path,data,*args):
            if path.name=='legacy.json' and json.loads(data)['complete']:
                raise InterruptedError()
            put(path,data,*args)
        with patch.object(lh,'put',stop),self.assertRaises(InterruptedError):
            self.publish(b'original',extra=(other,True))
        rel=lh.work_path('reference',self.project,self.board,other,'md')
        self.assertEqual((self.cache/rel).read_bytes(),b'other edit')
        kept=Path(self.publish(b'original')['items'][self.doc]['work'])
        self.assertEqual(kept.read_bytes(),b'unsent')
        self.assertFalse((self.cache/rel).exists())
        self.assertFalse((self.cache/rel.replace('/work/','/base/')).exists())
        self.assertFalse((self.gen/'plan'/(other+'.md')).exists())
        client=Mock(binding=lh.sha(('https://doitqa.com/'+self.account).encode()),account=self.account)
        client.request.return_value=[]
        client.reference_access.return_value=False
        reference_cache.check_workspace(self.root,client,self.project,self.board)
        self.assertFalse(kept.exists())
        edits=lh.withdrawn_edits(self.cache,client.binding,self.project,self.board)
        self.assertEqual({p.read_bytes() for p in edits.iterdir()},{b'unsent',b'other edit'})

    def test_partial_revocation_interrupt_before_seed_then_board_withdrawal(self):
        import legacy_cache, reference_cache
        from unittest.mock import Mock
        other=self.add_second_document()
        origin='https://doitqa.com'
        binding=lh.sha((origin+'/'+self.account).encode())
        client=Mock(origin=origin,binding=binding,id=self.device,account=self.account)
        client.journal_key.return_value=b'fixture'
        client.request.return_value=[]
        client.reference_access.return_value=False
        row=(dict(version=1,edit_revision=1,policy_revision='v1/true/true'),b'original')
        self.assertTrue(legacy_cache.adopt(self.root,client,binding,self.project,self.board,
                                           'all',{self.doc:row,other:row}))
        receipt=self.cache/'references/legacy.json'
        manifest=self.cache/'references/index'/self.project/(self.board+'.json')
        put=lh.put
        def interrupt(path,*args):
            put(path,*args)
            if path==receipt:
                raise InterruptedError()
        with patch.object(lh,'put',interrupt),self.assertRaises(InterruptedError):
            legacy_cache.seed(self.cache,binding,self.project,self.board,{other:row},manifest,client=client)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(legacy_cache.can_enroll(self.cache,client))
        self.assertFalse(reference_cache.check_workspace(self.root,client,self.project,self.board)['board_visible'])
        self.assertFalse(receipt.exists())
        self.assertFalse((self.gen/'plan'/(other+'.md')).exists())
        folder=lh.withdrawn_edits(self.cache,binding,self.project,self.board)
        self.assertEqual({p.read_bytes() for p in folder.iterdir()},{b'unsent',b'other edit'})

    def test_bundle_revocation_before_seed(self):
        self.withdraw_before_seed(True)

    def withdraw_before_seed(self,bundle):
        import managed_device as device
        import legacy_cache
        import reference_cache
        home = self.root/'home'
        home.mkdir(mode=0o700)
        with patch.object(device.connect,'HOME',str(home)), patch.object(device.connect,'BASE','https://doitqa.com'):
            client = device.Device(self.root,self.account)
            client.id = self.device
            items = {self.doc: (dict(version=1,edit_revision=1,policy_revision='v1/true/true'), b'original')}
            with patch.object(client,'request',return_value=[]), patch.object(client,'reference_access',return_value=False):
                self.assertTrue(legacy_cache.adopt(self.root,client,client.binding,self.project,self.board,'all',items))
                self.assertTrue(self.legacy.exists())
                receipt = self.cache/'references'/'legacy.json'
                original = receipt.read_bytes()
                for key in ('binding','bootstrap','root','parts','complete'):
                    altered = json.loads(original)
                    if key=='complete':
                        altered[key]=True
                    elif key=='parts':
                        altered[key][0]=lh.sha(b'other')
                    else:
                        altered[key]='other'
                    receipt.write_bytes(lh.encode(altered))
                    with self.assertRaises((ValueError,OSError)):
                        reference_cache.check_workspace(self.root,client,self.project,self.board)
                    self.assertEqual(self.legacy.read_bytes(),b'unsent')
                receipt.write_bytes(original)
                if bundle:
                    manifest=self.cache/'references/index'/self.project/(self.board+'.json')
                    legacy_cache.seed(self.cache,client.binding,self.project,self.board,{},manifest,client=client)
                else:
                    result = reference_cache.check_workspace(self.root,client,self.project,self.board)
                    self.assertFalse(result['board_visible'])
                self.assertFalse(self.legacy.exists())
                edits=lh.withdrawn_edits(self.cache,client.binding,self.project,self.board)
                self.assertEqual([f.read_bytes() for f in edits.iterdir()],[b'unsent'])
                self.assertFalse((self.cache/'references'/'legacy.json').exists())
                self.assertFalse((self.gen/'base'/self.legacy.name).exists())

    def test_parent_exclude_retry(self):
        lh.git(self.root,'init','--quiet')
        admin = self.root/'.git'
        exclude = admin/'info/exclude'
        admin.chmod(0o700)
        exclude.parent.chmod(0o700)
        exclude.chmod(0o600)
        original = exclude.read_bytes()
        put = lh.put
        def fail(path,data,*args):
            if path.name=='legacy.json':
                raise OSError
            return put(path,data,*args)
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        self.assertEqual(exclude.read_bytes(),original)
        self.assertTrue(self.publish(b'original')['history_created'])

    def test_interrupted_before_git_marker(self):
        put = lh.put
        def fail(path,data,*args):
            if path.name=='doitqa.json':
                raise OSError
            return put(path,data,*args)
        with patch.object(lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'original')
        self.assertFalse((self.cache/'.git').exists())
        row = self.publish(b'original')['items'][self.doc]
        self.assertEqual(Path(row['work']).read_bytes(),b'unsent')

    def test_mixed_parent_purge(self):
        self.interrupted()
        user = self.folder.parent/'mine'
        user.write_bytes(b'user')
        with self.assertRaises(lh.UnsafeWorkspace):
            managed_purge.purge_work(self.cache,self.project,self.board)
        self.assertEqual(user.read_bytes(),b'user')
        self.assertEqual(self.legacy.read_bytes(),b'unsent')

    def test_no_exclude_before_retry(self):
        lh.git(self.root,'init','--quiet')
        admin = self.root/'.git'
        exclude = admin/'info/exclude'
        admin.chmod(0o700)
        exclude.parent.chmod(0o700)
        exclude.unlink()
        with patch.object(lh,'put',side_effect=OSError), self.assertRaises(OSError):
            self.publish(b'original')
        self.assertFalse(exclude.exists())

    def test_mixed_unenrolled_purge(self):
        (self.cache/'mine').write_bytes(b'user')
        with self.assertRaises(lh.UnsafeWorkspace):
            managed_purge.apply(self.root,None,[dict(action='purge')])
        self.assertFalse((self.cache/'.history-lock').exists())

    def test_unenrolled_user_git_untouched(self):
        from unittest.mock import Mock
        client = Mock()
        lh.git(self.cache,'init','--quiet')
        before = set(self.cache.rglob('*'))
        with self.assertRaises(lh.UnsafeWorkspace):
            managed_purge.apply(self.root,client,[dict(action='purge')])
        self.assertEqual(set(self.cache.rglob('*')),before)
        client.request.assert_not_called()
