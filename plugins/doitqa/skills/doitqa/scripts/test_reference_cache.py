import io
import time
from unittest.mock import patch
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import uuid
import reference_cache as cache


class Cache(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.account=str(uuid.uuid4())
        self.device=str(uuid.uuid4())
        self.board,self.project,self.doc=[str(uuid.uuid4()) for _ in range(3)]

    def publish(self,data, *, name=None, category='qa', valid=True, allowed=True, complete=True, compare=None, scope='all', authorize=None, extra=None, reuse=False, offered=None, desktop=None, raw=False, changes=None, omit=()):
        name=name or self.doc+'.md'
        buf=io.BytesIO()
        sync=dict(device_id=self.device,purge_directives=[],board=self.board,account=self.account,project=self.project,complete=complete,issued_at=int(time.time()))
        doc=dict(local_history_allowed=allowed,local_copy_allowed=allowed,policy_revision='v1/true/true',temp_copy_ttl=3600,attachment_refs=[],ai_auto_apply_allowed=False,version=1,edit_revision=1,id=self.doc,board_id=self.board,filename=name,category=category,scopes=[dict(name='project',is_common=False)],
                 size_bytes=len(data),sha256=cache.digest(data) if valid else 'bad')
        if changes:
            doc.update(changes)
        for key in omit:
            doc.pop(key)
        with tarfile.open(fileobj=buf,mode='w') as a:
            documents=[doc]
            parts=[(name,data)]
            if reuse:
                sync['reused']=[self.doc]
                parts=[]
            if extra:
                extra_id,allowed=extra[:2]
                documents.append(dict(doc,id=extra_id,filename=extra_id+'.md',local_history_allowed=allowed))
                if len(extra)>2:
                    documents[-1]['policy_revision']=extra[2]
                parts.append((extra_id+'.md',data))
            for path,body in parts+[('index.json',json.dumps({'documents':documents,'sync':sync}).encode())]:
                item=tarfile.TarInfo(path)
                item.size=len(body)
                a.addfile(item,io.BytesIO(body))
        buf.seek(0)
        if raw:
            return buf
        from types import SimpleNamespace
        client=SimpleNamespace(binding=cache.digest(('https://doitqa.com/'+self.account).encode()),journal_key=lambda:b'fixture',request=lambda _:[],id=self.device,account=self.account,origin='https://doitqa.com',verify_workspace=lambda *a,**kw:None,authorize=authorize or (lambda *_:None))
        return cache.sync(self.root,self.account,self.project,self.board,scope,buf,client=client,compare=compare,offered=offered,desktop=desktop)

    def test_board_categories_preserve_metadata_and_file_location(self):
        first = self.publish(b'first', category='reference')['items'][self.doc]
        self.assertEqual(first['category'], 'reference')
        category = 'custom_' + str(uuid.uuid4())
        second = self.publish(b'first', category=category)['items'][self.doc]
        self.assertEqual(second['category'], category)
        self.assertEqual(first['work'], second['work'])

    def test_custom_category_must_be_a_canonical_board_id(self):
        for value in ['custom_', 'custom_../other', 'custom_' + 'x'*36, 'custom_' + str(uuid.uuid4()).upper(), None]:
            with self.subTest(category=value), self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'body', category=value)
        self.assertFalse((self.root/'.doitqa').exists())

    def test_board_withdrawal_without_new_bundle(self):
        from unittest.mock import Mock
        client = Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()),
                      account=self.account,id=self.device,origin='https://doitqa.com')
        client.request.return_value=[]
        client.journal_key.return_value=b'fixture'
        board = self.board
        original=self.doc
        work = Path(self.publish(b'server')['items'][self.doc]['work'])
        work.write_bytes(b'unsent')
        self.board, self.doc = str(uuid.uuid4()), str(uuid.uuid4())
        other = Path(self.publish(b'other')['items'][self.doc]['work'])
        other.write_bytes(b'survives')
        probe = lambda: cache.check_workspace(self.root,client,self.project,board)
        client.reference_access.side_effect=OSError('offline')
        with self.assertRaises(OSError):
            probe()
        self.assertEqual(work.read_bytes(),b'unsent')
        client.reference_access.side_effect=None
        client.reference_access.return_value=True
        self.assertEqual(probe(),dict(ready=False,board_visible=True))
        self.assertEqual(work.read_bytes(),b'unsent')
        client.reference_access.return_value=False
        for _ in range(2):
            self.assertEqual(probe(),dict(ready=False,board_visible=False))
            self.assertFalse(work.exists())
            self.assertEqual(other.read_bytes(),b'survives')
        index=self.root/'.doitqa'/'references'/'index'/self.project/(board+'.json')
        self.assertEqual(json.loads(index.read_bytes()),{})

        folder=cache.lh.withdrawn_edits(self.root/'.doitqa',client.binding,self.project,board)
        self.assertEqual([f.read_bytes() for f in folder.glob(original+'-*.md')],[b'unsent'])
        self.assertIsNone(cache.lh.withdrawn_edits(self.root/'.doitqa','other',self.project,board))

    def test_withdrawal_excludes_unchanged_prior_server(self):
        self.publish(b'base')
        self.publish(b'next',changes=dict(version=2,edit_revision=2))
        self.publish(b'next',allowed=False)
        binding=cache.digest(('https://doitqa.com/'+self.account).encode())
        self.assertIsNone(cache.lh.withdrawn_edits(self.root/'.doitqa',binding,self.project,self.board))

    def test_withdrawal_after_resumed_server_replace(self):
        self.server_replace_before_withdrawal(True)

    def test_withdrawal_after_server_replace_before_manifest(self):
        self.server_replace_before_withdrawal(False)

    def server_replace_before_withdrawal(self,resume):
        from unittest.mock import Mock
        client=Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.request.return_value=[]
        client.reference_access.return_value=False
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        replace=cache.replace_work
        def stop(*args,**kwargs):
            replace(*args,**kwargs)
            raise InterruptedError()
        with patch.object(cache,'replace_work',stop),self.assertRaises(InterruptedError):
            self.publish(b'next',changes=dict(version=2,edit_revision=2))
        self.assertEqual(work.read_bytes(),b'next')
        if resume:
            self.publish(b'third',changes=dict(version=3,edit_revision=3))
            self.assertEqual(work.read_bytes(),b'third')
            self.assertFalse(cache.lh.head(self.root/'.doitqa'))
        self.assertFalse(cache.check_workspace(self.root,client,self.project,self.board)['board_visible'])
        self.assertFalse(work.exists())
        self.assertIsNone(cache.lh.withdrawn_edits(self.root/'.doitqa',client.binding,self.project,self.board))

    def test_withdrawal_interrupted_object_only(self):
        from unittest.mock import Mock
        client=Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.request.return_value=[]
        client.reference_access.return_value=False
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        work.write_bytes(b'edit')
        root=self.root/'.doitqa'
        git=cache.lh.git
        def interrupt(root,action,*args,**kwargs):
            if action=='update-index':
                raise InterruptedError()
            return git(root,action,*args,**kwargs)
        with patch.object(cache.lh,'git',interrupt),self.assertRaises(InterruptedError):
            self.publish(b'base')
        objects=lambda:git(root,'cat-file','--batch-all-objects','--batch-check=%(objectname)')
        self.assertFalse(cache.lh.head(root))
        self.assertTrue(objects())
        for path in (root/'references').rglob('*'):
            if path.is_file():
                path.unlink()
        self.assertFalse(cache.check_workspace(self.root,client,self.project,self.board)['board_visible'])
        self.assertFalse(objects())

    def test_withdrawal_with_only_git_history(self):
        from unittest.mock import Mock
        client=Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.request.return_value=[]
        client.reference_access.return_value=False
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        root=self.root/'.doitqa'
        work.write_bytes(b'edited')
        self.publish(b'base')
        self.assertTrue(cache.lh.head(root))
        for path in (root/'references').rglob('*'):
            if path.is_file():
                path.unlink()
        self.assertFalse(cache.check_workspace(self.root,client,self.project,self.board)['board_visible'])
        self.assertFalse(cache.lh.head(root))

    def test_board_withdrawal_refuses_unknown_files_and_lost_index(self):
        from unittest.mock import Mock
        client=Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.request.return_value=[]
        client.reference_access.return_value=False
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        index=self.root/'.doitqa'/'references'/'index'/self.project/(self.board+'.json')
        saved=index.read_bytes()
        for invalid in (None,b'',b'{}',saved):
            if invalid is None:
                index.unlink()
            else:
                index.write_bytes(invalid)
            if invalid==saved:
                (work.parent/'unknown.md').write_bytes(b'other')
            with self.assertRaises(ValueError):
                cache.check_workspace(self.root,client,self.project,self.board)
            self.assertEqual(work.read_bytes(),b'base')

    def test_no_git_board_withdrawal_marks_rotation(self):
        from unittest.mock import Mock
        client=Mock(binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.request.return_value=[]
        client.reference_access.return_value=False
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        with patch.object(cache.lh,'git_program',return_value=None):
            reply=cache.check_workspace(self.root,client,self.project,self.board)
        self.assertEqual(reply,dict(ready=False,manual_only=True,board_visible=False))
        self.assertFalse(work.exists())
        self.assertTrue(cache.lh.pending_rotation(self.root/'.doitqa',client.binding).exists())

    def test_missing_ttl_leaves_no_work_or_recovery(self):
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'not-for-disk',omit=('temp_copy_ttl',))
        self.assertEqual(list(self.root.iterdir()),[])

    def test_manifest_does_not_infer_permission(self):
        for field,value in [('temp_copy_ttl',True),('temp_copy_ttl',0),('temp_copy_ttl',3601),
                            ('ai_auto_apply_allowed',None),('ai_auto_apply_allowed',True),
                            ('policy_revision',1),('policy_revision','v1/true/false'),('attachment_refs',None)]:
            with self.subTest(field=field,value=value),self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'body',changes={field:value})
            self.assertFalse((self.root/'.doitqa').exists())

    def test_desktop_withdrawal_excludes_initial_server_backup(self):
        self.publish(b'base',desktop=(self.doc,1,1,b'edit'))
        self.publish(b'edit',changes=dict(version=2,edit_revision=2))
        self.publish(b'latest',changes=dict(version=3,edit_revision=3))
        self.publish(b'latest',allowed=False)
        binding=cache.digest(('https://doitqa.com/'+self.account).encode())
        folder=cache.lh.withdrawn_edits(self.root/'.doitqa',binding,self.project,self.board)
        self.assertNotIn(b'base',[p.read_bytes() for p in folder.iterdir()] if folder else [])

    def test_reference_desktop_uses_shared_work(self):
        save = lambda body:self.publish(b'base',desktop=(self.doc,1,1,body))
        self.assertEqual(save(b'edit'),dict(status='recorded'))
        root = self.root/'.doitqa'
        head = cache.lh.head(root)
        self.assertEqual(save(b'edit'),dict(status='unchanged'))
        self.assertEqual(cache.lh.head(root),head)
        self.assertEqual(save(None)['comparison'],dict(body='local'))
        self.assertEqual(save(b'next'),dict(status='recorded'))
        work = Path(self.publish(b'base')['items'][self.doc]['work'])
        self.assertEqual(work.read_bytes(),b'next')
        work.write_bytes(b'external')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            save(b'overwrite')
        self.assertEqual(work.read_bytes(),b'external')
        self.assertEqual(self.publish(b'changed',desktop=(self.doc,1,1,None))['comparison'],dict(body='conflict'))
        self.assertEqual(self.publish(b'changed',desktop=(self.doc,1,1,b'edited')),dict(status='review_required'))
        self.assertEqual(work.read_bytes(),b'external')

    def test_reference_three_way_before_sync(self):
        self.publish(b'base')
        compare = (self.doc,1,1,None)
        self.assertEqual(self.publish(b'server',desktop=compare)['comparison'],dict(body='server'))
        self.publish(b'server',desktop=(self.doc,1,1,b'same'))
        self.assertEqual(self.publish(b'same',desktop=compare)['comparison'],dict(body='same_change'))
        self.assertEqual(self.publish(b'same',desktop=compare)['comparison'],dict(body='unchanged'))

    def test_reference_compare_input_changed(self):
        path = Path(self.publish(b'base')['items'][self.doc]['work'])
        calls = []
        def change(*_):
            calls.append(1)
            if len(calls)==2:
                path.write_bytes(b'changed outside')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'base',desktop=(self.doc,1,1,None),authorize=change)
        self.assertEqual(path.read_bytes(),b'changed outside')

    def test_reference_late_initial_reply(self):
        from unittest.mock import Mock
        client = Mock(account=self.account,id=self.device,origin='https://doitqa.com')
        def reply(*_):
            self.publish(b'newer')
            return self.publish(b'old',raw=True)
        client.bundle.side_effect = reply
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            cache.download(self.root,client,self.project,self.board,'all',link='fixture')
        self.assertEqual((self.root/'.doitqa/references/work'/self.project/self.board/(self.doc+'.md')).read_bytes(),b'newer')

    def test_initial_reply_after_interrupted_isolation(self):
        from unittest.mock import Mock
        origin = 'https://doitqa.com'
        binding = cache.digest((origin+'/'+self.account).encode())
        client = Mock(account=self.account,id=self.device,origin=origin,binding=binding)
        def reply(*_):
            self.publish(b'newer')
            with cache.lh.history(self.root,binding) as (root,state,_):
                with patch.object(cache.lh,'finish_isolation',side_effect=OSError), self.assertRaises(OSError):
                    cache.lh.isolate(root,state,binding)
            return self.publish(b'old',raw=True)
        client.bundle.side_effect = reply
        home = Path(self.temp.name)/'home'
        self.root = Path(self.temp.name)/'isolated'
        self.root.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        with patch.object(Path,'home',return_value=home):
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                cache.download(self.root,client,self.project,self.board,'all',link='fixture')
            with cache.lh.history(self.root,binding) as (root,_,recovered):
                self.assertTrue(recovered)
                for folder in ('base','work'):
                    self.assertEqual((root/'references'/folder/self.project/self.board/(self.doc+'.md')).read_bytes(),b'newer')

    def test_initial_reply_before_pending_rotation(self):
        from unittest.mock import Mock
        origin = 'https://doitqa.com'
        binding = cache.digest((origin+'/'+self.account).encode())
        client = Mock(account=self.account,id=self.device,origin=origin,binding=binding)
        home = self.root/'home'
        home.mkdir(mode=0o700)
        self.root = self.root/'workspace'
        self.root.mkdir(mode=0o700)
        root = self.root/'.doitqa'
        def reply(*_):
            self.publish(b'newer')
            cache.lh.put(cache.lh.pending_rotation(root,binding),binding.encode())
            return self.publish(b'old',raw=True)
        client.bundle.side_effect = reply
        with patch.object(Path,'home',return_value=home):
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                cache.download(self.root,client,self.project,self.board,'all',link='fixture')
            self.assertTrue(cache.lh.pending_rotation(root,binding).exists())
            with cache.lh.history(self.root,binding) as (_,_,rotated):
                self.assertTrue(rotated)
                for folder in ('work','base'):
                    self.assertEqual((root/'references'/folder/self.project/self.board/(self.doc+'.md')).read_bytes(),b'newer')

    def test_reference_holds_lock_through_download(self):
        from unittest.mock import Mock
        self.publish(b'base')
        origin = 'https://doitqa.com'
        client = Mock(account=self.account,id=self.device,origin=origin,binding=cache.digest((origin+'/'+self.account).encode()))
        def reply(*_):
            with self.assertRaises(OSError):
                self.publish(b'competing')
            return self.publish(b'current',raw=True)
        client.bundle.side_effect = reply
        row = cache.download(self.root,client,self.project,self.board,'all',link='fixture')
        self.assertEqual(Path(row['items'][self.doc]['work']).read_bytes(),b'current')

    def test_reference_desktop_new_head_requires_review(self):
        work=Path(self.publish(b'base')['items'][self.doc]['work'])
        self.publish(b'base',desktop=(self.doc,1,1,b'first edit'))
        old_head=cache.lh.head(self.root/'.doitqa')
        for change in (dict(version=2),dict(edit_revision=2),dict(version=2,edit_revision=2)):
            result=self.publish(b'server',changes=change,desktop=(self.doc,1,1,b'unconfirmed'))
            self.assertEqual(result,dict(status='review_required'))
            self.assertEqual(work.read_bytes(),b'first edit')
            self.assertEqual(cache.lh.head(self.root/'.doitqa'),old_head)
        self.assertEqual(self.publish(b'server',changes=change,desktop=(self.doc,2,2,None))['comparison'],dict(body='conflict'))
        self.assertEqual(self.publish(b'server',changes=change,desktop=(self.doc,2,2,b'first edit')),dict(status='review_required'))

    def test_reference_desktop_rejects_old_or_revoked(self):
        work = Path(self.publish(b'base')['items'][self.doc]['work'])
        for version,revision in [(2,1),(1,2)]:
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'base',desktop=(self.doc,version,revision,b'edit'))
        self.assertEqual(work.read_bytes(),b'base')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'base',allowed=False,desktop=(self.doc,1,1,b'edit'))
        self.assertFalse(work.exists())

    def test_cli_rejects_before_creating_workspace(self):
        import os
        import runpy
        import sys
        from unittest.mock import Mock
        import managed_device
        cache.lh.git(self.root,'init','--quiet')
        admin = self.root/'.git'
        exclude = admin/'info/exclude'
        admin.chmod(0o700)
        exclude.parent.chmod(0o700)
        exclude.chmod(0o600)
        original = exclude.read_bytes()
        client = Mock(account=self.account,id=self.device,origin='https://doitqa.com',
                      binding=cache.digest(('https://doitqa.com/'+self.account).encode()))
        client.register.return_value = []
        argv = [cache.__file__,'--account',self.account,'--board',self.board,
                '--project',self.project,'--scope','all']
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w') as archive:
            data = json.dumps(dict(sync=dict(complete=False),documents=[])).encode()
            entry = tarfile.TarInfo('index.json')
            entry.size = len(data)
            archive.addfile(entry,io.BytesIO(data))
        stream.seek(0)
        client.bundle.side_effect = [cache.lh.UnsafeWorkspace('rejected link'),stream]
        before = os.umask(0o077)
        self.addCleanup(os.umask,before)
        for _ in range(2):
            with patch.object(managed_device,'Device',return_value=client), patch.object(Path,'cwd',return_value=self.root), patch.object(sys,'argv',argv), patch.object(sys,'stdin',io.StringIO('link')), self.assertRaisesRegex(SystemExit,'Use the server copy'):
                runpy.run_path(cache.__file__,run_name='__main__')
            self.assertFalse((self.root/'.doitqa').exists())
            self.assertEqual(exclude.read_bytes(),original)
        self.assertEqual(client.bundle.call_count,2)
        self.assertTrue(stream.closed)
        client.verify_workspace.assert_not_called()

    def test_repeat_and_full_fallback(self):
        root = self.root/'.doitqa'
        work = Path(self.publish(b'first')['items'][self.doc]['work'])
        offered = cache.offers(root,self.project,self.board)
        self.assertEqual(offered,{self.doc:cache.digest(b'first')})
        work.write_bytes(b'edit')
        reused = self.publish(b'first',reuse=True,offered=offered)
        self.assertEqual(reused['reused'],1)
        self.assertEqual(reused['items'][self.doc]['state'],'local')
        server = root/'references/server'/self.project/self.board/(self.doc+'.md')
        server.write_bytes(b'wrong')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'first',reuse=True,offered=offered)
        self.assertEqual(work.read_bytes(),b'edit')
        self.assertEqual(self.publish(b'latest')['items'][self.doc]['state'],'conflict')
        self.assertEqual(server.read_bytes(),b'latest')

    def test_unauthorized_or_unrequested_reuse(self):
        row = self.publish(b'first')['items'][self.doc]
        offered = {self.doc:cache.digest(b'first')}
        for options in [{},{'offered':{self.doc:cache.digest(b'other')}}]:
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'first',reuse=True,**options)
        self.assertEqual(Path(row['work']).read_bytes(),b'first')

        revoked=self.publish(b'first',reuse=True,offered=offered,allowed=False)
        self.assertEqual(revoked['items'],{})
        self.assertFalse(Path(row['work']).exists())
        root=self.root/'.doitqa/references'
        for folder in ('work','server','base'):
            self.assertFalse(list((root/folder).rglob(self.doc+'.*')))
        self.assertEqual(json.loads((root/'index'/self.project/(self.board+'.json')).read_bytes()),{})

    def test_scope_index_refresh_keeps_one_work_path(self):
        path=self.publish(b'first')['items'][self.doc]['work']
        scopes=[dict(name='next',is_common=False)]
        result=self.publish(b'first',category='plan',scope='project',changes={'scopes':scopes})
        self.assertEqual(result['items'],{})
        root=self.root/'.doitqa/references'
        index=json.loads((root/'index'/self.project/(self.board+'.json')).read_bytes())
        self.assertEqual(index[self.doc]['scopes'],scopes)
        self.assertEqual(index[self.doc]['category'],'plan')
        self.assertEqual(index[self.doc]['work'],path)
        self.assertEqual(list((root/'work').rglob('*.md')),[Path(path)])

        Path(path).unlink()
        missing=self.publish(b'first',category='decision',scope='project')['items'][self.doc]
        self.assertEqual((missing['state'],missing['category'],missing['work']),('missing','decision',path))
        self.assertEqual(missing['scopes'][0]['name'],'project')
        self.assertFalse(Path(path).exists())

    def test_atomic_resave_during_backup_inventory(self):
        work=Path(self.publish(b'first')['items'][self.doc]['work'])
        put=cache.lh.put
        def race(path,data,*args):
            put(path,data,*args)
            if path.name==self.board+'.json' and b'replacing_work' in data:
                put(work,b'first',b'first')
        with patch.object(cache.lh,'put',race),self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'new')
        self.assertEqual(work.read_bytes(),b'first')
        self.publish(b'new',allowed=False)
        self.assertFalse(work.exists())
        self.assertFalse(list(work.parent.glob('*.prior')))

    def test_atomic_resave_at_detach(self):
        work=Path(self.publish(b'first')['items'][self.doc]['work'])
        rename=Path.rename
        def race(path,target):
            if path==work:
                cache.lh.put(work,b'first',b'first')
            return rename(path,target)
        with patch.object(Path,'rename',race):
            self.publish(b'new')
        self.assertEqual(work.read_bytes(),b'new')
        self.publish(b'new',allowed=False)
        self.assertFalse(work.exists())
        self.assertFalse(list(work.parent.glob('*.prior')))

    def test_atomic_resave_and_late_write_at_detach(self):
        work=Path(self.publish(b'first')['items'][self.doc]['work'])
        rename=Path.rename
        def race(path,target):
            if path!=work:
                return rename(path,target)
            cache.lh.put(work,b'first',b'first')
            with work.open('ab') as writer:
                result=rename(path,target)
                writer.write(b'-late')
            return result
        with patch.object(Path,'rename',race),self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'new')
        self.assertEqual(work.read_bytes(),b'first-late')
        self.assertEqual(self.publish(b'new')['items'][self.doc]['state'],'conflict')
        self.publish(b'new',allowed=False)
        self.assertFalse(work.exists())
        self.assertFalse(list(work.parent.glob('*.prior')))

    def test_delete_before_detach_is_missing(self):
        work=Path(self.publish(b'first')['items'][self.doc]['work'])
        put=cache.lh.put
        def race(path,data,*args):
            put(path,data,*args)
            if path.name==self.board+'.json' and b'replacing_work' in data:
                work.unlink()
        with patch.object(cache.lh,'put',race),self.assertRaises(FileNotFoundError):
            self.publish(b'new')
        row=self.publish(b'new',category='plan')['items'][self.doc]
        self.assertEqual((row['state'],row['category']),('missing','plan'))
        self.assertFalse(work.exists())

    def test_temporary_downgrade_removes_work_before_isolation(self):
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            other=str(uuid.uuid4())
            extra=(other,True,'v1/true/true')
            items=self.publish(b'base',extra=extra)['items']
            work=Path(items[self.doc]['work'])
            sibling=Path(items[other]['work'])
            sibling.write_bytes(b'keep')
            with work.open('ab') as writer:
                self.publish(b'base',extra=extra,desktop=(self.doc,1,1,b'withdrawn'))
                writer.write(b'-late')
            self.assertTrue(list(work.parent.glob('*.prior')))
            isolate=cache.lh.isolate
            def inspect(*args,**kwargs):
                self.assertFalse(work.exists())
                self.assertFalse(list(work.parent.glob('*.prior')))
                return isolate(*args,**kwargs)
            with patch.object(cache.lh,'isolate',side_effect=inspect) as intercepted:
                self.publish(b'base',extra=extra,changes=dict(local_history_allowed=False,policy_revision='v1/true/false'))
                self.assertTrue(intercepted.called)
            self.assertEqual(sibling.read_bytes(),b'keep')
            root=self.root/'.doitqa'
            objects=cache.lh.git(root,'cat-file','--batch-all-objects','--batch-check=%(objecttype) %(objectname)')
            for line in objects.splitlines():
                kind,oid=line.split()
                if kind==b'blob':
                    self.assertIn(cache.lh.git(root,'cat-file','blob',oid.decode()),(b'base',b'keep'))
            self.assertFalse(list(Path(home).rglob('*.prior')))

    def test_late_writer_preserved_until_revocation(self):
        for desktop in (None,(self.doc,1,1,b'edited')):
            path=Path(self.publish(b'first')['items'][self.doc]['work'])
            with path.open('ab') as writer:
                self.publish(b'new' if desktop is None else b'first',desktop=desktop)
                writer.write(b'-late')
            self.assertEqual(path.read_bytes(),b'new' if desktop is None else b'edited')
            self.assertIn(b'first-late',[p.read_bytes() for p in path.parent.glob('*.prior')])
            self.publish(b'new',allowed=False)
            self.assertFalse(list(path.parent.glob('*.prior')))

    def test_interrupted_work_refresh(self):
        path=Path(self.publish(b'first')['items'][self.doc]['work'])
        put=cache.lh.put
        def interrupt(target,*args,**kwargs):
            if target==path and not path.exists():
                raise InterruptedError
            return put(target,*args,**kwargs)
        with patch.object(cache.lh,'put',interrupt), self.assertRaises(InterruptedError):
            self.publish(b'new')
        self.assertFalse(path.exists())
        self.publish(b'new')
        self.assertEqual(path.read_bytes(),b'new')

    def test_conflict(self):
        path=self.doc+'.md'
        old=self.publish(b'base')
        local=Path(old['items'][self.doc]['work'])
        local.write_bytes(b'local')
        with self.assertRaises(ValueError):
            self.publish(b'bad',valid=False)
        self.assertEqual(local.read_bytes(),b'local')
        out=self.publish(b'server',category='plan')
        self.assertEqual(out['items'][self.doc]['state'],'conflict')
        self.assertEqual([(self.root/'.doitqa'/'references'/k/self.project/self.board/path).read_bytes() for k in ('base','work','server')],[b'base',b'local',b'server'])
        self.assertEqual(self.publish(b'local')['items'][self.doc]['state'],'current')

    def test_clean_candidate_requires_choice_and_is_not_persisted(self):
        local=Path(self.publish(b'old\nkeep\nbase\n')['items'][self.doc]['work'])
        local.write_bytes(b'local\nkeep\nbase\n')
        remote=b'old\nkeep\nserver\n'
        entry=self.publish(remote,compare=self.doc)['items'][self.doc]
        self.assertEqual(entry['state'],'conflict')
        preview=entry['comparison']
        self.assertEqual(preview['status'],'clean')
        self.assertEqual(preview['candidate'],'local\nkeep\nserver\n')
        self.assertEqual(local.read_bytes(),b'local\nkeep\nbase\n')
        root=self.root/'.doitqa'
        manifest=root/'references/index'/self.project/(self.board+'.json')
        self.assertNotIn(b'comparison',manifest.read_bytes())
        self.assertNotIn('comparison',self.publish(remote)['items'][self.doc])
        self.assertNotIn('comparison',self.publish(remote,compare=str(uuid.uuid4()))['items'][self.doc])

    def test_conflicted_preview_or_manual_fallback(self):
        local=Path(self.publish(b'base\n')['items'][self.doc]['work'])
        local.write_bytes(b'local\n')
        def compare():
            return self.publish(b'server\n',compare=self.doc)['items'][self.doc]['comparison']
        preview=compare()
        self.assertEqual(preview['status'],'conflict')
        for key in ['base','work','server']:
            self.assertIn(preview[key],preview['candidate'])
        git=cache.lh.git
        def unavailable(root,*args,**kwargs):
            if args[0]=='merge-file':
                raise FileNotFoundError()
            return git(root,*args,**kwargs)
        with patch.object(cache.lh,'git',unavailable):
            manual=compare()
        self.assertEqual(manual['status'],'manual')
        self.assertIsNone(manual['candidate'])
        self.assertEqual(manual['work'],'local\n')
        self.assertEqual(local.read_bytes(),b'local\n')

    def test_preview_is_scoped_and_checked_again_before_return(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'changed')
        with patch('merge_preview.compare') as merge:
            self.assertEqual(self.publish(b'server',compare=self.doc,scope='elsewhere')['items'],{})
            merge.assert_not_called()
        checks=[]
        def withdrawn(*args):
            checks.append(args)
            if len(checks)>1:
                raise cache.lh.UnsafeWorkspace()
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'server',compare=self.doc,scope='PROJECT',authorize=withdrawn)
        self.assertEqual(len(checks),2)
        self.assertEqual(local.read_bytes(),b'changed')

    def test_concurrent_local_edit_invalidates_proposal(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'one')
        git=cache.lh.git
        def concurrent(root,*args,**kwargs):
            result=git(root,*args,**kwargs)
            if args[0]=='merge-file':
                local.write_bytes(b'two')
            return result
        with patch.object(cache.lh,'git',concurrent), self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'server',compare=self.doc)
        self.assertEqual(local.read_bytes(),b'two')

    def test_existing_workspace_without_git_can_compare_only_fresh_authorized_item(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'local')
        def files():
            return {p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        before=files()
        with patch.object(cache.lh,'git_program',return_value=None):
            from unittest.mock import Mock
            client=Mock()
            client.request.return_value=[]
            self.assertEqual(cache.check_workspace(self.root,client),dict(ready=False,manual_only=True))
            client.verify_workspace.assert_called_once_with(self.root/'.doitqa',existing_only=True)
            client.request.return_value=[dict(action='hold')]
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                cache.check_workspace(self.root,client)
            item=self.publish(b'server',compare=self.doc)['items'][self.doc]
            self.assertEqual(item['state'],'manual')
            self.assertNotIn('work',item)
            preview=item['comparison']
            self.assertIsNone(preview['candidate'])
            self.assertEqual([preview[k] for k in ('base','work','server')],['base','local','server'])
            for params in [dict(scope='elsewhere'),dict(complete=False)]:
                with self.assertRaises(cache.lh.UnsafeWorkspace):
                    self.publish(b'server',compare=self.doc,**params)
            self.assertEqual(files(),before)

    def test_manual_comparison_rejects_branch_and_index_changes(self):
        work = Path(self.publish(b'base')['items'][self.doc]['work'])
        work.write_bytes(b'local')
        self.publish(b'base')
        admin = self.root/'.doitqa/.git'
        with patch.object(cache.lh,'git_program',return_value=None):
            for name in ('HEAD','index','refs/heads/doitqa'):
                path = admin/name
                old = path.read_bytes()
                path.write_bytes(old+b'tamper')
                with self.assertRaises(cache.lh.UnsafeWorkspace):
                    self.publish(b'base',compare=self.doc)
                path.write_bytes(old)
            self.assertEqual(self.publish(b'base',compare=self.doc)['items'][self.doc]['state'],'manual')

    def test_offline_policy_roundtrip_requires_fresh_body(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'unsent')
        self.publish(b'base')
        root=self.root/'.doitqa'
        changes=dict(policy_revision=str(uuid.uuid4())+'/true/true')
        offered=cache.offers(root,self.project,self.board)
        self.assertIn(self.doc,offered)
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'base',changes=changes,reuse=True,offered=offered)
        self.assertFalse(local.exists())
        self.assertNotIn(self.doc,cache.offers(root,self.project,self.board))
        self.assertFalse(cache.lh.head(root))
        self.publish(b'base',changes=changes)
        self.assertEqual(local.read_bytes(),b'base')

    def test_regrant_preserves_unaffected_sibling_and_blocks_stale_desktop_retry(self):
        other=str(uuid.uuid4())
        extra=(other,True,'v1/true/true')
        items=self.publish(b'base',extra=extra)['items']
        sibling=Path(items[other]['work'])
        sibling.write_bytes(b'keep')
        self.publish(b'base',extra=extra)
        token=str(uuid.uuid4())+'/true/true'
        for _ in range(2):
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'base',extra=extra,changes=dict(policy_revision=token),
                             desktop=(self.doc,1,1,b'stale','v1/true/true'))
            self.assertFalse(Path(items[self.doc]['work']).exists())
            self.assertEqual(sibling.read_bytes(),b'keep')
        fresh=self.publish(b'base',extra=extra,changes=dict(policy_revision=token))['items']
        self.assertEqual(fresh[other]['base'],items[other]['base'])
        self.assertEqual(sibling.read_bytes(),b'keep')
        self.assertEqual(Path(fresh[self.doc]['work']).read_bytes(),b'base')

    def test_no_git_policy_roundtrip_blocks_manual_preview(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'unsent')
        changes=dict(policy_revision=str(uuid.uuid4())+'/true/true')
        with patch.object(cache.lh,'git_program',return_value=None):
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'base',compare=self.doc,changes=changes)
        self.assertFalse(local.exists())
        self.publish(b'base',changes=changes)
        self.assertEqual(local.read_bytes(),b'base')

    def test_no_git_purges_denied_sibling_before_comparison(self):
        other=str(uuid.uuid4())
        entries=self.publish(b'base',extra=(other,True))['items']
        local=Path(entries[self.doc]['work'])
        local.write_bytes(b'changed')
        sibling=Path(entries[other]['work'])
        sibling.write_bytes(b'unsent')
        root=self.root/'.doitqa'
        with patch.object(cache.lh,'git_program',return_value=None):
            reply=self.publish(b'new',extra=(other,False),compare=self.doc)
            self.assertEqual(reply['items'][self.doc]['comparison']['work'],'changed')
            self.assertFalse(any((root/'references').rglob(other+'.*')))
            manifest=root/'references/index'/self.project/(self.board+'.json')
            self.assertNotIn(other,json.loads(manifest.read_bytes()))
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'new',allowed=False,compare=self.doc)
            self.assertFalse(local.exists())
            self.assertEqual(json.loads(manifest.read_bytes()),{})
        with tempfile.TemporaryDirectory() as home, patch.object(Path,'home',return_value=Path(home)):
            self.publish(b'restored')
        self.assertFalse(any(root.glob('.rotate-*')))

    def test_input_changed_during_final_authorization(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'edit')
        calls=[]
        def change(*args):
            calls.append(args)
            if len(calls)==2:
                local.write_bytes(b'updated')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'server',compare=self.doc,authorize=change)
        self.assertEqual(local.read_bytes(),b'updated')

    def test_snapshot_failure_cannot_return_a_manual_preview(self):
        import merge_preview
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'local')
        real_owned=cache.lh.owned
        def refused(path,*args,**kwargs):
            if path.name.startswith(cache.lh.MERGE_SCRATCH):
                raise cache.lh.UnsafeWorkspace()
            return real_owned(path,*args,**kwargs)
        with patch.object(merge_preview,'descriptor_dir',return_value=None):
            with patch.object(cache.lh,'owned',refused), self.assertRaises(cache.lh.UnsafeWorkspace):
                self.publish(b'server',compare=self.doc)
            with patch.object(tempfile.TemporaryDirectory,'cleanup',side_effect=OSError('cleanup')), self.assertRaises(OSError):
                self.publish(b'server',compare=self.doc)
        self.assertEqual(local.read_bytes(),b'local')

    def test_private_snapshot_fallback_does_not_pass_live_paths(self):
        import merge_preview
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'local')
        git=cache.lh.git
        paths=[]
        def snapshot(root,*args,**kwargs):
            if args[0]=='merge-file':
                paths.extend(map(Path,args[-3:]))
                self.assertEqual([p.read_bytes() for p in paths],[b'local',b'base',b'server'])
                self.assertTrue(all(p.parent.parent==root for p in paths))
            return git(root,*args,**kwargs)
        with patch.object(merge_preview,'descriptor_dir',return_value=None), patch.object(cache.lh,'git',snapshot):
            preview=self.publish(b'server',compare=self.doc)['items'][self.doc]['comparison']
        self.assertEqual(preview['status'],'conflict')
        self.assertEqual(len(paths),3)
        self.assertFalse(any(p.exists() for p in paths))

    def test_no_git_does_not_leave_partial_workspace(self):
        with patch.object(cache.lh.shutil, 'which', return_value=None), self.assertRaises(ValueError):
            self.publish(b'base')
        self.assertFalse((self.root/'.doitqa').exists())

    def test_local_revert(self):
        local=Path(self.publish(b'base')['items'][self.doc]['work'])
        local.write_bytes(b'edit')
        self.publish(b'base')
        local.write_bytes(b'base')
        self.assertEqual(self.publish(b'base')['items'][self.doc]['state'],'current')
        self.assertEqual(cache.lh.git(self.root/'.doitqa','status','--porcelain'),b'')

    def test_policy(self):
        with self.assertRaises(ValueError):
            self.publish(b'incomplete',complete=False)
        self.assertFalse((self.root/'.doitqa').exists())
        result=self.publish(b'restricted',allowed=False)
        self.assertEqual(result['server_only'],1)
        self.assertFalse(list(self.root.rglob('*.md')))

    def test_local_history(self):
        first=self.publish(b'initial')
        self.assertTrue(first['history_created'])
        local=Path(first['items'][self.doc]['work'])
        local.write_bytes(b'edit')
        result=self.publish(b'initial')
        self.assertFalse(result['history_created'])
        self.assertEqual(result['items'][self.doc]['state'],'local')
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'rev-list','--count','HEAD').strip(),b'2')
        self.assertEqual(cache.lh.git(root,'status','--porcelain'),b'')
        self.publish(b'edit')
        self.publish(b'new')
        self.assertEqual(local.read_bytes(),b'new')
        self.assertEqual(cache.lh.git(root,'status','--porcelain'),b'')
        self.assertEqual(cache.lh.git(root,'rev-list','--count','HEAD').strip(),b'3')

    def test_cross_volume_switch_refuses_untrusted_quarantine(self):
        self.root = self.root / 'workspace'
        self.root.mkdir(mode=0o700)
        with patch.object(cache.lh, 'needs_local_quarantine', return_value=True):
            original = self.publish(b'private')
            path = Path(original['items'][self.doc]['work'])
            archive = cache.lh.quarantine_parent(self.root/'.doitqa', True)
            archive.write_bytes(b'not an archive')
            self.account, self.device = str(uuid.uuid4()), str(uuid.uuid4())
            with self.assertRaises((OSError, cache.lh.UnsafeWorkspace)):
                self.publish(b'new account')
            self.assertEqual(path.read_bytes(), b'private')
            self.assertEqual(archive.read_bytes(), b'not an archive')

    def test_cross_volume_switch_keeps_old_documents_outside_workspace(self):
        self.root = self.root / 'workspace'
        self.root.mkdir(mode=0o700)
        with patch.object(cache.lh, 'needs_local_quarantine', return_value=True):
            self._revocation_and_switch(True)

    def test_revocation_and_switch(self):
        self._revocation_and_switch(False)

    def _revocation_and_switch(self, local):
        with tempfile.TemporaryDirectory() as home, patch.object(Path,'home',return_value=Path(home)):
            result=self.publish(b'old')
            path=Path(result['items'][self.doc]['work'])
            path.write_bytes(b'local')
            self.publish(b'old')
            self.publish(b'old',allowed=False)
            self.assertFalse(path.exists())
            self.assertFalse(list(self.root.rglob('*.md')))
            self.assertFalse(cache.lh.head(self.root/'.doitqa'))
            self.publish(b'same')
            path.write_bytes(b'never inherit')
            self.publish(b'same')
            self.account=str(uuid.uuid4())
            self.device=str(uuid.uuid4())
            current=self.publish(b'new account')
            self.assertEqual(current['items'][self.doc]['state'],'current')
            self.assertEqual(path.read_bytes(),b'new account')
            for item in self.root.rglob('*.md'):
                self.assertEqual(item.read_bytes(), b'new account')
            root=self.root/'.doitqa'
            objects=cache.lh.git(root,'cat-file','--batch-all-objects','--batch-check=%(objecttype) %(objectname)')
            for line in objects.splitlines():
                kind,oid=line.split()
                if kind==b'blob':
                    self.assertEqual(cache.lh.git(root,'cat-file','blob',oid.decode()),b'new account')
            archive = cache.lh.quarantine_parent(root, local)
            self.assertNotIn(self.root, archive.parents)
            self.assertEqual(len(list(archive.rglob('history.git'))),2)

    def test_initial_copy_interrupted(self):
        real=cache.lh.put
        for label in ('base','work','server'):
            self.doc=str(uuid.uuid4())
            def fail(path,*args):
                real(path,*args)
                if label in path.parts and path.suffix=='.md':
                    raise OSError('crash after write')
            with patch.object(cache.lh,'put',fail), self.assertRaises(OSError):
                self.publish(b'base')
            result=self.publish(b'base')
            self.assertEqual(result['items'][self.doc]['state'],'current')

    def test_server_change_after_interrupted_manifest(self):
        real=cache.lh.put
        def fail(path,*args):
            real(path,*args)
            if 'index' in path.parts:
                raise OSError('manifest persisted')
        for data in (b'old',b'new'):
            with patch.object(cache.lh,'put',fail),self.assertRaises(OSError):
                self.publish(data)
        item=self.publish(b'latest')['items'][self.doc]
        self.assertEqual(Path(item['work']).read_bytes(),b'latest')

    def test_policy_denial_preserves_unverified_creation(self):
        real=cache.lh.put
        def fail(path,*args):
            real(path,*args)
            if 'index' in path.parts:
                raise OSError('manifest persisted')
        with patch.object(cache.lh,'put',fail), self.assertRaises(OSError):
            self.publish(b'old')
        path=self.root/'.doitqa'/cache.lh.work_path('reference',self.project,self.board,self.doc,'md')
        real(path,b'unrelated')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.publish(b'new',allowed=False)
        self.assertEqual(path.read_bytes(),b'unrelated')

    def test_purge_after_interrupted_changed_server(self):
        from managed_purge import purge_work
        real=cache.lh.put
        for label,data in [('base',b'first'),('server',b'second')]:
            def fail(path,*args):
                real(path,*args)
                if label in path.parts and path.suffix=='.md':
                    raise OSError('interrupted copy')
            with patch.object(cache.lh,'put',fail),self.assertRaises(OSError):
                self.publish(data)
        root=self.root/'.doitqa'
        purge_work(root,self.project,self.board)
        self.assertFalse(any((root/'references').rglob('*.md')))

    def test_unrelated_server_file_after_real_interruption(self):
        from managed_purge import purge_work
        real=cache.lh.put
        def fail(path,*args):
            real(path,*args)
            if 'server' in path.parts and path.suffix=='.md':
                raise OSError('interrupted after server write')
        with patch.object(cache.lh,'put',fail),self.assertRaises(OSError):
            self.publish(b'first')
        root=self.root/'.doitqa'
        path=root/'references/server'/self.project/self.board/(self.doc+'.md')
        real(path,b'unrelated',b'first')
        for action in (lambda:self.publish(b'new'),lambda:self.publish(b'new',allowed=False),
                       lambda:purge_work(root,self.project,self.board)):
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                action()
            self.assertEqual(path.read_bytes(),b'unrelated')
        import managed_purge
        from unittest.mock import Mock
        command=dict(action='purge',operation_id=str(uuid.uuid4()),project_id=self.project,board_id=self.board)
        client=Mock(account=self.account,origin='https://doitqa.com')
        client.request.return_value=[command]
        client.journal_key.return_value=b'fixture'
        with patch.object(Path,'home',return_value=self.root), self.assertRaises(cache.lh.UnsafeWorkspace):
            managed_purge.apply(self.root,client,[command])
        client.request.assert_called_once_with(dict(action='poll'))
        client.reject.assert_not_called()
        self.assertEqual(path.read_bytes(),b'unrelated')
        real(path,b'first',b'unrelated')
        self.assertEqual(self.publish(b'new')['items'][self.doc]['state'],'current')

        client.request.reset_mock()
        client.request.side_effect=[[command],[]]
        with patch.object(Path,'home',return_value=self.root):
            self.assertEqual(managed_purge.apply(self.root,client,[command]),[])
        client.reject.assert_called_once_with(root,self.project,self.board)
        self.assertEqual(client.request.call_count,2)
        client.request.assert_called_with(dict(command,action='acknowledge'))
        self.assertFalse(any((root/'references').rglob('*.md')))

    def test_paths(self):
        with self.assertRaises(ValueError):
            self.publish(b'x',name='../other.md')
        (self.root/'.doitqa').symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(ValueError):
            self.publish(b'x')


if __name__=='__main__':
    unittest.main()
