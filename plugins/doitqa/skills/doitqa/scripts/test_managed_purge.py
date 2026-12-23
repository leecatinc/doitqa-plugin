import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import managed_purge as p
import local_history as h
import reference_cache as cache


class Purge(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()
        mock=patch.object(Path,'home',return_value=self.home)
        mock.start()
        self.addCleanup(mock.stop)
        self.workspace=self.home/'work'
        self.workspace.mkdir(mode=0o700)
        self.account,self.project,self.board,self.keep,self.item=(str(uuid4()) for _ in range(5))
        self.key='a'*64
        self.origin='https://qa.invalid'
        self.binding=h.sha((self.origin+'/'+self.account).encode())
        self.command=dict(operation_id=str(uuid4()),project_id=self.project,board_id=self.board,action='purge')
        self.rows=[self.command]
        self.receipts=[]
        self.root=self.workspace/'.doitqa'

    def journal_key(self):
        return b'fixture-independent-key'

    def verify_workspace(self,root,require_active):
        self.assertEqual(root,self.root)
        self.assertFalse(require_active)

    def reject(self,root,project,board):
        self.assertEqual((root,project,board),(self.root,self.project,self.board))

    def request(self,row):
        if row['action']=='acknowledge':
            self.assertEqual(row,dict(self.command,action='acknowledge'))
            self.receipts.append(row)
            self.rows=[]
        return self.rows

    def populate(self,archive=False):
        with h.history(self.workspace,self.binding) as (root,state,_):
            for board,body in [(self.board,b'gone'),(self.keep,b'keep')]:
                row=dict(binding=self.binding,project=self.project,board=board,id=self.item,
                         kind='reference',codec='md',local_copy_allowed=True,
                         local_history_allowed=True,policy_revision=1)
                h.checkpoint(root,state,row,body,'edit')
                path=h.work_path('reference',self.project,board,self.item,'md')
                h.put(cache.path_for(root,path),body)
                h.put(cache.path_for(root,'references/index/'+self.project+'/'+board+'.json'),
                      h.encode({self.item:{}}))
            if archive:
                h.isolate(root,state,self.binding,switch=True)

    def apply(self):
        return p.apply(self.workspace,self,self.rows)

    def verify(self,root,archived=False):
        self.assertEqual(len(self.receipts),1)
        self.assertFalse((root/h.work_path('reference',self.project,self.board,self.item,'md')).exists())
        path=h.work_path('reference',self.project,self.keep,self.item,'md')
        self.assertEqual((root/path).read_bytes(),b'keep')
        self.assertEqual(h.git(root,'cat-file','blob','HEAD:'+path,archived=archived),b'keep')
        removed=h.git(root,'hash-object','--stdin',data=b'gone',archived=archived).strip()
        self.assertNotIn(removed,h.git(root,'cat-file','--batch-all-objects','--batch-check=%(objectname)',archived=archived))
        self.assertFalse(any(root.glob('.doitqa-*')))

    def test_purge_prior_uncommitted_edits_only_for_selected_board(self):
        self.populate(False)
        def edit(board):
            path=h.withdrawn_edits(self.root,self.binding,self.project,board,create=True)/'edit.md'
            h.put(path,b'edit')
            return path
        removed,kept=edit(self.board),edit(self.keep)
        self.assertEqual(self.apply(),[])
        self.assertFalse(removed.exists())
        self.assertEqual(kept.read_bytes(),b'edit')
        self.verify(self.root)

    def test_purge_edits_retry_partial_and_ack_failure(self):
        self.populate(False)
        edits=h.withdrawn_edits(self.root,self.binding,self.project,self.board,create=True)
        for name in ('a.md','b.md'):
            h.put(edits/name,b'private')
        unlink=Path.unlink
        def interrupt(path,*args,**kwargs):
            if path.parent==edits and len(list(edits.iterdir()))==1:
                raise InterruptedError()
            return unlink(path,*args,**kwargs)
        with patch.object(Path,'unlink',interrupt),self.assertRaises(InterruptedError):
            self.apply()
        self.assertEqual(len(list(edits.iterdir())),1)
        self.assertFalse(self.receipts)
        request=self.request
        def disconnect(row):
            if row['action']=='acknowledge':
                raise TimeoutError()
            return request(row)
        with patch.object(self,'request',side_effect=disconnect),self.assertRaises(TimeoutError):
            self.apply()
        self.assertFalse(edits.exists())
        self.assertFalse(self.receipts)
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_purge_after_empty_initial_marker(self):
        self.interrupted_marker(0)

    def test_purge_after_partial_initial_marker(self):
        self.interrupted_marker(12)

    def test_purge_after_init_locks(self):
        self.interrupted_marker(None)

    def interrupted_marker(self, size):
        self.populate()
        def interrupt(path, data):
            if size is None:
                for name in ('HEAD.lock','config.lock'):
                    (path.parent/name).touch(mode=0o600, exist_ok=False)
            else:
                path.touch(mode=0o600, exist_ok=False)
                path.write_bytes(data[:size])
            raise InterruptedError()
        with h.history(self.workspace,self.binding) as (root,state,_):
            with patch.object(h,'private_marker',side_effect=interrupt),self.assertRaises(InterruptedError):
                h.isolate(root,state,self.binding)
        self.assertEqual(self.apply(),[])
        self.assertEqual(len(self.receipts),1)
        self.assertFalse((self.root/'.doitqa-isolate.json').exists())

    def test_purge_before_empty_replacement_publication(self):
        self.interrupt_empty(False)

    def test_purge_before_account_switch_publication(self):
        self.interrupt_empty(True)

    def interrupt_empty(self, switch):
        self.populate()
        put=h.put
        def stop(path,data,*args):
            if path.name=='.doitqa-isolate.json' and not json.loads(data).get('preparing'):
                raise InterruptedError()
            return put(path,data,*args)
        with h.history(self.workspace,self.binding) as (root,state,_):
            with patch.object(h,'put',side_effect=stop),self.assertRaises(InterruptedError):
                h.isolate(root,state,'f'*64 if switch else self.binding,switch=switch)
        self.assertEqual(self.apply(),[])
        self.assertEqual(len(self.receipts),1)
        self.assertFalse((self.root/'.doitqa-isolate.json').exists())

    def test_purge_after_initializing_replacement(self):
        self.populate()
        initialize=h.initialize
        def interrupt(*args):
            initialize(*args)
            raise InterruptedError()
        with h.history(self.workspace,self.binding) as (root,state,_):
            with patch.object(h,'initialize',side_effect=interrupt),self.assertRaises(InterruptedError):
                h.isolate(root,state,self.binding)
        self.assertEqual(self.apply(),[])
        self.assertEqual(len(self.receipts),1)
        self.assertFalse((self.root/'.doitqa-isolate.json').exists())
        self.assertFalse(any((self.home/'.doitqa-history-quarantine').glob('*/.git')))

    def test_purge_after_building_private_index(self):
        self.interrupt_replacement(True)

    def test_purge_after_unpublished_replacement(self):
        self.interrupt_replacement(False)

    def test_purge_after_private_preflight_lock(self):
        self.interrupt_replacement(False,1)

    def test_purge_after_private_publication_lock(self):
        self.interrupt_replacement(False,2)

    def interrupt_replacement(self, building, lock_number=None):
        from unittest.mock import Mock
        import execution_draft as draft
        self.populate()
        version=str(uuid4())
        raw=b'{"memo":"base"}'
        row=dict(binding=self.binding,project=self.project,board=self.keep,id=self.item,
                 kind='run',codec='json',local_copy_allowed=True,local_history_allowed=True,
                 policy_revision='v1/true/true',editable=True,ordinary_shared=True,version=version,
                 edit_revision=version,work_scope='run_memo',sha256=h.sha(raw))
        client=Mock(binding=self.binding)
        client.register.return_value=[]
        client.execution_draft.return_value=row,raw
        draft.run(self.workspace,client,self.project,self.keep,'run',self.item,version,
                  edit=b'{"memo":"mine"}',base_sha=row['sha256'],policy=row['policy_revision'])
        put=h.put
        def stop(path,data,*args):
            if building and path.name=='doitqa.pending' and json.loads(data)['phase']=='prepared':
                raise InterruptedError()
            if not building and path.name=='.doitqa-isolate.json' and not json.loads(data).get('preparing'):
                raise InterruptedError()
            return put(path,data,*args)
        lock=h.index_lock
        count=0
        def interrupt_lock(admin):
            nonlocal count
            if admin.parent!=self.root:
                count+=1
                if count==lock_number:
                    (admin/'index.lock').touch(mode=0o600,exist_ok=False)
                    raise InterruptedError()
            return lock(admin)
        with h.history(self.workspace,self.binding) as (root,state,_):
            with patch.object(h,'index_lock',interrupt_lock),patch.object(h,'put',side_effect=stop),self.assertRaises(InterruptedError):
                h.isolate(root,state,self.binding,client=client)
        if lock_number:
            self.assertEqual(count,lock_number)
        self.assertEqual(self.apply(),[])
        self.assertEqual(len(self.receipts),1)
        self.assertFalse((self.root/'.doitqa-isolate.json').exists())
        self.assertFalse(any((self.home/'.doitqa-history-quarantine').glob('*/.git')))
        diff=draft.run(self.workspace,client,self.project,self.keep,'run',self.item,version,compare=True)
        self.assertEqual(diff['comparison'],dict(memo='local'))

    def test_compare_after_other_board_mandatory_purge(self):
        import execution_draft as draft
        from unittest.mock import Mock
        self.populate()
        version=str(uuid4())
        raw=b'{"memo":"base"}'
        row=dict(binding=self.binding,project=self.project,board=self.keep,id=self.item,
                 kind='run',codec='json',local_copy_allowed=True,local_history_allowed=True,
                 policy_revision='v1/true/true',editable=True,ordinary_shared=True,version=version,
                 edit_revision=version,work_scope='run_memo',sha256=h.sha(raw))
        client=Mock(binding=self.binding)
        client.register.return_value=[]
        client.execution_draft.return_value=row,raw
        def call(**args):
            return draft.run(self.workspace,client,self.project,self.keep,'run',self.item,version,**args)
        checkpoint=h.checkpoint
        def interrupt(*args):
            value=checkpoint(*args)
            if args[-1]=='edit':
                raise InterruptedError()
            return value
        def save():
            return call(edit=b'{"memo":"mine"}',base_sha=row['sha256'],policy=row['policy_revision'])
        with patch.object(h,'checkpoint',side_effect=interrupt),self.assertRaises(InterruptedError):
            save()
        old=h.head(self.root)
        self.assertEqual(self.apply(),[])
        self.assertNotEqual(h.head(self.root),old)
        marker=json.loads(h.file_bytes(self.root/'.git/doitqa.json'))
        self.assertEqual(marker['index_sha256'],h.sha(h.file_bytes(self.root/'.git/index')))
        self.assertFalse(save()['checkpointed'])
        self.assertEqual(call(compare=True)['comparison'],dict(memo='local'))

    def test_execution_draft_objects_removed_only_for_directed_board(self):
        self.populate()
        with h.history(self.workspace,self.binding) as (root,state,_):
            anchors=root/'references/draft-index'/self.project
            for board in (self.board,self.keep):
                h.put(cache.path_for(root,'references/draft-index/'+self.project+'/'+board+'.json'),
                      h.encode({'run/'+self.item:dict(revision=str(uuid4()),sha256=h.sha(b'draft'))}))
            for kind,scope,field in [('run','run_memo','memo'),('result','result_correction','note')]:
                for board in (self.board,self.keep):
                    data=h.encode({field:board})
                    row=dict(binding=self.binding,project=self.project,board=board,id=self.item,
                             kind=kind,codec='json',local_copy_allowed=True,local_history_allowed=True,
                             policy_revision=str(uuid4())+'/true/true',editable=True,ordinary_shared=True,version=1,
                             edit_revision=1,work_scope=scope,sha256=h.sha(data))
                    h.checkpoint(root,state,row,data,'base')
        self.assertEqual(self.apply(),[])
        self.verify(self.root)
        self.assertFalse((anchors/(self.board+'.json')).exists())
        self.assertTrue((anchors/(self.keep+'.json')).exists())
        objects=h.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)').splitlines()
        for kind,field in [('run','memo'),('result','note')]:
            removed=h.git(self.root,'hash-object','--stdin',data=h.encode({field:self.board})).strip()
            self.assertNotIn(removed,objects)
            path=h.work_path(kind,self.project,self.keep,self.item,'json')
            self.assertEqual(h.git(self.root,'cat-file','blob','HEAD:'+path),h.encode({field:self.keep}))

    def test_editor_board_purge_for_all_projection_kinds(self):
        self.populate()
        removed=[]
        anchors=self.root/'references/draft-index'/self.project
        with h.history(self.workspace,self.binding) as (root,state,_):
            index={}
            for kind,scope,body in [
                ('task','editor_body',dict(body=None)),('document','editor_body',dict(body=None)),
                ('scenario','scenario_structure',dict(case_ids=[self.item])),
                ('case','case_markdown',dict(body_markdown='test\r\n')),
                ('request','request_body',dict(body=None))]:
                data=h.encode(dict(title=kind,**body))
                version=str(uuid4())
                row=dict(binding=self.binding,project=self.project,board=self.board,id=self.item,
                         kind=kind,codec='json',local_copy_allowed=True,local_history_allowed=True,
                         policy_revision='v1/true/true',editable=True,ordinary_shared=True,version=version,
                         edit_revision=version if kind=='scenario' else (0 if kind=='case' else 1),
                         work_scope=scope,sha256=h.sha(data),attachment_refs=[])
                h.checkpoint(root,state,row,data,'base')
                key=kind+'/'+self.item
                index[key]=dict(revision=version,sha256=h.sha(data))
                if kind!='scenario':
                    index[key]['edit_revision']=row['edit_revision']
                removed.append(h.git(root,'hash-object','--stdin',data=data).strip())
            h.put(cache.path_for(root,'references/draft-index/'+self.project+'/'+self.board+'.json'),h.encode(index))
        self.assertEqual(self.apply(),[])
        self.verify(self.root)
        self.assertFalse((anchors/(self.board+'.json')).exists())
        objects=h.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)').splitlines()
        self.assertFalse(set(removed).intersection(objects))

    def pending_without_git(self):
        self.populate()
        from merge_preview import manual
        from types import SimpleNamespace
        client=SimpleNamespace(authorize=lambda *_:None,verify_workspace=lambda *a,**k:None)
        with patch.object(h,'git_program',return_value=None), self.assertRaises(h.UnsafeWorkspace):
            manual(self.root,self.binding,client,self.project,self.board,self.item,{},
                   lambda _:True,cache.remove_denied)
        self.assertTrue(h.pending_rotation(self.root,self.binding).exists())
        self.assertFalse((self.root/h.work_path('reference',self.project,self.board,self.item,'md')).exists())

    def test_mandatory_purge_precedes_deferred_rotation(self):
        self.pending_without_git()
        self.assertEqual(self.apply(),[])
        self.verify(self.root)
        with h.history(self.workspace,self.binding) as (root,state,new):
            self.assertTrue(new)
            self.assertFalse(h.pending_rotation(root,self.binding).exists())
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        self.assertEqual(h.git(source,'cat-file','blob','HEAD:'+h.work_path(
            'reference',self.project,self.keep,self.item,'md'),archived=True),b'keep')

    def test_mandatory_purge_follows_deferred_rotation(self):
        self.pending_without_git()
        with h.history(self.workspace,self.binding) as (root,state,new):
            self.assertTrue(new)
        self.assertEqual(self.apply(),[])
        self.assertEqual(len(self.receipts),1)
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        removed=h.git(source,'hash-object','--stdin',data=b'gone',archived=True).strip()
        self.assertNotIn(removed,h.git(source,'cat-file','--batch-all-objects','--batch-check=%(objectname)',archived=True))
        self.assertEqual(h.git(source,'cat-file','blob','HEAD:'+h.work_path(
            'reference',self.project,self.keep,self.item,'md'),archived=True),b'keep')

    def test_interrupted_merge_blocks_reuse_and_purge_ack(self):
        self.populate()
        scratch=self.root/(h.MERGE_SCRATCH+'interrupted')
        scratch.mkdir(mode=0o700)
        h.put(scratch/'work',b'unverified')
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(self.receipts,[])
        with self.assertRaises(h.UnsafeWorkspace), h.history(self.workspace,self.binding):
            pass
        self.assertEqual((scratch/'work').read_bytes(),b'unverified')

    def test_untrusted_home_archive_prevents_purge_ack(self):
        self.populate(archive=True)
        archive = h.quarantine_parent(self.root, False)
        for marker in ('.git', '.doitqa'):
            path = archive/marker
            path.mkdir(mode=0o700)
            with self.assertRaises(h.UnsafeWorkspace):
                self.apply()
            self.assertEqual(self.receipts, [])
            path.rmdir()
        self.assertEqual(self.apply(), [])

    def test_untrusted_sibling_archive_prevents_purge_ack(self):
        self.populate()
        archive = h.quarantine_parent(self.root, True)
        archive.mkdir(mode=0o700)
        (archive/'.git').mkdir(mode=0o700)
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(self.receipts, [])

    def test_cross_volume_archive_is_purged_after_device_change(self):
        with patch.object(h, 'needs_local_quarantine', return_value=True):
            self.populate(archive=True)
        source, = h.quarantine_parent(self.root, True).iterdir()
        # The mount changed after rotation. Keep all metadata except st_dev.
        original = Path.stat
        def remounted(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path != self.root:
                return info
            from unittest.mock import Mock
            return Mock(wraps=info, st_dev=info.st_dev + 1, st_mode=info.st_mode,
                        st_uid=info.st_uid, st_ino=info.st_ino, st_nlink=info.st_nlink)
        with patch.object(Path, 'stat', remounted):
            with self.assertRaises(h.UnsafeWorkspace):
                h.checked_quarantine(self.root, True)
            self.assertEqual(self.apply(), [])
        self.verify(source,True)

    def test_quarantine(self):
        self.populate(archive=True)
        self.assertEqual(self.apply(),[])
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        self.verify(source,True)

    def test_retry(self):
        self.populate()
        with patch.object(p,'discard',side_effect=OSError('interrupted')), self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.receipts,[])
        self.assertEqual(self.apply(),[])
        self.verify(self.root)
        self.apply()
        self.assertEqual(len(self.receipts),1)

    def test_foreign_metadata(self):
        self.populate()
        unknown=self.root/'.git/user-file'
        h.put(unknown,b'keep')
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(unknown.read_bytes(),b'keep')
        self.assertEqual(self.receipts,[])

    def test_hold(self):
        self.populate()
        self.rows=[dict(self.command,action='hold')]
        self.assertEqual(self.apply(),self.rows)
        self.assertEqual(self.receipts,[])
        self.assertTrue((self.root/h.work_path('reference',self.project,self.board,self.item,'md')).exists())

    def test_before_publication(self):
        self.populate()
        stage = p.rebuild.stage
        def stop(*args,**kwargs):
            stage(*args,**kwargs)
            raise OSError('crash before journaling staged hash')
        with patch.object(p.rebuild,'stage',stop), self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.receipts,[])
        with self.assertRaises(h.UnsafeWorkspace), h.history(self.workspace,self.binding):
            pass
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_account_does_not_match(self):
        self.populate()
        self.account=str(uuid4())
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(self.receipts,[])
        self.assertTrue((self.root/h.work_path('reference',self.project,self.board,self.item,'md')).exists())

    def test_inaccessible_copy_is_not_absent(self):
        self.populate()
        actual=Path.lstat
        target=self.root/'references'/'work'
        def inaccessible(path):
            if path==target:
                raise PermissionError('not visible')
            return actual(path)
        with patch.object(Path,'lstat',inaccessible), self.assertRaises(PermissionError):
            self.apply()
        self.assertEqual(self.receipts,[])
        self.assertTrue((self.root/h.work_path('reference',self.project,self.board,self.item,'md')).exists())

    def test_unrecorded_stage_never_discarded(self):
        self.populate()
        def stop(source,binding,stage,*args,**kwargs):
            stage.mkdir(mode=0o700)
            h.put(stage/'manual',b'unrelated')
            raise OSError('stage not sealed')
        with patch.object(p.rebuild,'stage',stop), self.assertRaises(OSError):
            self.apply()
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual((self.root/'.doitqa-next/manual').read_bytes(),b'unrelated')
        self.assertEqual(self.receipts,[])

    def test_pending_directive_precedes_new_command(self):
        self.populate()
        with patch.object(p,'discard',side_effect=OSError), self.assertRaises(OSError):
            self.apply()
        other=dict(self.command,board_id=self.keep,operation_id=str(uuid4()))
        self.rows.insert(0,other)
        def request(row):
            if row['action']=='acknowledge':
                directive=dict(row,action='purge')
                self.rows=[r for r in self.rows if r!=directive]
                self.receipts.append(directive)
            return self.rows
        with patch.object(self,'request',request), patch.object(self,'reject'):
            self.assertEqual(self.apply(),[])
            self.apply()
        self.assertEqual(self.receipts,[self.command,other])

    def test_foreign_archives_and_empty_isolation(self):
        self.populate(archive=True)
        parent=self.home/'.doitqa-history-quarantine'
        original,=parent.iterdir()
        (parent/'empty').mkdir(mode=0o700)
        for index,scope in enumerate([dict(root=str(self.root),binding='f'*64),
                                     dict(root=str(self.home),binding=self.binding)]):
            archive=parent/str(index)
            archive.mkdir(mode=0o700)
            h.put(archive/'scope.json',h.encode(scope))
            h.put(archive/'.doitqa-rebuild.json',b'foreign')
        self.assertEqual(self.apply(),[])
        self.verify(original,True)
        for index in range(2):
            self.assertEqual((parent/str(index)/'.doitqa-rebuild.json').read_bytes(),b'foreign')

    def test_interrupted_git_init_retries(self):
        self.populate()
        initialize=h.initialize
        def interrupt(*args,**kwargs):
            initialize(*args,**kwargs)
            raise OSError('interrupted init')
        with patch.object(h,'initialize',interrupt), self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.receipts,[])
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_matching_archive_with_contradictory_marker(self):
        self.populate(archive=True)
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        marker=source/'history.git'/'doitqa.json'
        old=marker.read_bytes()
        h.put(marker,h.encode(dict(json.loads(old),binding='e'*64)),old)
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        h.put(marker,old,marker.read_bytes())
        h.put(source/'.doitqa-rebuild.json',h.encode(dict(receipt=dict(root=str(self.root),binding='e'*64))))
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(self.receipts,[])

    def test_creating_does_not_own_unrelated_work(self):
        self.populate()
        manifest=self.root/'references/index'/self.project/(self.board+'.json')
        h.put(manifest,h.encode({self.item:dict(state='creating',base=dict(sha256=h.sha(b'gone')))}),manifest.read_bytes())
        work=self.root/h.work_path('reference',self.project,self.board,self.item,'md')
        h.put(work,b'unrelated',b'gone')
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertEqual(work.read_bytes(),b'unrelated')
        self.assertEqual(self.receipts,[])

    def test_repeated_checkpoint_then_purge(self):
        self.populate()
        with h.history(self.workspace,self.binding) as (root,state,_):
            row=dict(binding=self.binding,project=self.project,board=self.board,id=self.item,
                     kind='reference',codec='md',local_copy_allowed=True,
                     local_history_allowed=True,policy_revision=1)
            self.assertEqual(h.checkpoint(root,state,row,b'gone','edit'),state['head'])
        self.apply()
        self.verify(self.root)

    def test_unreadable_references_block_switch(self):
        self.populate()
        actual=Path.lstat
        def deny(path):
            if path==self.root/'references':
                raise PermissionError('blocked')
            return actual(path)
        with patch.object(Path,'lstat',deny), self.assertRaises(PermissionError):
            with h.history(self.workspace,'e'*64,switch=True):
                self.fail('unexpected switch')
        with h.history(self.workspace,self.binding):
            pass

    def test_missing_active_workspace_with_and_without_archive(self):
        import shutil
        for archived in (False,True):
            self.rows=[self.command]
            self.receipts=[]
            self.populate(archive=archived)
            shutil.rmtree(self.root)
            with patch.object(self,'verify_workspace'):
                self.assertEqual(self.apply(),[])
            self.assertEqual(len(self.receipts),1)
            if archived:
                source,=(self.home/'.doitqa-history-quarantine').iterdir()
                self.verify(source,True)

    def test_incomplete_index_stays_unacknowledged(self):
        self.populate()
        name='doitqa.incomplete.'+str(uuid4())
        path=self.root/'.git'/name
        h.put(path,b'unknown')
        with self.assertRaises(p.UnverifiedResidue) as caught:
            self.apply()
        self.assertEqual(str(caught.exception),'.git/'+name)
        self.assertEqual(path.read_bytes(),b'unknown')
        self.assertEqual(self.receipts,[])

    def test_replay_after_fsck_with_different_index_mtime(self):
        import hashlib
        import subprocess
        self.populate()
        git=h.git
        mutated=[]
        def interrupt(root,*args,**kwargs):
            result=git(root,*args,**kwargs)
            if root.name=='.doitqa-next' and args[0]=='update-ref':
                index=root/'.git/index'
                old=h.file_bytes(index)
                self.assertEqual(old[:4],b'DIRC')
                self.assertGreater(int.from_bytes(old[8:12],'big'),0)
                digest=hashlib.sha1 if len(h.head(root))==40 else hashlib.sha256
                data=bytearray(old[:-digest().digest_size])
                self.assertEqual(old[len(data):],digest(data).digest())
                # Simulate a different mtime in the first entry's stat cache.
                data[20:24]=(1200000000).to_bytes(4,'big')
                changed=bytes(data)+digest(data).digest()
                h.put(index,changed,old)
                mutated.append(h.sha(changed))
            if root.name=='.doitqa-next' and args[0]=='fsck':
                marker=json.loads(h.file_bytes(root/'.git/doitqa.json'))
                self.assertEqual(marker['index_sha256'],mutated[-1])
                raise subprocess.TimeoutExpired('git',20)
            return result
        with patch.object(h,'git',interrupt),self.assertRaises(subprocess.TimeoutExpired):
            self.apply()
        self.assertFalse(self.receipts)
        self.assertEqual(self.apply(),[])
        self.assertNotEqual(h.sha(h.file_bytes(self.root/'.git/index')),mutated[-1])
        self.verify(self.root)

    def test_replay_after_partial_commit_and_fsck_timeout(self):
        import subprocess
        self.populate()
        git=h.git
        for command in ('commit-tree','fsck'):
            def interrupt(root,*args,**kwargs):
                result=git(root,*args,**kwargs)
                if root.name=='.doitqa-next' and args[0]==command:
                    raise subprocess.TimeoutExpired('git',20)
                return result
            with patch.object(h,'git',interrupt),self.assertRaises(subprocess.TimeoutExpired):
                self.apply()
            self.assertEqual(self.receipts,[])
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_incorrect_foreign_label(self):
        self.populate(archive=True)
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        label=source/'scope.json'
        h.put(label,h.encode(dict(root=str(self.root),binding='f'*64)),label.read_bytes())
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertFalse(self.receipts)

    def test_creating_server_copy_requires_matching_base(self):
        self.populate()
        manifest=self.root/'references/index'/self.project/(self.board+'.json')
        h.put(manifest,h.encode({self.item:dict(state='creating',base=dict(sha256=h.sha(b'gone')))}),manifest.read_bytes())
        for kind in ('base','server'):
            path=cache.path_for(self.root,'references/'+kind+'/'+self.project+'/'+self.board+'/'+self.item+'.md')
            h.put(path,b'gone' if kind=='base' else b'unrelated')
        with self.assertRaises(h.UnsafeWorkspace):
            self.apply()
        self.assertFalse(self.receipts)
        h.put(path,b'gone',b'unrelated')
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_resume_after_rotation(self):
        self.populate()
        with patch.object(p,'discard',side_effect=OSError),self.assertRaises(OSError):
            self.apply()
        self.key='b'*64
        self.assertEqual(self.apply(),[])
        self.verify(self.root)

    def test_pending_archive_after_empty_workspace_bootstrap_interrupted(self):
        import managed_device as device
        import shutil
        self.populate(archive=True)
        shutil.rmtree(self.root)
        with h.history(self.workspace,self.binding):
            pass
        self.id=str(uuid4())
        with patch.object(self,'verify_workspace',device.Device.verify_workspace.__get__(self)):
            self.assertEqual(self.apply(),[])
        source,=(self.home/'.doitqa-history-quarantine').iterdir()
        self.verify(source,True)

class ConcurrentPurgeTest(unittest.TestCase):
    def test_v2_hold_does_not_block_other_v1_purge(self):
        fixture=Purge()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.populate()
        with patch.object(Purge,'sync_revisions',lambda c:{(c.project,c.keep)},create=True):
            with self.assertRaises(h.UnsafeWorkspace):
                fixture.apply()
        fixture.verify(fixture.root)
