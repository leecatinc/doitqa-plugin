import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

import execution_draft as draft
import local_history as lh


class Checkout(TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace=Path(folder.name).resolve()
        self.root=self.workspace/'.doitqa'
        self.client=Mock(binding=lh.sha(b'account'))
        self.client.register.return_value=[]
        self.project,self.board,self.item,self.head=(str(uuid4()) for _ in range(4))
        self.raw=b'{"memo":"original"}'
        self.row=dict(binding=self.client.binding,project=self.project,board=self.board,id=self.item,
                      version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw),kind='run',
                      codec='json',ordinary_shared=True,editable=True,work_scope='run_memo',
                      local_copy_allowed=True,local_history_allowed=True,policy_revision='v1/true/true')
        self.client.execution_draft.return_value=self.row,self.raw

    def read(self,**kwargs):
        return draft.run(self.workspace,self.client,self.project,self.board,'run',self.item,self.head,**kwargs)

    def edit(self,data=b'{"memo":"edited"}'):
        return self.read(edit=data,base_sha=lh.sha(self.raw),policy=self.row['policy_revision'])

    def check_initial_unchanged_contention(self, desktop):
        from contextlib import ExitStack
        def request():
            if desktop:
                return self.read(edit=self.raw, desktop=True, desktop_policy=self.row['policy_revision'])
            return self.edit(self.raw)
        with ExitStack() as stack:
            def acquire_during_fetch(*args, **kwargs):
                stack.enter_context(lh.history(self.workspace, self.client.binding))
                return self.row, self.raw
            self.client.execution_draft.side_effect = acquire_during_fetch
            with self.assertRaises(lh.HistoryBusy):
                request()
        self.client.execution_draft.side_effect = None
        self.assertFalse(request()['checkpointed'])
        self.assertFalse(lh.head(self.root))

    def test_plugin_initial_unchanged_contention(self):
        self.check_initial_unchanged_contention(False)

    def test_desktop_initial_unchanged_contention(self):
        self.check_initial_unchanged_contention(True)

    def test_offline_regrant_invalidates_execution_memo(self):
        self.edit()
        self.assertTrue(lh.head(self.root))
        self.row['policy_revision']=str(uuid4())+'/true/true'
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.assertFalse(lh.head(self.root))
        self.assertEqual(self.read()['editable_fields'],{'memo':'original'})

    def test_three_way_preview_is_read_only(self):
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.assertFalse(self.root.exists())
        self.edit()
        previous=lh.head(self.root)
        for data,expected in [(self.raw,'local'),(b'{"memo":"edited"}','same_change'),
                              (b'{"memo":"remote"}','conflict')]:
            self.head=str(uuid4())
            row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(data))
            self.client.execution_draft.return_value=row,data
            preview=self.read(compare=True)
            self.assertEqual(preview['comparison'],{'memo':expected})
            self.assertEqual(preview['conflicted'],expected=='conflict')
            self.assertNotIn('editable_fields',preview)
            self.assertFalse(preview['saved_to_server'])
            self.assertFalse(preview['ai_auto_apply_allowed'])
            self.assertEqual(previous,lh.head(self.root))
        self.client.execution_draft.side_effect=[(row,data),(dict(row,local_history_allowed=False,temp_copy_ttl=3600,policy_revision='v1/true/false'),data)]
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.assertNotEqual(previous,lh.head(self.root))

    def test_result_compare_keeps_omitted_fields_and_detects_independent_changes(self):
        raw=b'{"verdict":"pass","note":"old"}'
        row=dict(self.row,kind='result',work_scope='result_correction',sha256=lh.sha(raw))
        self.client.execution_draft.return_value=row,raw
        def call(**args):
            return draft.run(self.workspace,self.client,self.project,self.board,'result',
                             self.item,self.head,**args)
        self.assertFalse(call(edit=b'{"note":"old"}',base_sha=row['sha256'],policy=row['policy_revision'])['checkpointed'])
        self.assertFalse(self.root.exists())
        call(edit=b'{"note":"mine"}',base_sha=row['sha256'],policy=row['policy_revision'])
        self.head=str(uuid4())
        data=b'{"verdict":"fail","note":"old"}'
        self.client.execution_draft.return_value=dict(row,version=self.head,edit_revision=self.head,
                                                       sha256=lh.sha(data)),data
        self.assertEqual(call(compare=True)['comparison'],dict(note='local',verdict='server'))

    def test_compare_rejects_staging_during_current_permission_check(self):
        self.edit()
        calls=[]
        def fetch(*args,**kwargs):
            if calls:
                lh.git(self.root,'read-tree','--empty')
            calls.append(True)
            return self.row,self.raw
        self.client.execution_draft.side_effect=fetch
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.assertEqual(len(calls),2)
        self.assertTrue(lh.git(self.root,'diff','--cached','--name-only'))

    def test_crash_between_base_and_edit_cannot_report_unchanged(self):
        from unittest.mock import patch
        self.edit()
        self.read(resolve='server',approve=lambda _: 'confirmed')
        self.head=str(uuid4())
        self.raw=b'{"memo":"new server"}'
        self.row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
        self.client.execution_draft.return_value=self.row,self.raw
        checkpoint=lh.checkpoint
        def stop(*args):
            if args[-1]=='edit':
                raise InterruptedError()
            return checkpoint(*args)
        with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
            self.edit()
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.edit()
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'5')

    def test_equivalent_edit_rechecks_head_before_unchanged(self):
        self.read(desktop=True,edit=b'{"memo":"edit"}')
        head=lh.head(self.root)
        base=lh.git(self.root,'rev-parse','HEAD^').strip().decode()
        changed=False
        def fetch(*args,**kwargs):
            nonlocal changed
            if not changed:
                lh.git(self.root,'update-ref','HEAD',base,head)
                changed=True
            return self.row,self.raw
        self.client.execution_draft.side_effect=fetch
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(desktop=True,edit=b'{"memo": "edit"}')
        self.assertTrue(changed)
        self.assertEqual(lh.head(self.root),base)

    def test_desktop_and_cli_json_spacing_preserves_first_blob(self):
        raw='{"memo":"변경 🐈"}'.encode()
        first=self.read(desktop=True,edit=raw)
        self.assertTrue(first['checkpointed'])
        head=lh.head(self.root)
        second=self.read(edit=json.dumps(json.loads(raw)).encode(),base_sha=self.row['sha256'],
                         policy=self.row['policy_revision'])
        self.assertFalse(second['checkpointed'])
        self.assertEqual(second['local_sha256'],lh.sha(raw))
        self.assertEqual(lh.head(self.root),head)
        self.assertTrue(self.read(desktop=True,edit='{"memo":"변경 🐈 "}'.encode())['checkpointed'])

    def test_repeated_transition_does_not_reuse_old_base_on_intent_retry(self):
        from unittest.mock import patch
        def server(text):
            self.head=str(uuid4())
            self.raw=lh.encode(dict(memo=text))
            self.row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
            self.client.execution_draft.return_value=self.row,self.raw
        for value in ('A','C'):
            server(value)
            self.edit()
            self.read(resolve='server',approve=lambda _: 'confirmed')
        server('A')
        with patch.object(lh,'checkpoint',side_effect=InterruptedError),self.assertRaises(InterruptedError):
            self.edit()
        self.assertTrue(self.edit()['checkpointed'])
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'8')
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})

    def test_crash_after_edit_retries_without_duplicate_pair(self):
        from unittest.mock import patch
        checkpoint=lh.checkpoint
        def stop(*args):
            value=checkpoint(*args)
            if args[-1]=='edit':
                raise InterruptedError()
            return value
        with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
            self.edit()
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
        first=self.item
        self.item=str(uuid4())
        self.client.execution_draft.return_value=dict(self.row,id=self.item),self.raw
        self.edit()
        self.item=first
        self.client.execution_draft.return_value=self.row,self.raw
        self.assertFalse(self.edit()['checkpointed'])
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'4')

    def test_invalid_and_noop_first_checkpoint_preserve_parent(self):
        import subprocess
        subprocess.run([lh.git_program(),'init','-q',str(self.workspace)],check=True)
        exclude=self.workspace/'.git/info/exclude'
        before=exclude.read_bytes()
        for desktop in (False,True):
            def save(raw):
                return self.read(edit=raw,desktop=True) if desktop else self.edit(raw)
            self.assertFalse(save(self.raw)['checkpointed'])
            with self.assertRaises(lh.UnsafeWorkspace):
                save(b'{"status":"unrelated"}')
            self.assertFalse(self.root.exists())
            self.assertEqual(before,exclude.read_bytes())

    def test_initial_refusal_leaves_no_workspace(self):
        from urllib.error import HTTPError
        for status in (403,404):
            self.client.execution_draft.side_effect=HTTPError('https://qa.invalid',status,'denied',{},None)
            with self.assertRaises(HTTPError):
                self.read()
            self.assertFalse(self.root.exists())
        self.client.execution_draft.side_effect=None
        del self.row['local_history_allowed']
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read()
        self.assertFalse(self.root.exists())

    def test_temporary_expiry_before_delivery(self):
        from unittest.mock import patch
        self.row.update(local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=2)
        for clock in ('monotonic','time'):
            with patch.object(draft,clock,side_effect=[11,13]),self.assertRaises(lh.UnsafeWorkspace):
                self.read()
        self.assertFalse(self.root.exists())
        with patch.object(draft,'monotonic',side_effect=[11,12]):
            result=self.read()
            self.assertNotIn('_temporary_deadline',result)
            self.assertEqual(result['editable_fields'],{'memo':'original'})

    def test_cli_drops_temporary_output_expiring_during_encoding(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        self.row.update(local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=2)
        argv=['execution_draft.py','--account',str(uuid4()),'--project',self.project,'--board',self.board,
              '--kind','run','--item',self.item,'--revision',self.head]
        output=io.StringIO()
        clock=Mock(return_value=11)
        dumps=json.dumps
        def encode(value,*args,**kwargs):
            if isinstance(value,dict) and 'editable_fields' in value:
                clock.return_value=13
            return dumps(value,*args,**kwargs)
        with patch.object(draft.sys,'argv',argv),patch.object(Path,'cwd',return_value=self.workspace), \
             patch.object(draft.managed_device,'Device',return_value=self.client),patch.object(draft.os,'umask'), \
             patch.object(draft,'monotonic',clock),patch.object(json,'dumps',encode),redirect_stdout(output):
            with self.assertRaises(lh.UnsafeWorkspace):
                draft.main()
            self.assertEqual(clock.return_value,13)
            self.assertEqual(output.getvalue(),'')
            clock.return_value=12
            draft.main()
        result=json.loads(output.getvalue())
        self.assertNotIn('_temporary_deadline',result)
        self.assertEqual(result['editable_fields'],{'memo':'original'})
        self.assertFalse(self.root.exists())

    def test_expired_downgrade_still_withdraws_cached_history(self):
        from unittest.mock import patch
        self.edit()
        self.row.update(local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=2)
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with patch.object(draft,'monotonic',side_effect=[11,14]),self.assertRaises(lh.UnsafeWorkspace):
                self.read()
            self.assertFalse(lh.head(self.root))
            self.assertFalse(any(p.is_file() for p in (self.root/'references').rglob('*')))

    def test_initial_temporary_read_never_initializes_git(self):
        self.row.update(local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=3600)
        self.assertFalse(self.read()['history_created'])
        with self.assertRaises(lh.UnsafeWorkspace):
            self.edit()
        self.assertFalse(self.root.exists())

    def test_no_git_checks_branch_and_index_before_and_after_request(self):
        from unittest.mock import patch
        self.edit()
        with patch.object(draft,'git_available',return_value=False):
            for name in ('HEAD','refs/heads/doitqa','packed-refs','index','refs/heads/other','refs/tags/tag','HEAD.lock','packed-refs.lock','config.lock'):
                path=self.root/'.git'/name
                old=lh.file_bytes(path)
                def change(*args,**kwargs):
                    lh.put(path,b'changed',old)
                    return self.row,self.raw
                self.client.execution_draft.side_effect=change
                with self.assertRaises(lh.UnsafeWorkspace):
                    self.read()
                self.client.execution_draft.side_effect=AssertionError
                with self.assertRaises(lh.UnsafeWorkspace):
                    self.read()
                if old is None:
                    path.unlink()
                else:
                    lh.put(path,old,b'changed')

    def test_no_git_adoption_survives_checkpoint_interruption(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.read(resolve='server',approve=lambda _:'chosen')
        checkpoint=lh.checkpoint
        for commit in (False,True):
            def stop(*args):
                if commit:
                    checkpoint(*args)
                raise InterruptedError()
            with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
                self.read(compare=True)
            with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
                result=self.read(compare=True)
                self.assertEqual(result['comparison'],{'memo':'unchanged'})
                self.assertEqual(result.get('git_sync_pending',False),not commit)
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'unchanged'})
        self.client.publish_execution.assert_not_called()

    def test_no_git_modified_decision_refused(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.read(resolve='server',approve=lambda _:'chosen')
            index=self.root/'references/draft-index'/self.project/(self.board+'.json')
            raw=index.read_bytes()
            records=json.loads(raw)
            records['run/'+self.item]['deferred']['sha256']=records['run/'+self.item]['work_sha256']
            lh.put(index,lh.encode(records),raw)
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(compare=True)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.client.publish_execution.assert_not_called()

    def test_no_git_normalized_commit_and_superseded_receipt(self):
        from unittest.mock import patch
        self.pending_execution()
        first=str(uuid4())
        raw=b'{ "memo": "edited" }'
        self.client.execution_draft.return_value=dict(self.row,version=first,edit_revision=first,
                                                      sha256=lh.sha(raw),receipt_status='current'),raw
        put=lh.put
        def stop(path,*args,**kwargs):
            if path.name==self.board+'.json':
                raise InterruptedError()
            return put(path,*args,**kwargs)
        with patch.object(lh,'put',stop),self.assertRaises(InterruptedError):
            self.read(resolve='verify')
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertTrue(self.read(resolve='verify')['git_sync_pending'])
            self.head=str(uuid4())
            current=b'{"memo":"next"}'
            row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(current))
            self.client.execution_draft.return_value=dict(row,receipt_status='superseded'),current
            self.assertEqual(self.read(resolve='verify')['status'],'superseded')
            self.client.execution_draft.return_value=row,current
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'conflict'})
        self.client.publish_execution.assert_called_once()

    def test_no_git_adopt_and_reconcile(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        head=lh.head(self.root)
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertEqual(self.read(resolve='hold')['status'],'held')
            answer=self.read(resolve='server',approve=lambda _:'keep remote')
            self.assertFalse(answer['saved_to_server'])
            self.assertTrue(answer['git_sync_pending'])
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'unchanged'})
        self.assertEqual(lh.head(self.root),head)
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'unchanged'})
        self.assertNotEqual(lh.head(self.root),head)
        self.client.publish_execution.assert_not_called()

    def test_no_git_choice_is_not_approval_for_later_manual_edit(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.read(resolve='server',approve=lambda _:'approved')
            old=index.read_bytes()
            self.assertEqual(self.read(resolve='hold')['status'],'held')
            manual=b'{"memo":"review again"}'
            review=Mock(return_value=None)
            self.assertEqual(self.read(resolve='manual',manual=manual,approve=review)['status'],'held')
            self.assertEqual(review.call_args.args[0]['selected'],{'memo':'review again'})
            self.assertEqual(review.call_args.args[0]['local'],{'memo':'original'})
            self.assertEqual(index.read_bytes(),old)
            self.client.publish_execution.assert_not_called()
            self.client.publish_execution.side_effect=TimeoutError()
            with self.assertRaises(TimeoutError):
                self.read(resolve='manual',manual=manual,approve=lambda _:'approved manual')
            self.assertEqual(self.client.publish_execution.call_args.args[1]['memo'],'review again')
            records=draft.managed_purge.draft_records(index.read_bytes())
            self.assertNotIn('deferred',records['run/'+self.item])
            self.assertIn('submission',records['run/'+self.item])

    def test_no_git_orphaned_choice_does_not_block_new_checkpoint(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        with patch.object(draft,'git_available',return_value=False):
            self.read(resolve='server',approve=lambda _:'confirmed')
            lh.put(lh.pending_rotation(self.root,self.client.binding),self.client.binding.encode())
        previous=self.item
        # Keep a second path while the old item is temporarily unavailable.
        self.item=str(uuid4())
        self.client.execution_draft.return_value=dict(self.row,id=self.item),self.raw
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            self.edit()
        self.item=previous
        self.client.execution_draft.return_value=self.row,self.raw
        self.assertTrue(self.edit(b'{"memo":"fresh"}')['checkpointed'])
        self.assertEqual(self.read(compare=True)['local_sha256'],lh.sha(b'{"memo":"fresh"}'))

    def test_no_git_equal_remote_then_newer_head_retains_original_conflict(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        first=self.head
        def change(data):
            self.head=str(uuid4())
            self.client.execution_draft.return_value=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(data)),data
        change(b'{"memo":"edited"}')
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.read(resolve='server',approve=lambda _:'accept')
            pending=index.read_bytes()
            self.assertTrue(self.read(compare=True)['git_sync_pending'])
            change(b'{"memo":"later"}')
            result=self.read(compare=True)
            self.assertEqual(result['base_revision'],first)
            self.assertEqual(result['comparison'],{'memo':'conflict'})
            self.assertEqual(index.read_bytes(),pending)
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'conflict'})
        self.assertEqual(index.read_bytes(),pending)
        self.client.publish_execution.assert_not_called()

    def test_no_git_stale_adoption_is_not_consent(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.read(resolve='server',approve=lambda _:'keep remote')
        head=lh.head(self.root)
        self.head=str(uuid4())
        server=b'{"memo":"later"}'
        self.client.execution_draft.return_value=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(server)),server
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        old=index.read_bytes()
        with patch.object(draft,'git_available',return_value=False):
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'conflict'})
            self.assertEqual(index.read_bytes(),old)
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'conflict'})
        self.assertEqual(index.read_bytes(),old)
        self.assertEqual(lh.head(self.root),head)
        self.client.publish_execution.assert_not_called()

    def test_no_git_manual_after_lost_response(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        new=str(uuid4())
        body=b'{"memo":"chosen"}'
        head=lh.head(self.root)
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.client.publish_execution.side_effect=TimeoutError()
            with self.assertRaises(TimeoutError):
                self.read(resolve='manual',manual=body,approve=lambda _:'confirmed')
            op=self.client.publish_execution.call_args.args[1]
            self.assertEqual(op['memo'],'chosen')
            self.client.execution_draft.return_value=dict(self.row,receipt_status='current',version=new,edit_revision=new,sha256=lh.sha(body)),body
            answer=self.read(resolve='verify')
            self.assertEqual(answer['operation_id'],op['operation_id'])
            self.assertTrue(answer['git_sync_pending'])
            self.assertTrue(answer['saved_to_server'])
            pending_head=self.head
            def fresh(*args,**kwargs):
                if kwargs.get('operation_id'):
                    return dict(self.row,receipt_status='current',version=new,edit_revision=new,sha256=lh.sha(body)),body
                if args[4]!=new:
                    raise draft.HTTPError('https://qa.invalid',404,'stale',{},None)
                return dict(self.row,version=new,edit_revision=new,sha256=lh.sha(body)),body
            self.client.execution_draft.side_effect=fresh
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(compare=True)
            self.head=new
            comparison=self.read(compare=True)
            self.assertEqual(comparison['comparison'],{'memo':'unchanged'})
            self.assertTrue(comparison['git_sync_pending'])
            self.head=pending_head
        self.assertEqual(lh.head(self.root),head)
        verified=self.read(resolve='verify')
        self.assertEqual(verified['status'],'verified')
        self.assertNotIn('git_sync_pending',verified)
        self.assertNotEqual(lh.head(self.root),head)
        self.client.publish_execution.assert_called_once()

    def test_no_git_denied_during_approval_clears_anchor(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        def decline(review):
            self.client.execution_draft.side_effect=draft.HTTPError('https://qa.invalid',403,'',{},None)
            return 'never sent'
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            with self.assertRaises(draft.HTTPError):
                self.read(resolve='local',approve=decline)
            self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
        self.client.publish_execution.assert_not_called()

    def test_no_git_compare_authorized_conflict_without_writes(self):
        from unittest.mock import patch
        self.edit()
        expected=self.read(compare=True)
        before={p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertEqual(self.read(compare=True),expected)
            self.head=str(uuid4())
            data=b'{"memo":"server"}'
            self.client.execution_draft.return_value=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(data)),data
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'conflict'})
            with self.assertRaises(lh.UnsafeWorkspace):
                self.edit()
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_no_git_compare_fails_closed_on_rotation_or_changed_object(self):
        from unittest.mock import patch
        self.edit()
        oid=lh.head(self.root)
        file=self.root/'.git/objects'/oid[:2]/oid[2:]
        data=file.read_bytes()
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            marker=lh.pending_rotation(self.root,self.client.binding)
            lh.put(marker,self.client.binding.encode())
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(compare=True)
            marker.unlink()
            n=[]
            def mutate(*args,**kwargs):
                if n:
                    lh.put(file,data+b'broken',data)
                n.append(True)
                return self.row,self.raw
            self.client.execution_draft.side_effect=mutate
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(compare=True)
            self.assertEqual(len(n),2)

    def test_no_git_reads_only_server_and_refuses_edit(self):
        from unittest.mock import patch
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertEqual(self.read()['editable_fields'],{'memo':'original'})
            with self.assertRaises(lh.UnsafeWorkspace):
                self.edit()
            self.assertFalse(self.root.exists())

    def test_no_git_withdrawal_marks_rotation_and_removes_anchor(self):
        from unittest.mock import patch
        self.edit()
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertEqual(self.read()['editable_fields'],{'memo':'original'})
            self.client.execution_draft.side_effect=lh.UnsafeWorkspace()
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read()
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
            marker=lh.pending_rotation(self.root,self.client.binding)
            self.assertTrue(marker.exists())
        self.client.execution_draft.side_effect=None
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            self.read()
            self.assertFalse(marker.exists())
            self.assertFalse(lh.head(self.root))

    def test_no_git_revoke_then_account_switch_then_new_edit_survives(self):
        from unittest.mock import patch
        self.edit()
        binding=self.client.binding
        with patch.object(draft,'git_available',return_value=False):
            self.client.execution_draft.side_effect=lh.UnsafeWorkspace()
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read()
        marker=lh.pending_rotation(self.root,binding)
        self.assertTrue(marker.exists())
        self.client.execution_draft.side_effect=None
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with lh.history(self.workspace,lh.sha(b'other'),switch=True):
                pass
            self.assertTrue(self.edit()['checkpointed'])
            self.assertFalse(marker.exists())
            saved=lh.head(self.root)
            self.assertTrue(saved)
            self.read()
            self.assertEqual(lh.head(self.root),saved)

    def test_missing_device_no_git_never_enrolls_or_changes_history(self):
        from unittest.mock import patch
        self.edit()
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        saved=index.read_bytes()
        self.client.verify_workspace.side_effect=lh.UnsafeWorkspace()
        self.client.execution_draft.reset_mock()
        with patch.object(draft,'git_available',return_value=False),self.assertRaises(lh.UnsafeWorkspace):
            self.read()
        self.client.verify_workspace.assert_called_once_with(self.root,existing_only=True)
        self.client.execution_draft.assert_not_called()
        self.assertFalse(any(self.root.glob('.device-*')))
        self.assertFalse(lh.pending_rotation(self.root,self.client.binding).exists())
        self.assertEqual(index.read_bytes(),saved)

    def test_no_git_temporary_downgrade_clears_objects_when_git_returns(self):
        from unittest.mock import patch
        self.edit()
        self.row.update(local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=3600)
        with patch.object(draft,'git_available',return_value=False):
            with patch.object(draft,'monotonic',side_effect=[11,3611]),self.assertRaises(lh.UnsafeWorkspace):
                self.read()
            self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
            self.assertFalse(self.read()['local_history_allowed'])
            with self.assertRaises(lh.UnsafeWorkspace):
                self.edit()
            self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            self.read()
            self.assertFalse(lh.pending_rotation(self.root,self.client.binding).exists())
            self.assertEqual(lh.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)'),b'')

    def test_refusal_after_first_blob_before_index_write(self):
        self.interrupt_before('update-index')

    def test_refusal_after_commit_before_head_update(self):
        self.interrupt_before('update-ref')

    def test_switch_after_blob_before_index_write(self):
        self.interrupt_before('update-index',switch=True)

    def test_switch_after_commit_before_head_update(self):
        self.interrupt_before('update-ref',switch=True)

    def interrupt_before(self,step,switch=False):
        from unittest.mock import patch
        from urllib.error import HTTPError
        git=lh.git
        def interrupt(root,action,*args,**kwargs):
            if action==step:
                raise InterruptedError()
            return git(root,action,*args,**kwargs)
        with patch.object(lh,'git',interrupt),self.assertRaises(InterruptedError):
            self.edit()
        self.assertFalse(lh.head(self.root))
        self.assertTrue(git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)'))
        if switch:
            old=git(self.root,'hash-object','--stdin',data=self.raw).strip()
            self.client.binding=lh.sha(b'next account')
            self.raw=b'{"memo":"other account"}'
            self.row=dict(self.row,binding=self.client.binding,sha256=lh.sha(self.raw))
            self.client.execution_draft.return_value=self.row,self.raw
            with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
                self.assertTrue(self.edit()['checkpointed'])
                self.assertNotIn(old,git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)'))
                self.assertEqual(len(list((Path(home)/'.doitqa-history-quarantine').iterdir())),1)
        else:
            self.refusal(HTTPError('https://qa.invalid',403,'denied',{},None))

    def test_removed_draft_attachment_does_not_block_clean_replacement(self):
        asset=str(uuid4())
        raw=lh.encode(dict(title='Title',body=None))
        row=dict(self.row,kind='task',work_scope='editor_body',edit_revision=7,
                 sha256=lh.sha(raw),attachment_refs=[dict(id=asset,sha256=lh.sha(b'asset'))])
        self.client.execution_draft.return_value=row,raw
        def save(body,title='Changed'):
            return draft.run(self.workspace,self.client,self.project,self.board,'task',
                             self.item,self.head,edit_revision=7,desktop=True,
                             edit=lh.encode(dict(title=title,body=body)))
        image=dict(type='doc',content=[dict(type='paragraph',content=[dict(type='image',attrs=dict(assetId=asset))])])
        self.assertTrue(save(image)['checkpointed'])
        row['attachment_refs']=[]
        with self.assertRaises(lh.UnsafeWorkspace):
            save(image)
        self.assertTrue(save(None)['checkpointed'])
        self.assertTrue(save(None,'Title')['checkpointed'])
        self.assertFalse(save(None,'Title')['checkpointed'])

    def test_list_number_equivalence_is_not_boolean_or_reordering(self):
        self.assertFalse(draft.same_fields({'a':[True]}, {'a':[1]}))
        self.assertFalse(draft.same_fields([1,2], [2,1]))
        self.assertFalse(draft.same_fields(1,1.1))
        self.assertFalse(draft.same_fields(10**16,1e16))
        raw=lh.encode(dict(title='Title',body=None))
        row=dict(self.row,kind='task',work_scope='editor_body',edit_revision=7,
                 sha256=lh.sha(raw),attachment_refs=[])
        self.client.execution_draft.return_value=row,raw
        def save(start):
            body=dict(type='doc',content=[dict(type='orderedList',attrs=dict(start=start),
                content=[dict(type='listItem',content=[dict(type='paragraph')])])])
            return draft.run(self.workspace,self.client,self.project,self.board,'task',
                             self.item,self.head,edit_revision=7,desktop=True,
                             edit=lh.encode(dict(title='Title',body=body)))
        first=save(1)
        self.assertTrue(first['checkpointed'])
        head=lh.head(self.root)
        again=save(1.0)
        self.assertFalse(again['checkpointed'])
        self.assertEqual(first['local_sha256'],again['local_sha256'])
        self.assertEqual(head,lh.head(self.root))
        self.assertTrue(save(2)['checkpointed'])

    def test_editor_checkpoints_keep_body_title_and_pinned_assets(self):
        import json
        asset=str(uuid4())
        refs=[dict(id=asset,sha256=lh.sha(b'asset'))]
        body=dict(type='doc',content=[dict(type='paragraph',content=[
            dict(type='text',text='원문 🐈'),dict(type='image',attrs=dict(assetId=asset.upper()))])])
        raw=lh.encode(dict(title='Title',body=body))
        for kind in ('task','document'):
            row=dict(self.row,kind=kind,work_scope='editor_body',edit_revision=7,
                     sha256=lh.sha(raw),attachment_refs=refs)
            self.client.execution_draft.return_value=row,raw
            def checkout(**fields):
                return draft.run(self.workspace,self.client,self.project,self.board,kind,
                                 self.item,self.head,edit_revision=7,**fields)
            self.assertEqual(checkout()['editable_fields']['body'],body)
            edit=json.dumps(dict(title='변경',body=body),ensure_ascii=False,indent=2).encode()
            data=dict(edit=edit,base_sha=lh.sha(raw),policy=row['policy_revision'])
            self.assertTrue(checkout(**data)['checkpointed'])
            self.assertFalse(checkout(**data)['checkpointed'])
            path=lh.work_path(kind,self.project,self.board,self.item,'json')
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD:'+path),edit)
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD^:'+path),raw)
            self.assertFalse((self.root/path).exists())
            before=lh.head(self.root)
            for node in [dict(type='text',text=''),dict(type='mention'),
                         dict(type='text',text='a',marks=[dict(type='bold')]*2),
                         dict(type='text',text='a',marks=[dict(type='link',attrs=dict(href='https://exa mple.org'))]),
                         dict(type='text',text='a',marks=[dict(type='link',attrs=dict(href='https://a%3Ab.example/'))]),
                         dict(type='text',text='a',marks=[dict(type='link',attrs=dict(href='https://[::1%3A2]/'))]),
                         dict(type='text',text='a',marks=[dict(type='link',attrs=dict(href=r'https://exa mple.org\@valid.org'))]),
                         dict(type='text',text='a',marks=[dict(type='link',attrs=dict(href='file:///tmp'))])]:
                invalid=dict(type='doc',content=[dict(type='paragraph',content=[node])])
                with self.assertRaises(lh.UnsafeWorkspace):
                    checkout(**dict(data,edit=lh.encode(dict(title='X',body=invalid))))
                self.assertEqual(before,lh.head(self.root))
            for bad in (lh.encode(dict(title='X',body=body,status='done')),
                        edit.replace(asset.upper().encode(),str(uuid4()).encode()),
                        b'{"title":"X","body":{"type":"doc","content":[{"type":"invalid"}]}}',
                        b'{"title":"X","title":"Y","body":null}'):
                with self.assertRaises(lh.UnsafeWorkspace):
                    checkout(**dict(data,edit=bad))
            self.assertEqual(lh.head(self.root),before)

    def test_reverting_to_original_updates_head_once(self):
        self.edit()
        self.assertTrue(self.edit(self.raw)['checkpointed'])
        self.assertFalse(self.edit(self.raw)['checkpointed'])
        path=lh.work_path('run',self.project,self.board,self.item,'json')
        self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD:'+path),self.raw)
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'3')

    def test_markdown_attachment_destinations(self):
        asset=str(uuid4())
        for text in ['[x](ASSET:'+asset.upper()+')','![x](/api/files/'+asset+')',
                     '[x][A]\n\n[a]: <asset:'+asset+'>']:
            lh.markdown_pins(text,{asset})
            with self.assertRaises(lh.UnsafeWorkspace):
                lh.markdown_pins(text,set())
            if '\n\n' in text:
                # An inline code span cannot cross a paragraph boundary.
                with self.assertRaises(lh.UnsafeWorkspace):
                    lh.markdown_pins('`'+text+'`',set())
            else:
                lh.markdown_pins('`'+text+'`',set())
            lh.markdown_pins('~~~md\n'+text+'\n~~~',set())
        for target in ('file:///tmp','asset:'+asset):
            with self.assertRaises(lh.UnsafeWorkspace):
                lh.markdown_pins('[x][a]\n\n[a]:\n  '+target,set())
            for prefix in ('[x][a]\n\n[a]:\n    ','[x][a]\n\n[a]:\n\t',
                           '[x][a b]\n\n[a\nb]: ', '```a```\n[x][a]\n\n[a]: '):
                with self.assertRaises(lh.UnsafeWorkspace):
                    lh.markdown_pins(prefix+target,set())
            for pattern in ('\\`[x]({})`', '- one\n    - [x]({})', '```example```\n[x]({})'):
                with self.assertRaises(lh.UnsafeWorkspace):
                    lh.markdown_pins(pattern.format(target),set())
            for example in ('[x](\t{})','[x][a]\n\n[a]:\t{}','~~~\n~~~\t\n[x]({})',
                            '[x][a]\n\n[a]: {} "a\nb"'):
                with self.assertRaises(lh.UnsafeWorkspace):
                    lh.markdown_pins(example.format(target),set())
            with self.assertRaises(lh.UnsafeWorkspace):
                lh.markdown_pins('| A | B |\n|---|---|\n| `x | [x]('+target+')` |',set())
            with self.assertRaises(lh.UnsafeWorkspace):
                lh.markdown_pins('| A\u2028A | B |\n|---|---|\n| `x | [x]('+target+')` |',set())
            for prefix in ('intro\n|A|B|\n|---|---|\n|`x|',
                           '|A|B|\n|---|---|\n|`x\\\\|',
                           '\u00a0|A|B|\n|---|---|---|\n|`x|',
                           '|A|B|\u2028\n|---|---|---|\n|`x|'):
                with self.assertRaises(lh.UnsafeWorkspace):
                    lh.markdown_pins(prefix+'[x]('+target+')`|',set())
        lh.markdown_pins('| A | B |\n|---|---|\n| `[x](file:///tmp)` | text |',set())
        lh.markdown_pins('asset:'+asset,set())
        with self.assertRaises(lh.UnsafeWorkspace):
            lh.markdown_pins('[x](file:///tmp)',set())

    def test_scenario_case_request_roundtrip(self):
        ids=[str(uuid4()),str(uuid4())]
        for kind,scope,number,original,edited,invalid in [
            ('scenario','scenario_structure',None,dict(case_ids=ids),
             dict(case_ids=ids[::-1]),dict(case_ids=ids[:1])),
            ('case','case_markdown',0,dict(body_markdown='원문\r\n'),
             dict(body_markdown='편집\r\n다음 줄\r\n'),dict(body_markdown='[x](asset:'+ids[0]+')')),
            ('case','case_body',1,dict(body=None),dict(body=dict(type='doc')),dict(body_markdown='x')),
            ('request','request_body',2,dict(body=None),dict(body=dict(type='doc')),dict(body=None,status='complete'))]:
            self.head=str(uuid4())
            self.item=str(uuid4())
            def encode(fields):
                return lh.encode(dict(title='제목',**fields))
            raw=encode(original)
            row=dict(self.row,id=self.item,kind=kind,version=self.head,edit_revision=self.head if number is None else number,
                     work_scope=scope,attachment_refs=[],sha256=lh.sha(raw))
            self.client.execution_draft.return_value=row,raw
            def save(fields):
                return draft.run(self.workspace,self.client,self.project,self.board,kind,self.item,self.head,
                                 edit_revision=number,edit=encode(fields),base_sha=row['sha256'],policy=row['policy_revision'])
            self.assertTrue(save(edited)['checkpointed'])
            self.assertFalse(save(edited)['checkpointed'])
            path=lh.work_path(kind,self.project,self.board,self.item,'json')
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD:'+path),encode(edited))
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD^:'+path),raw)
            old=lh.head(self.root)
            with self.assertRaises(lh.UnsafeWorkspace):
                save(invalid)
            self.assertEqual(old,lh.head(self.root))
            if scope=='case_markdown':
                for target in ('file:///tmp','asset:'+ids[0]):
                    with self.assertRaises(lh.UnsafeWorkspace):
                        save(dict(body_markdown='[x][a]\n\n[a]:\n  '+target))
                    with self.assertRaises(lh.UnsafeWorkspace):
                        save(dict(body_markdown='> [x][a]\n>\n> [a]:\n>   '+target))
                    with self.assertRaises(lh.UnsafeWorkspace):
                        save(dict(body_markdown='> ~~~\n\n> [x][a]\n>\n> [a]:\n>   '+target))
                    for example in ('- item\n\n    [x]({})','- > ~~~\n  > ~~~\n  > [x]({})',
                                    '\\``a` [x]({}) `b`'):
                        with self.assertRaises(lh.UnsafeWorkspace):
                            save(dict(body_markdown=example.format(target)))
                    self.assertEqual(old,lh.head(self.root))

    def test_first_edit_and_retry(self):
        result=self.read()
        self.assertEqual(result['editable_fields'],{'memo':'original'})
        self.assertFalse(result['saved_to_server'])
        self.assertEqual(lh.head(self.root),'')
        self.assertFalse(self.edit(self.raw)['checkpointed'])
        self.assertTrue(self.edit()['checkpointed'])
        self.assertFalse(self.edit()['checkpointed'])
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'2')
        path=lh.work_path('run',self.project,self.board,self.item,'json')
        self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD^:'+path),self.raw)
        self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD:'+path),b'{"memo":"edited"}')
        self.assertFalse((self.root/path).exists())

    def test_recheck_refuses_changed_permission_before_edit(self):
        self.read()
        self.client.execution_draft.reset_mock()
        self.client.execution_draft.side_effect=[(self.row,self.raw),lh.UnsafeWorkspace()]
        with self.assertRaises(lh.UnsafeWorkspace):
            self.edit()
        self.assertEqual(lh.head(self.root),'')
        self.assertEqual(self.client.execution_draft.call_count,2)
        self.assertFalse((self.root/'references').exists())
        objects=lh.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)')
        self.assertEqual(objects,b'')

    def test_server_adoption_interrupted_before_and_after_commit(self):
        from unittest.mock import patch
        self.edit()
        self.head=str(uuid4())
        self.raw=b'{"memo":"remote"}'
        self.row.update(version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
        self.client.execution_draft.return_value=self.row,self.raw
        checkpoint=lh.checkpoint
        for committed in (False,True):
            def stop(*args):
                if committed:
                    checkpoint(*args)
                raise InterruptedError()
            with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
                self.read(resolve='server',approve=lambda _: 'confirmed')
            preview=self.read(compare=True)
            self.assertEqual(preview['comparison'],{'memo':'unchanged' if committed else 'conflict'})
        self.assertEqual(preview['base_revision'],self.head)
        self.assertEqual(preview['base_sha256'],lh.sha(self.raw))
        self.assertTrue(self.edit()['checkpointed'])

    def test_interrupted_reedit_then_server_change(self):
        from unittest.mock import patch
        self.edit()
        first=self.head
        checkpoint=lh.checkpoint
        newer=b'{"memo":"third"}'
        def stop(*args):
            checkpoint(*args)
            raise InterruptedError()
        with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
            self.edit(newer)
        self.head=str(uuid4())
        self.raw=b'{"memo":"fourth"}'
        self.row.update(version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
        self.client.execution_draft.return_value=self.row,self.raw
        preview=self.read(compare=True)
        self.assertEqual(preview['base_revision'],first)
        self.assertEqual(preview['local_sha256'],lh.sha(newer))
        self.assertTrue(preview['conflicted'])
        self.assertTrue(self.edit()['review_required'])

    def test_interrupted_reedit_before_git_keeps_previous_draft(self):
        from unittest.mock import patch
        self.edit()
        with patch.object(lh,'checkpoint',side_effect=InterruptedError),self.assertRaises(InterruptedError):
            self.edit(b'{"memo":"third"}')
        self.assertEqual(self.read(compare=True)['local_sha256'],lh.sha(b'{"memo":"edited"}'))

    def test_server_advances_after_unstarted_new_base(self):
        from unittest.mock import patch
        self.edit()
        self.read(resolve='server',approve=lambda _: 'confirmed')
        def change(value):
            self.head=str(uuid4())
            self.raw=lh.encode(dict(memo=value))
            self.row.update(version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
            self.client.execution_draft.return_value=self.row,self.raw
        change('second')
        with patch.object(lh,'checkpoint',side_effect=InterruptedError),self.assertRaises(InterruptedError):
            self.edit()
        change('third')
        self.assertTrue(self.edit()['checkpointed'])
        self.assertEqual(self.read(compare=True)['base_revision'],self.head)

    def test_interrupted_edit_preserves_conflict_after_server_changes(self):
        from unittest.mock import patch
        checkpoint=lh.checkpoint
        def stop(*args):
            value=checkpoint(*args)
            if args[-1]=='edit':
                raise InterruptedError()
            return value
        with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
            self.edit()
        first=self.head
        self.head=str(uuid4())
        self.raw=b'{"memo":"server"}'
        self.row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
        self.client.execution_draft.return_value=self.row,self.raw
        self.assertEqual(self.read(compare=True)['base_revision'],first)
        self.assertTrue(self.read(compare=True)['conflicted'])
        self.assertTrue(self.edit()['review_required'])

    def test_second_server_head_has_its_own_base_and_retry(self):
        self.edit()
        first=self.head
        before=lh.head(self.root)
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        anchor=index.read_bytes()
        self.head=str(uuid4())
        self.raw=b'{"memo":"changed on server"}'
        self.row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(self.raw))
        self.client.execution_draft.return_value=self.row,self.raw
        for edit in (self.raw,b'{"memo":"another edit"}',b'{"memo":"edited"}'):
            answer=self.edit(edit)
            self.assertTrue(answer['review_required'])
            self.assertFalse(answer['checkpointed'])
            self.assertEqual(lh.head(self.root),before)
            self.assertEqual(index.read_bytes(),anchor)
            preview=self.read(compare=True)
            self.assertEqual(preview['base_revision'],first)
            self.assertEqual(preview['comparison'],{'memo':'conflict'})
        self.read(resolve='server',approve=lambda _: 'confirmed')
        self.edit()
        self.assertFalse(self.edit()['checkpointed'])
        self.assertEqual(lh.git(self.root,'rev-list','--count','HEAD').strip(),b'4')
        path=lh.work_path('run',self.project,self.board,self.item,'json')
        self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD^:'+path),self.raw)

    def test_refusal_removes_existing_active_git_objects(self):
        from urllib.error import HTTPError
        self.edit()
        self.refusal(HTTPError('https://qa.invalid',403,'denied',{},None))

    def test_board_denial_on_unknown_sibling(self):
        from urllib.error import HTTPError
        self.edit()
        self.item=str(uuid4())
        self.refusal(HTTPError('https://qa.invalid',404,'denied',{},None))

    def test_revocation_preserves_authorized_sibling(self):
        from unittest.mock import patch
        self.edit(b'{"memo":"withdrawn"}')
        first = self.board
        self.board = str(uuid4())
        self.row = dict(self.row,board=self.board)
        self.client.execution_draft.return_value = self.row,self.raw
        self.edit(b'{"memo":"keep"}')
        second = self.board
        retained = lh.work_path('run',self.project,second,self.item,'json')
        revoked = lh.work_path('run',self.project,first,self.item,'json')
        def fetch(project,board,*args,**kwargs):
            if board==first:
                raise lh.UnsafeWorkspace('denied')
            return self.row,self.raw
        self.client.execution_draft.side_effect = fetch
        self.board = first
        with tempfile.TemporaryDirectory() as home, patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read()
            self.assertFalse(lh.git(self.root,'ls-tree','HEAD','--',revoked))
            self.assertFalse((self.root/'references/draft-index'/self.project/(first+'.json')).exists())
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD:'+retained),b'{"memo":"keep"}')
            self.assertEqual(lh.git(self.root,'cat-file','blob','HEAD^:'+retained),self.raw)
            self.board = second
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
            self.assertFalse(self.edit(b'{"memo":"keep"}')['checkpointed'])

    def test_denied_git_item_with_interrupted_sibling(self):
        from http.client import IncompleteRead
        from unittest.mock import patch
        self.edit()
        first=self.item
        self.item=str(uuid4())
        self.row=dict(self.row,id=self.item)
        self.client.execution_draft.return_value=self.row,self.raw
        self.edit()
        self.item=first
        denied=draft.HTTPError('https://qa.invalid',403,'',{},None)
        self.client.execution_draft.side_effect=[denied,IncompleteRead(b'')]
        with tempfile.TemporaryDirectory() as home, patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(draft.HTTPError):
                self.read()
            self.assertFalse(lh.head(self.root))
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_sibling_committed_before_index_then_server_changes(self):
        self.same_board_recovery('advanced')

    def test_orphaned_prepared_index_cannot_compare_but_can_start_over(self):
        self.edit()
        first=self.item
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        raw=index.read_bytes()
        records=json.loads(raw)
        self.item=str(uuid4())
        self.client.execution_draft.return_value=dict(self.row,id=self.item),self.raw
        records['run/'+self.item]=dict(records['run/'+first],pending=True,prepared=1)
        lh.put(index,lh.encode(records),raw)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(compare=True)
        self.assertTrue(self.edit(b'{"memo":"fresh"}')['checkpointed'])
        self.assertEqual(self.read(compare=True)['local_sha256'],lh.sha(b'{"memo":"fresh"}'))
        self.item=first
        self.client.execution_draft.return_value=self.row,self.raw
        self.assertEqual(self.read(compare=True)['local_sha256'],lh.sha(b'{"memo":"edited"}'))

    def test_no_git_withdrawal_preserves_prepared_and_edited_siblings(self):
        from unittest.mock import patch
        self.edit()
        first=self.item
        second,third=str(uuid4()),str(uuid4())
        def select(item):
            self.item=item
            self.client.execution_draft.return_value=dict(self.row,id=item),self.raw
        select(second)
        checkpoint=lh.checkpoint
        def stop(*args):
            if args[-1]=='edit':
                raise InterruptedError()
            return checkpoint(*args)
        with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
            self.edit()
        select(third)
        self.edit()
        def fetch(project,board,kind,item,*args,**kwargs):
            if item==first:
                raise lh.UnsafeWorkspace('denied')
            return dict(self.row,id=item),self.raw
        self.client.execution_draft.side_effect=fetch
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            select(first)
            with patch.object(draft,'git_available',return_value=False),self.assertRaises(lh.UnsafeWorkspace):
                self.read()
            select(third)
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
            select(second)
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(compare=True)
            index=self.root/'references/draft-index'/self.project/(self.board+'.json')
            self.assertNotIn('run/'+second,json.loads(index.read_bytes()))
            self.assertTrue(self.edit()['checkpointed'])
            self.assertEqual(self.read(compare=True)['comparison'],{'memo':'local'})
            self.assertFalse(lh.git(self.root,'ls-tree','HEAD','--',lh.work_path('run',self.project,self.board,first,'json')))

    def test_sibling_with_committed_edit_before_index_survives_isolation(self):
        self.same_board_recovery('edit')

    def test_same_board_sibling_survives_isolation_recovery(self):
        self.same_board_recovery('promotion')

    def test_same_board_sibling_when_git_returns(self):
        self.same_board_recovery('offline')

    def test_same_board_sibling_interrupted_before_publication(self):
        self.same_board_recovery('preparing')

    def test_same_board_sibling_on_transient_failure(self):
        self.same_board_recovery('transient')

    def test_same_board_incomplete_response(self):
        from http.client import IncompleteRead
        self.same_board_recovery('transient',IncompleteRead(b''))

    def test_same_board_service_unavailable(self):
        self.same_board_recovery('transient',draft.HTTPError('https://qa.invalid',503,'',{},None))

    def test_same_board_sibling_forbidden(self):
        self.same_board_recovery('transient',draft.HTTPError('https://qa.invalid',403,'',{},None))

    def same_board_recovery(self,phase,error=None):
        from unittest.mock import patch
        self.edit(b'{"memo":"first"}')
        first = self.item
        self.item = str(uuid4())
        self.row = dict(self.row,id=self.item)
        self.client.execution_draft.return_value = self.row,self.raw
        if phase in ('edit','advanced'):
            checkpoint=lh.checkpoint
            def stop(*args):
                result=checkpoint(*args)
                if args[-1]=='edit':
                    raise InterruptedError()
                return result
            with patch.object(lh,'checkpoint',side_effect=stop),self.assertRaises(InterruptedError):
                self.edit(b'{"memo":"second"}')
        else:
            self.edit(b'{"memo":"second"}')
        root = self.root
        index = root/'references/draft-index'/self.project/(self.board+'.json')
        second = self.item
        self.item = first
        transient = [True] if phase=="transient" else []
        newer=str(uuid4())
        changed=b'{"memo":"server changed"}'
        def fetch(project,board,kind,item,*args,**kwargs):
            if item==first:
                raise lh.UnsafeWorkspace('denied')
            if phase=='advanced':
                if args[0]!=newer and not kwargs.get('operation_id'):
                    raise draft.HTTPError('https://qa.invalid',409,'',{},None)
                current=dict(self.row,version=newer,edit_revision=newer,sha256=lh.sha(changed))
                if kwargs.get('operation_id'):
                    current['receipt_status']='base_changed'
                return current,changed
            if transient:
                transient.pop()
                raise error or TimeoutError()
            return self.row,self.raw
        self.client.execution_draft.side_effect = fetch
        with tempfile.TemporaryDirectory() as home, patch.object(Path,'home',return_value=Path(home)):
            marker = root/'.git/doitqa.json'
            old = marker.read_bytes()
            lh.put(marker,lh.encode(dict(json.loads(old),unpublished=True)),old)
            original = lh.finish_isolation
            def interrupt(workspace):
                if (workspace/'.doitqa-isolate.json').exists():
                    raise InterruptedError()
                return original(workspace)
            if phase=='preparing':
                put = lh.put
                def fail(path,data,*args):
                    if path.name=='.doitqa-isolate.json' and not json.loads(data).get('preparing'):
                        raise InterruptedError()
                    return put(path,data,*args)
                with patch.object(lh,'put',side_effect=fail),self.assertRaises(InterruptedError):
                    self.read()
            elif phase in ('offline','transient'):
                with patch.object(draft,'git_available',return_value=False),self.assertRaises(lh.UnsafeWorkspace):
                    self.read()
            else:
                with patch.object(lh,'finish_isolation',side_effect=interrupt),self.assertRaises(InterruptedError):
                    self.read()
            if phase=='transient':
                if getattr(error,'code',None)==403:
                    self.assertFalse(index.exists())
                    return
                self.assertEqual(set(json.loads(index.read_bytes())),{'run/'+second})
            self.item = second
            if phase=='advanced':
                self.head=newer
            preview=self.read(compare=True)
            self.assertEqual(preview['comparison'],{'memo':'conflict' if phase=='advanced' else 'local'})
            self.assertEqual(preview['base_sha256'],lh.sha(self.raw))
            self.assertEqual(preview['local_sha256'],lh.sha(b'{"memo":"second"}'))
            self.assertFalse(lh.git(root,'ls-tree','HEAD','--',lh.work_path('run',self.project,self.board,first,'json')))
            self.assertEqual(set(json.loads(index.read_bytes())),{'run/'+second})
            self.assertFalse((root/'.doitqa-isolate.json').exists())
            self.assertFalse(any((Path(home)/'.doitqa-history-quarantine').glob('*/.git')))

    def test_second_board_refusal_cleans_index_even_after_history_rotation(self):
        self.edit()
        first=self.board
        self.board=str(uuid4())
        self.row=dict(self.row,board=self.board)
        self.client.execution_draft.return_value=self.row,self.raw
        self.edit()
        second=self.board
        self.board=first
        self.refusal(lh.UnsafeWorkspace())
        self.assertTrue((self.root/'references/draft-index'/self.project/(second+'.json')).exists())
        self.board=second
        self.item=str(uuid4())
        self.refusal(lh.UnsafeWorkspace())

    def test_unknown_project_denied_does_not_create_directories(self):
        self.edit()
        self.project=str(uuid4())
        self.client.execution_draft.side_effect=lh.UnsafeWorkspace()
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read()
        self.assertFalse((self.root/'references/draft-index'/self.project).exists())
        self.assertTrue(lh.head(self.root))

    def test_temporary_read_withdraws_prior_history_and_cannot_checkpoint(self):
        from unittest.mock import patch
        self.edit()
        row=dict(self.row,local_history_allowed=False,policy_revision='v1/true/false',temp_copy_ttl=3600)
        self.client.execution_draft.return_value=row,self.raw
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            result=self.read()
            self.assertEqual(result['editable_fields'],{'memo':'original'})
            self.assertFalse(result['local_history_allowed'])
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(edit=b'{"memo":"new"}',base_sha=row['sha256'],policy=row['policy_revision'])
            with self.assertRaises(lh.UnsafeWorkspace):
                lh.execution_draft(row,self.raw)
            self.assertFalse(lh.head(self.root))
            self.assertFalse(any(p.is_file() for p in (self.root/'references').rglob('*')))
            self.assertEqual(lh.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)'),b'')

    def test_missing_policy_on_uncached_sibling(self):
        self.edit()
        self.item=str(uuid4())
        sibling=dict(self.row,id=self.item)
        del sibling['local_history_allowed']
        self.client.execution_draft.return_value=sibling,self.raw
        self.refusal(lh.UnsafeWorkspace(),returned=True)

    def test_wrong_binding_recheck_withdraws(self):
        self.edit()
        self.client.execution_draft.return_value=dict(self.row,binding=lh.sha(b'other')),self.raw
        self.refusal(lh.UnsafeWorkspace(),returned=True)

    def test_invalid_policy_on_existing_item(self):
        self.edit()
        self.refusal(lh.UnsafeWorkspace())

    def refusal(self,error,returned=False):
        if not returned:
            self.client.execution_draft.side_effect=error
        with tempfile.TemporaryDirectory() as home:
            from unittest.mock import patch
            with patch.object(Path,'home',return_value=Path(home)),self.assertRaises(type(error)):
                self.read()
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
            self.assertEqual(lh.head(self.root),'')
            self.assertEqual(lh.git(self.root,'cat-file','--batch-all-objects','--batch-check=%(objectname)'),b'')

    def test_no_checkpoint_for_invalid_inputs(self):
        with self.assertRaises(lh.UnsafeWorkspace):
            self.edit(b'{"memo":"edit","actor":"someone"}')
        for base,policy in [(lh.sha(self.raw),'stale'),('bad','v1/true/true')]:
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(edit=b'{"memo":"new"}',base_sha=base,policy=policy)
        self.assertFalse(self.root.exists())

    def test_execution_resolution_hold_server(self):
        self.edit()
        self.assertEqual(self.read(resolve='hold')['status'],'held')
        self.assertFalse(self.read(resolve='server',approve=lambda _:'server')['saved_to_server'])
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'unchanged'})
        self.client.publish_execution.assert_not_called()

    def test_execution_resolution_recheck_before_publish(self):
        self.edit()
        def change(_):
            self.client.execution_draft.return_value=dict(self.row,sha256=lh.sha(b'{"memo":"new"}')),b'{"memo":"new"}'
            return 'reason'
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='local',approve=change)
        self.client.publish_execution.assert_not_called()

    def test_local_reason_bound_to_receipt_without_storing_plaintext(self):
        self.edit()
        self.client.journal_key.return_value=b'test'
        for invalid in (' ', 'a'+chr(0)+'b','가'*467):
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(resolve='local',approve=lambda _:invalid)
        self.client.publish_execution.assert_not_called()
        reason='재현 조건 확인 🐈'
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.read(resolve='local',approve=lambda _:reason)
        sent=self.client.publish_execution.call_args.args[1]
        self.assertEqual(sent['local_reason'],reason)
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        data=json.loads(index.read_bytes())
        self.assertEqual(data['run/'+self.item]['submission']['reason'],lh.sha(reason.encode()))
        self.assertNotIn(reason,str(data))

    def test_execution_resolution_verify_after_disconnect(self):
        self.edit()
        self.client.journal_key.return_value=b'test'
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.read(resolve='local',approve=lambda _:'reason')
        submission=self.client.publish_execution.call_args.args[1]
        self.assertEqual(submission['memo'],'edited')
        self.assertEqual(submission['version_base']['head'],self.head)
        self.client.execution_draft.side_effect=lambda *a,**kw:(dict(self.row,receipt_status='unconfirmed') if kw.get('operation_id') else self.row,self.raw)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='local',approve=lambda _:'different')
        self.client.execution_draft.side_effect=None
        new=str(uuid4())
        raw=b'{"memo":"unrelated"}'
        self.client.execution_draft.return_value=dict(self.row,version=new,edit_revision=new,sha256=lh.sha(raw),receipt_status='current'),raw
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='verify')
        raw=b'{"memo":"edited"}'
        self.client.execution_draft.return_value=dict(self.row,version=new,edit_revision=new,sha256=lh.sha(raw),receipt_status='current'),raw
        verified=self.read(resolve='verify')
        self.assertEqual(verified['operation_id'],submission['operation_id'])
        self.assertEqual(verified['revision'],new)
        self.head=new
        self.assertEqual(self.read(compare=True)['comparison'],{'memo':'unchanged'})
        self.client.publish_execution.assert_called_once()

    def pending_execution(self):
        self.edit()
        self.client.journal_key.return_value=b'test'
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.read(resolve='local',approve=lambda _:'reason')

    def test_no_git_pending_review_tick_keeps_order(self):
        from unittest.mock import patch
        self.pending_execution()
        operation=self.client.publish_execution.call_args.args[1]['operation_id']
        self.client.execution_draft.side_effect=lambda *a,**kw:(dict(self.row,receipt_status='unconfirmed') if kw.get('operation_id') else self.row,self.raw)
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.assertEqual(self.read(compare=True)['comparison'],dict(memo='local'))
            self.client.publish_execution.assert_called_once()
            with self.assertRaises(TimeoutError):
                self.read(resolve='local',approve=lambda _:'reason')
            self.assertEqual(self.client.publish_execution.call_args.args[1]['operation_id'],operation)
            self.assertEqual(self.client.publish_execution.call_count,2)

    def test_regrant_blocks_unconfirmed_receipt(self):
        self.pending_execution()
        self.client.execution_draft.return_value=(dict(self.row,receipt_status='unconfirmed',
            policy_revision=str(uuid4())+'/true/true'),self.raw)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='verify')
        self.assertFalse(lh.head(self.root))
        self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_regrant_during_approval_rotates_and_refuses_repeated_edit(self):
        self.edit()
        self.client.journal_key.return_value=b'test'
        def change(_):
            self.client.execution_draft.return_value=(dict(self.row,policy_revision=str(uuid4())+'/true/true'),self.raw)
            return 'ok'
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='local',approve=change)
        self.client.publish_execution.assert_not_called()
        self.assertFalse(lh.head(self.root))
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(desktop=True,desktop_policy='v1/true/true',edit=b'{"memo":"stale"}')

    def test_no_git_regrant_during_local_approval(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        def change(_):
            self.client.execution_draft.return_value=(dict(self.row,policy_revision=str(uuid4())+'/true/true'),self.raw)
            return 'ok'
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(resolve='local',approve=change)
        self.client.publish_execution.assert_not_called()
        self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
        self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())

    def server_selection_policy_loss(self):
        def approve(_):
            # Recheck succeeds, but the final server selection loses its epoch.
            self.client.execution_draft.side_effect=[(self.row,self.raw),
                (dict(self.row,policy_revision=str(uuid4())+'/true/true'),self.raw)]
            return 'server'
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='server',approve=approve)
        self.client.publish_execution.assert_not_called()
        self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_server_selection_policy_loss(self):
        self.edit()
        self.server_selection_policy_loss()
        self.assertFalse(lh.head(self.root))

    def test_no_git_server_selection_policy_loss(self):
        from unittest.mock import patch
        self.edit()
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            self.server_selection_policy_loss()
        self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())

    def test_no_git_regrant_blocks_unconfirmed_receipt(self):
        from unittest.mock import patch
        self.pending_execution()
        self.client.execution_draft.return_value=(dict(self.row,receipt_status='unconfirmed',
            policy_revision=str(uuid4())+'/true/true'),self.raw)
        with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(resolve='verify')
        self.assertTrue(lh.pending_rotation(self.root,self.client.binding).exists())
        self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())
        self.client.publish_execution.assert_called_once()

    def test_execution_receipt_revocation_rotates_history(self):
        from unittest.mock import patch
        self.pending_execution()
        self.client.execution_draft.side_effect=draft.HTTPError('https://qa.invalid',403,'',{},None)
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(draft.HTTPError):
                self.read(resolve='verify')
            self.assertEqual(lh.head(self.root),'')
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_execution_verify_policy_hold(self):
        from unittest.mock import patch
        self.pending_execution()
        self.client.authorize.side_effect=lh.UnsafeWorkspace('hold')
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(lh.UnsafeWorkspace):
                self.read(resolve='verify')
            self.assertEqual(lh.head(self.root),'')
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_execution_verify_never_publishes_after_recovery(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        self.edit()
        session=draft.session
        @contextmanager
        def recovered(*args):
            with session(*args) as (root,state,_):
                yield root,state,True
        with patch.object(draft,'session',recovered),self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='verify',approve=lambda _:'reason')
        self.client.publish_execution.assert_not_called()

    def test_execution_superseded_allows_new_comparison(self):
        self.pending_execution()
        new=str(uuid4())
        raw=b'{"memo":"later"}'
        row=dict(self.row,version=new,edit_revision=new,sha256=lh.sha(raw))
        self.client.execution_draft.return_value=dict(row,receipt_status='superseded'),raw
        self.assertEqual(self.read(resolve='verify')['status'],'superseded')
        self.head=new
        self.client.execution_draft.return_value=row,raw
        self.assertEqual(self.read(compare=True)['comparison'],dict(memo='conflict'))
        self.client.publish_execution.assert_called_once()

    def test_first_execution_receipt_revocation(self):
        from unittest.mock import patch
        self.edit()
        self.client.journal_key.return_value=b'test'
        def revoke(*_):
            self.client.execution_draft.side_effect=draft.HTTPError('https://qa.invalid',403,'',{},None)
        self.client.publish_execution.side_effect=revoke
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(draft.HTTPError):
                self.read(resolve='local',approve=lambda _:'reason')
            self.assertEqual(lh.head(self.root),'')
            self.assertFalse((self.root/'references/draft-index'/self.project/(self.board+'.json')).exists())

    def test_execution_delayed_commit_conflict(self):
        self.test_execution_delayed_commit_before_projection(409)

    def test_execution_delayed_commit_before_projection(self,status=404):
        self.pending_execution()
        new=str(uuid4())
        raw=b'{"memo":"edited"}'
        self.client.execution_draft.side_effect=[
            (dict(self.row,receipt_status='unconfirmed'),self.raw),
            draft.HTTPError('https://qa.invalid',status,'',{},None),
            (dict(self.row,version=new,edit_revision=new,sha256=lh.sha(raw),receipt_status='current'),raw)]
        verified=self.read(resolve='local',approve=lambda _:'reason')
        self.assertEqual(verified['revision'],new)
        self.assertEqual(verified['status'],'verified')
        self.client.publish_execution.assert_called_once()

    def test_pending_run_survives_sibling_withdrawal(self):
        self.receipt_rotation('run',self.raw,b'{"memo":"edited"}','run_memo')

    def test_pending_result_survives_sibling_withdrawal(self):
        self.receipt_rotation('result',b'{"verdict":"pass","note":"old"}',
                              b'{"verdict":"pass","note":"mine"}','result_correction')

    def test_partial_result_interrupted_accept_then_sibling_withdrawal(self):
        self.receipt_rotation('result',b'{"verdict":"pass","note":"old"}',
                              b'{"verdict":"pass","note":"mine"}','result_correction',True)

    def receipt_rotation(self,kind,base,work,scope,partial=False):
        from unittest.mock import patch
        self.edit()
        item=str(uuid4())
        row=dict(self.row,id=item,kind=kind,work_scope=scope,sha256=lh.sha(base))
        self.client.execution_draft.return_value=row,base
        def call(**args):
            return draft.run(self.workspace,self.client,self.project,self.board,kind,item,self.head,**args)
        call(edit=b'{"note":"mine"}' if partial else work,base_sha=row['sha256'],policy=row['policy_revision'])
        self.client.journal_key.return_value=b'test'
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=lambda _:'reason')
        new=str(uuid4())
        def read(project,board,category,requested,revision,**kwargs):
            if requested==self.item:
                raise draft.HTTPError('https://qa.invalid',403,'',{},None)
            if not kwargs.get('operation_id'):
                raise draft.HTTPError('https://qa.invalid',409,'',{},None)
            return dict(row,version=new,edit_revision=new,sha256=lh.sha(work),receipt_status='current'),work
        self.client.execution_draft.side_effect=read
        if partial:
            put=lh.put
            def interrupt(path,*args,**kwargs):
                if path.name==self.board+'.json':
                    raise InterruptedError()
                return put(path,*args,**kwargs)
            with patch.object(lh,'put',interrupt),self.assertRaises(InterruptedError):
                call(resolve='verify')
            with patch.object(draft,'git_available',return_value=False),patch.object(lh,'git',side_effect=AssertionError):
                self.assertTrue(call(resolve='verify')['git_sync_pending'])
        with tempfile.TemporaryDirectory() as home,patch.object(Path,'home',return_value=Path(home)):
            with self.assertRaises(draft.HTTPError):
                self.read()
            self.assertEqual(call(resolve='verify')['status'],'verified')
            self.client.publish_execution.assert_called_once()

    def test_editor_removed_asset_refused_before_submission(self):
        asset=str(uuid4())
        body=dict(type='doc',content=[dict(type='paragraph',content=[
            dict(type='image',attrs=dict(assetId=asset))])])
        raw=lh.encode(dict(title='Title',body=body))
        row=dict(self.row,kind='task',work_scope='editor_body',edit_revision=7,
                 sha256=lh.sha(raw),attachment_refs=[dict(id=asset,sha256=lh.sha(b'asset'))])
        self.client.execution_draft.return_value=row,raw
        def call(**kwargs):
            return draft.run(self.workspace,self.client,self.project,self.board,'task',
                             self.item,self.head,edit_revision=7,**kwargs)
        def save(value):
            call(edit=lh.encode(value),base_sha=lh.sha(raw),policy=row['policy_revision'])
        save(dict(title='Edited',body=None))
        with self.assertRaises(lh.UnsafeWorkspace):
            call(resolve='local',approve=lambda _:'edit')
        self.client.publish_execution.assert_not_called()
        save(dict(title='  Edited  ',body=body))
        seen=[]
        call(resolve='local',approve=lambda review:seen.append(review['selected']['title']))
        self.assertEqual(seen,['Edited'])

    def test_editor_aborted_order_can_be_edited(self):
        self.test_editor_definite_refusal_and_superseded_number(409)

    def test_editor_definite_refusal_and_superseded_number(self,status=422):
        raw=lh.encode(dict(title='Initial',body=None))
        row=dict(self.row,kind='document',work_scope='editor_body',edit_revision=7,
                 sha256=lh.sha(raw),attachment_refs=[])
        self.client.execution_draft.return_value=row,raw
        self.client.journal_key.return_value=b'test'
        def call(**kwargs):
            return draft.run(self.workspace,self.client,self.project,self.board,'document',
                             self.item,self.head,edit_revision=7,**kwargs)
        def save(title):
            call(edit=lh.encode(dict(title=title,body=None)),base_sha=lh.sha(raw),policy=row['policy_revision'])
        save('First')
        def reject(*args):
            self.client.execution_draft.return_value=dict(row,receipt_status='unconfirmed'),raw
            from io import BytesIO
            raise draft.HTTPError('https://qa.invalid',status,'',{},BytesIO(b'{"error":"repo_operation_aborted"}'))
        self.client.publish_execution.side_effect=reject
        with self.assertRaises(draft.HTTPError):
            call(resolve='local',approve=lambda _: 'reason')
        self.client.execution_draft.return_value=row,raw
        save('Second')
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=lambda _: 'reason')
        new=str(uuid4())
        self.client.execution_draft.return_value=dict(row,version=new,edit_revision=9,receipt_status='superseded'),raw
        result=call(resolve='verify')
        self.assertEqual((result['revision'],result['edit_revision']),(new,9))

    def test_superseded_checkpoint_after_attachment_removed(self):
        from unittest.mock import patch
        asset=str(uuid4())
        body=dict(type='doc',content=[dict(type='paragraph',content=[
            dict(type='image',attrs=dict(assetId=asset))])])
        raw=lh.encode(dict(title='Initial',body=body))
        row=dict(self.row,kind='document',work_scope='editor_body',edit_revision=7,
                 sha256=lh.sha(raw),attachment_refs=[dict(id=asset,sha256=lh.sha(b'asset'))])
        self.client.execution_draft.return_value=row,raw
        self.client.journal_key.return_value=b'test'
        def call(**kwargs):
            return draft.run(self.workspace,self.client,self.project,self.board,'document',
                             self.item,self.head,edit_revision=7,**kwargs)
        edit=dict(title='Mine',body=body)
        call(edit=json.dumps(edit,indent=2).encode(),base_sha=lh.sha(raw),policy=row['policy_revision'])
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=lambda _: 'reason')
        current=lh.encode(edit)
        self.client.execution_draft.return_value=dict(row,version=str(uuid4()),edit_revision=8,
            receipt_status='current',sha256=lh.sha(current)),current
        put=lh.put
        def interrupt(path,*args,**kwargs):
            if path.name==self.board+'.json':
                raise InterruptedError()
            return put(path,*args,**kwargs)
        with patch.object(lh,'put',interrupt),self.assertRaises(InterruptedError):
            call(resolve='verify')
        later=lh.encode(dict(title='Next',body=None))
        self.client.execution_draft.return_value=dict(row,version=str(uuid4()),edit_revision=9,
            receipt_status='superseded',attachment_refs=[],sha256=lh.sha(later)),later
        result=call(resolve='verify')
        self.assertEqual(result['status'],'superseded')
        self.assertNotIn(asset,str(result))
        index=self.root/'references/draft-index'/self.project/(self.board+'.json')
        self.assertNotIn('submission',json.loads(index.read_bytes())['document/'+self.item])
        self.client.publish_execution.assert_called_once()

    def test_editor_multibyte_request_wire(self):
        import managed_device as device
        from unittest.mock import patch,MagicMock
        body=dict(type='doc',content=[dict(type='paragraph',content=[dict(type='text',text='é'*100000)]) for _ in range(29)])
        client=device.Device.__new__(device.Device)
        client.account,client.id=str(uuid4()),str(uuid4())
        client.origin='https://qa.invalid'
        client.key='fixture'
        client.transport=MagicMock()
        response=client.transport.open.return_value.__enter__.return_value
        response.status=200
        response.url=client.origin+'/api/managed-copies'
        response.read.return_value=lh.encode(dict(account=client.account,device_id=client.id))
        with patch.object(device,'origin',return_value=client.origin),patch.object(device.connect,'access_token',return_value='fixture'):
            client._response(dict(action='publish_editor',body=body))
        wire=client.transport.open.call_args.args[0].data
        self.assertLess(len(wire),6000000)
        self.assertEqual(json.loads(wire)['body'],body)

    def test_markdown_pin_change_blocked_before_approval(self):
        asset=str(uuid4())
        link='[a](asset:'+asset+')'
        raw=lh.encode(dict(title='Case',body_markdown=link))
        row=dict(self.row,kind='case',work_scope='case_markdown',edit_revision=0,
                 sha256=lh.sha(raw),attachment_refs=[dict(id=asset,sha256=lh.sha(b'abc'))])
        self.client.execution_draft.return_value=row,raw
        self.client.journal_key.return_value=b'test'
        approve=Mock(return_value='reason')
        def call(**kwargs):
            return draft.run(self.workspace,self.client,self.project,self.board,'case',self.item,self.head,
                             edit_revision=0,**kwargs)
        def edit(text):
            call(edit=lh.encode(dict(title='Case',body_markdown=text)),
                 base_sha=row['sha256'],policy=row['policy_revision'])
        for text in ('removed','!'+link):
            edit(text)
            with self.assertRaises(lh.UnsafeWorkspace):
                call(resolve='local',approve=approve)
        approve.assert_not_called()
        self.client.publish_execution.assert_not_called()
        edit(link+' revised')
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=approve)
        approve.assert_called_once()
        self.client.publish_execution.assert_called_once()

    def test_approved_structure_edits_retry_without_resubmitting(self):
        ids=[str(uuid4()),str(uuid4())]
        self.client.journal_key.return_value=b'test'
        for kind,scope,number,original,edited in [
            ('scenario','scenario_structure',None,dict(case_ids=ids),dict(case_ids=ids[::-1])),
            ('case','case_markdown',0,dict(body_markdown='A\r\n'),dict(body_markdown='B\r\n')),
            ('case','case_body',1,dict(body=None),dict(body=dict(type='doc'))),
            ('request','request_body',2,dict(body=None),dict(body=dict(type='doc')))]:
            self.item=str(uuid4())
            raw=lh.encode(dict(title='이전',**original))
            selected=dict(title='이후',**edited)
            work=lh.encode(selected)
            row=dict(self.row,id=self.item,kind=kind,work_scope=scope,attachment_refs=[],
                     edit_revision=self.head if number is None else number,sha256=lh.sha(raw))
            self.client.execution_draft.return_value=row,raw
            def call(**kwargs):
                return draft.run(self.workspace,self.client,self.project,self.board,kind,self.item,self.head,
                                 edit_revision=number,**kwargs)
            call(edit=work,base_sha=row['sha256'],policy=row['policy_revision'])
            self.client.publish_execution.reset_mock()
            self.client.publish_execution.side_effect=TimeoutError()
            with self.assertRaises(TimeoutError):
                call(resolve='merged',approve=lambda _:'reason')
            payload=self.client.publish_execution.call_args.args[1]
            self.assertEqual(payload['selected'],selected)
            self.assertEqual(payload['local_reason'],'reason')
            self.assertEqual(payload['source']['edit_revision'],number)
            new=str(uuid4())
            self.client.execution_draft.return_value=dict(row,version=new,sha256=lh.sha(work),
                edit_revision=new if number is None else number+1,receipt_status='current'),work
            self.assertEqual(call(resolve='verify')['status'],'verified')
            self.client.publish_execution.assert_called_once()

    def test_after_crash_normalized_work_can_compare_against_newer_head(self):
        from unittest.mock import patch
        self.pending_execution()
        first=str(uuid4())
        raw=b'{ "memo": "edited" }'
        self.client.execution_draft.return_value=dict(self.row,version=first,edit_revision=first,
                                                      sha256=lh.sha(raw),receipt_status='current'),raw
        put=lh.put
        def stop(path,*args,**kwargs):
            if path.name==self.board+'.json':
                raise InterruptedError()
            return put(path,*args,**kwargs)
        with patch.object(lh,'put',stop),self.assertRaises(InterruptedError):
            self.read(resolve='verify')
        self.head=str(uuid4())
        current=b'{"memo":"next"}'
        row=dict(self.row,version=self.head,edit_revision=self.head,sha256=lh.sha(current))
        self.client.execution_draft.return_value=dict(row,receipt_status='superseded'),current
        self.assertEqual(self.read(resolve='verify')['status'],'superseded')
        self.client.execution_draft.return_value=row,current
        self.assertEqual(self.read(compare=True)['comparison'],dict(memo='conflict'))
        self.client.publish_execution.assert_called_once()

    def test_rejected_submission_allows_new_approval(self):
        self.pending_execution()
        self.client.execution_draft.return_value=dict(self.row,receipt_status='rejected'),self.raw
        first=self.client.publish_execution.call_args.args[1]['operation_id']
        self.assertEqual(self.read(resolve='verify')['status'],'rejected')
        self.client.execution_draft.return_value=self.row,self.raw
        self.edit(b'{"memo":"smaller"}')
        with self.assertRaises(TimeoutError):
            self.read(resolve='local',approve=lambda _:'renewed')
        self.assertNotEqual(first,self.client.publish_execution.call_args.args[1]['operation_id'])

    def test_manual_merge_shows_all_three_versions_and_rechecks(self):
        self.edit()
        self.head=str(uuid4())
        raw=b'{"memo":"next"}'
        self.client.execution_draft.return_value=dict(self.row,version=self.head,
            edit_revision=self.head,sha256=lh.sha(raw)),raw
        reviewed=[]
        merged=b'{"memo":"edited + next"}'
        self.read(resolve='manual',manual=merged,approve=reviewed.append)
        self.assertEqual([reviewed[0][k]['memo'] for k in ['base','local','server','selected']],
                         ['original','edited','next','edited + next'])
        self.client.publish_execution.assert_not_called()
        with self.assertRaises(lh.UnsafeWorkspace):
            self.read(resolve='manual',manual=b'{"memo":"invalid","actor":"changed"}',approve=lambda _:'ok')
        self.client.journal_key.return_value=b'test'
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.read(resolve='manual',manual=merged,approve=lambda _:'combine')
        self.assertEqual(self.client.publish_execution.call_args.args[1]['memo'],'edited + next')

    def test_capacity_refusal_after_lost_reply_releases_only_confirmed_order(self):
        from io import BytesIO
        number=0
        raw=lh.encode(dict(title='Initial',body_markdown='A\r\n'))
        row=dict(self.row,kind='case',work_scope='case_markdown',edit_revision=number,
                 sha256=lh.sha(raw),attachment_refs=[])
        self.client.execution_draft.return_value=row,raw
        self.client.journal_key.return_value=b'test'
        def call(**kwargs):
            return draft.run(self.workspace,self.client,self.project,self.board,'case',self.item,
                             self.head,edit_revision=number,**kwargs)
        def edit(text):
            call(edit=lh.encode(dict(title=text,body_markdown='A\r\n')),
                 policy=row['policy_revision'],base_sha=row['sha256'])
        edit('Edit')
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=lambda _:'approved')
        initial=self.client.publish_execution.call_args.args[1]['operation_id']
        def project(*args,**kwargs):
            if kwargs.get('operation_id'):
                return dict(row,receipt_status='unconfirmed'),raw
            return row,raw
        self.client.execution_draft.side_effect=project
        for code in ('unknown','storage_full'):
            self.client.publish_execution.side_effect=draft.HTTPError(
                'https://qa.invalid',413,'',{},BytesIO(lh.encode(dict(error=code))))
            with self.assertRaises(draft.HTTPError):
                call(resolve='local',approve=lambda _:'approved')
            self.assertEqual(self.client.publish_execution.call_args.args[1]['operation_id'],initial)
            if code=='unknown':
                with self.assertRaises(lh.UnsafeWorkspace):
                    edit('Replacement')
        edit('Replacement')
        self.client.publish_execution.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            call(resolve='local',approve=lambda _:'second')
        self.assertNotEqual(self.client.publish_execution.call_args.args[1]['operation_id'],initial)
