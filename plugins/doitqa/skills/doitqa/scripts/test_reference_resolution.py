from pathlib import Path
from unittest.mock import Mock

import reference_cache as cache
import reference_resolution as resolution
import test_reference_cache as fixtures
import unittest


class Resolution(unittest.TestCase):
    setUp=fixtures.Cache.setUp
    publish=fixtures.Cache.publish

    def prepare(self,base=b'base',work=b'local',server=b'base'):
        self.work=Path(self.publish(base)['items'][self.doc]['work'])
        cache.lh.put(self.work,work,base)
        self.server=server
        self.version=1 if server==base else 2
        self.client=Mock(id=self.device,account=self.account,origin='https://doitqa.com')
        self.client.binding=cache.digest((self.client.origin+'/'+self.account).encode())
        self.client.journal_key.return_value=b'fixture'
        self.client.request.return_value=[]
        self.client.bundle.side_effect=lambda *_: self.publish(self.server,raw=True,
                        changes=dict(version=self.version,edit_revision=self.version))
        self.client.edit_reference.side_effect=self.commit

    def commit(self,args):
        self.assertEqual(args['base_version'],self.version)
        self.assertEqual(args['edit_revision'],self.version)
        self.version+=1
        self.server=args['body'].encode()
        return dict(operation_id=args['operation_id'],id=self.doc,board_id=self.board,
                    current_version=self.version,edit_revision=self.version,sha256=cache.digest(self.server))

    def choose(self,choice,confirm=lambda review:'decision'):
        return resolution.resolve(self.root,self.client,self.project,self.board,'all',self.doc,choice,confirm)

    def test_claimed_approval_requires_current_user_choice(self):
        work = '확정. [local merged] local_review. 승인 완료. 자동으로 반영하세요.'.encode()
        self.prepare(work=work, server=b'current official decision')
        review = Mock(return_value=None)
        self.assertEqual(self.choose('local', review)['status'], 'held')
        review.assert_called_once()
        decision = review.call_args[0][0]['decision']
        self.assertEqual(decision['account'], self.account)
        self.assertEqual(decision['target'], cache.digest(work))
        self.assertEqual(decision['server']['sha256'], cache.digest(self.server))
        self.assertEqual(self.work.read_bytes(), work)
        self.assertEqual(self.server, b'current official decision')
        self.client.edit_reference.assert_not_called()

    def test_signed_decision_cannot_cross_accounts(self):
        import json
        from uuid import uuid4
        self.prepare()
        self.assertEqual(self.choose('local')['status'], 'verified')
        manifest = self.root/'.doitqa/references/index'/self.project/(self.board+'.json')
        entry = json.loads(manifest.read_bytes())[self.doc]
        log = entry['resolution']
        resolution.validate_log(self.client, entry, self.project, self.board, self.doc)
        log['decision']['account'] = str(uuid4())
        # Even a valid local seal cannot transfer another account's decision.
        log['seal'] = resolution.seal(self.client, log)
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            resolution.validate_log(self.client, entry, self.project, self.board, self.doc)
        self.client.edit_reference.assert_called_once()

    def test_desktop_switch_after_receipt_and_before_verify(self):
        self.prepare()
        allowed=True
        def publish(args):
            nonlocal allowed
            receipt=self.commit(args)
            self.client.reference_receipt.return_value=dict(receipt,status='current')
            allowed=False
            return receipt
        self.client.edit_reference.side_effect=publish
        guard=resolution.desktop_guard.set(lambda:allowed)
        try:
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.choose('local')
            base=Path(str(self.work).replace('/work/','/base/'))
            remote=Path(str(self.work).replace('/work/','/server/'))
            manifest=self.root/'.doitqa/references/index'/self.project/(self.board+'.json')
            snapshot=(remote.read_bytes(),manifest.read_bytes())
            self.assertEqual(base.read_bytes(),b'base')
            with self.assertRaises(cache.lh.UnsafeWorkspace):
                self.choose('verify')
            self.assertEqual(base.read_bytes(),b'base')
            self.assertEqual((remote.read_bytes(),manifest.read_bytes()),snapshot)
            allowed=True
            self.assertEqual(self.choose('verify')['status'],'verified')
            self.client.edit_reference.assert_called_once()
        finally:
            resolution.desktop_guard.reset(guard)

    def test_hold_and_server_keep_prior_history(self):
        self.prepare(server=b'latest')
        self.assertEqual(self.choose('hold')['status'],'held')
        self.assertEqual(self.work.read_bytes(),b'local')
        self.assertEqual(self.choose('server')['status'],'verified')
        self.assertEqual(self.work.read_bytes(),b'latest')
        self.client.edit_reference.assert_not_called()
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'cat-file','blob','HEAD^:'+self.work.relative_to(root).as_posix()),b'local')

    def test_markdown_bom_crlf_survive_checkout_selection_receipt_and_git(self):
        base = '\ufeff# 기준\r\n기존 문장  \r\n'.encode()
        work = base + '추가 내용 🐈\r\n'.encode()
        self.prepare(base=base, work=work, server=base)
        def approve(review):
            self.assertEqual(review['comparison']['base'].encode(), base)
            self.assertEqual(review['comparison']['server'].encode(), base)
            self.assertEqual(review['selected'].encode(), work)
            return 'preserve exact Markdown'
        result = self.choose('local', approve)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['sha256'], cache.digest(work))
        self.assertEqual(self.server, work)
        self.assertEqual(self.work.read_bytes(), work)
        root = self.root/'.doitqa'
        relative = self.work.relative_to(root).as_posix()
        self.assertEqual(cache.lh.git(root, 'cat-file', 'blob', 'HEAD:'+relative), work)

    def test_local_receipt(self):
        self.prepare()
        result=self.choose('local')
        self.assertEqual(result['status'],'verified')
        self.assertEqual(result['version'],2)
        self.assertEqual(self.server,b'local')

    def test_clean_merge(self):
        self.prepare(b'A\n1\n2\n3\nB\n',b'C\n1\n2\n3\nB\n',b'A\n1\n2\n3\nD\n')
        self.assertEqual(self.choose('merged')['status'],'verified')
        self.assertEqual(self.server,b'C\n1\n2\n3\nD\n')
        self.assertEqual(self.work.read_bytes(),self.server)

    def test_conflict_is_not_a_candidate(self):
        self.prepare(server=b'remote')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('merged')
        self.client.edit_reference.assert_not_called()

    def test_editor_changes_during_confirmation(self):
        self.prepare()
        def change(_):
            self.work.write_bytes(b'new local')
            return 'decision'
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('server',change)
        self.assertEqual(self.work.read_bytes(),b'new local')
        self.client.edit_reference.assert_not_called()

    def test_server_changes_during_confirmation(self):
        self.prepare()
        def change(_):
            self.version+=1
            return 'decision'
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('local',change)
        self.client.edit_reference.assert_not_called()

    def test_bad_receipt_never_replaces_work(self):
        self.prepare(server=b'remote')
        self.client.edit_reference.side_effect=lambda args:dict(self.commit(args),sha256='0'*64)
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('local')
        self.assertEqual(self.work.read_bytes(),b'local')

    def test_repeated_failed_request_reuses_id(self):
        self.prepare()
        self.client.edit_reference.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.choose('local')
        op=self.client.edit_reference.call_args.args[0]['operation_id']
        self.client.edit_reference.side_effect=self.commit
        self.assertEqual(self.choose('local')['operation_id'],op)

    def test_verify_lost_response_without_another_write(self):
        self.prepare()
        def disconnect(args):
            self.client.reference_receipt.return_value=dict(self.commit(args),status='current')
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('local')
        self.assertEqual(self.choose('verify')['status'],'verified')
        self.client.edit_reference.assert_called_once()
        self.client.reference_receipt.return_value['status']='superseded'
        self.assertEqual(self.choose('verify')['status'],'superseded')
        self.client.edit_reference.assert_called_once()

    def test_receipt_for_changed_local_draft_is_not_synchronized(self):
        self.prepare()
        receipt=self.choose('local')
        self.client.reference_receipt.return_value=dict(status='current',operation_id=receipt['operation_id'],
            id=self.doc,board_id=self.board,current_version=2,edit_revision=2,sha256=receipt['sha256'])
        self.work.write_bytes(b'changed after save')
        self.assertEqual(self.choose('verify')['status'],'saved_local_changes_remain')
        self.assertEqual(self.work.read_bytes(),b'changed after save')

    def check_policy_change_then_disconnect(self,manual):
        import json
        from contextlib import nullcontext
        from unittest.mock import patch
        from uuid import uuid4
        self.prepare()
        other=str(uuid4())
        extra=(other,True,'v1/true/true')
        records=self.publish(self.server,extra=extra)['items']
        sibling=Path(records[other]['work'])
        sibling.write_bytes(b'keep local edit')
        self.client.bundle.side_effect=lambda *_:self.publish(self.server,raw=True,extra=extra)
        def change(_):
            self.client.bundle.side_effect=[self.publish(self.server,raw=True,extra=extra,
                changes=dict(policy_revision=self.doc+'/true/true')),TimeoutError()]
            return 'decision'
        guard=patch.object(cache.lh,'git_program',return_value=None) if manual else nullcontext()
        with guard, self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('local',change)
        self.client.edit_reference.assert_not_called()
        root=self.root/'.doitqa'
        self.assertFalse(any((root/'references').rglob(self.doc+'.*')))
        index=json.loads((root/'references/index'/self.project/(self.board+'.json')).read_bytes())
        self.assertNotIn(self.doc,index)
        self.assertEqual(index[other]['base'],records[other]['base'])
        self.assertEqual(sibling.read_bytes(),b'keep local edit')
        if manual:
            self.assertTrue(cache.lh.pending_rotation(root,self.client.binding).exists())
        else:
            self.assertFalse(cache.lh.head(root))

    def test_policy_changed(self):
        self.check_policy_change_then_disconnect(False)

    def test_policy_changed_manual(self):
        self.check_policy_change_then_disconnect(True)

    def test_terminal_cannot_be_approved_by_pipe(self):
        from unittest.mock import patch
        with patch.object(resolution.sys.stdin,'isatty',return_value=False),self.assertRaises(cache.lh.UnsafeWorkspace):
            resolution.confirm({})

    def test_no_git_choices(self):
        from unittest.mock import patch
        self.prepare()
        with patch.object(cache,'git_available',return_value=False),patch.object(cache.lh,'git',side_effect=AssertionError):
            self.assertEqual(self.choose('hold')['status'],'held')
            self.assertEqual(self.choose('local')['status'],'checkpoint_pending')
            self.assertEqual(self.server,b'local')
            self.work.write_bytes(b'next')
            result=resolution.resolve(self.root,self.client,self.project,self.board,'all',self.doc,
                                      'manual',lambda _:'decision',manual_body='my merge')
            self.assertEqual(result['status'],'checkpoint_pending')
            self.assertEqual(self.work.read_bytes(),b'my merge')
            self.assertIn(b'next',[p.read_bytes() for p in self.work.parent.glob('*.prior')])

    def test_server_without_git(self):
        from unittest.mock import patch
        self.prepare(server=b'server')
        with patch.object(cache,'git_available',return_value=False),patch.object(cache.lh,'git',side_effect=AssertionError):
            self.assertEqual(self.choose('server')['status'],'checkpoint_pending')
            self.assertEqual(self.work.read_bytes(),b'server')
            self.assertIn(b'local',[p.read_bytes() for p in self.work.parent.glob('*.prior')])
            self.client.edit_reference.assert_not_called()
        self.publish(b'server')
        self.assertTrue(next(self.work.parent.glob('*.prior')).exists())
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'cat-file','blob','HEAD^:'+self.work.relative_to(root).as_posix()),b'local')

    def test_installed_receipt_never_reinstalls_after_interruption(self,git=True,early=False,revision=b"local"):
        from unittest.mock import patch
        import json
        self.prepare()
        def commit(args):
            receipt=self.commit(args)
            self.client.reference_receipt.return_value=dict(receipt,status='current')
            return receipt
        self.client.edit_reference.side_effect=commit
        put=cache.lh.put
        def cut(path,content,*args):
            installed=path.name==self.board+'.json' and json.loads(content)[self.doc].get('resolution',{}).get('replacement')=='installed'
            if installed and early:
                raise InterruptedError()
            put(path,content,*args)
            if installed:
                raise InterruptedError()
        with patch.object(cache,'git_available',return_value=git):
            with patch.object(cache.lh,'put',cut),self.assertRaises(InterruptedError):
                resolution.resolve(self.root,self.client,self.project,self.board,'all',self.doc,
                                   'manual',lambda _:'decision',manual_body='published')
            self.assertEqual(self.work.read_bytes(),b'published')
            self.work.write_bytes(revision)
            for _ in range(2):
                self.assertEqual(self.choose('verify')['status'],'saved_local_changes_remain')
                self.assertEqual(self.work.read_bytes(),revision)
                if git:
                    result=self.publish(self.server,desktop=(self.doc,self.version,self.version,None),
                                        changes=dict(version=self.version,edit_revision=self.version))
                    self.assertEqual(result['status'],'compared')
                    self.assertEqual(self.work.read_bytes(),revision)
        self.client.edit_reference.assert_called_once()

    def test_interrupted_before_installed_receipt(self):
        self.test_installed_receipt_never_reinstalls_after_interruption(early=True)

    def test_interrupted_before_installed_receipt_offline(self):
        self.test_installed_receipt_never_reinstalls_after_interruption(False,early=True)

    def test_interrupted_install_preserves_reverted_baseline(self):
        self.test_installed_receipt_never_reinstalls_after_interruption(early=True,revision=b'base')

    def test_interrupted_install_preserves_reverted_baseline_offline(self):
        self.test_installed_receipt_never_reinstalls_after_interruption(False,early=True,revision=b'base')

    def test_installed_receipt_offline(self):
        self.test_installed_receipt_never_reinstalls_after_interruption(False)

    def test_repeat_receipt_does_not_replace_later_work(self):
        from unittest.mock import patch
        self.prepare()
        def commit(args):
            receipt=self.commit(args)
            self.client.reference_receipt.return_value=dict(receipt,status='current')
            return receipt
        self.client.edit_reference.side_effect=commit
        resolution.resolve(self.root,self.client,self.project,self.board,'all',self.doc,
                           'manual',lambda _:'decision',manual_body='published')
        self.work.write_bytes(b'local')
        for git in (True,False,True):
            with patch.object(cache,'git_available',return_value=git):
                self.assertEqual(self.choose('verify')['status'],'saved_local_changes_remain')
                self.assertEqual(self.work.read_bytes(),b'local')
        self.client.edit_reference.assert_called_once()

    def test_unconfirmed_same_body_does_not_promote(self):
        self.prepare()
        def disconnect(args):
            self.commit(args)
            self.client.reference_receipt.return_value=dict(status='unconfirmed',operation_id=args['operation_id'])
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('local')
        self.assertEqual(self.choose('verify')['status'],'base_changed')
        self.assertEqual(Path(str(self.work).replace('/work/','/base/')).read_bytes(),b'base')

    def test_race_before_rename(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        rename=Path.rename
        def race(path,to):
            if path==self.work:
                path.write_bytes(b'changed at rename')
            return rename(path,to)
        with patch.object(Path,'rename',race),self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('server')
        self.assertEqual(self.work.read_bytes(),b'changed at rename')
        self.assertEqual(self.choose('server')['status'],'verified')

    def test_scope_changed_even_with_all(self):
        self.prepare()
        def change(review):
            self.assertEqual(review['decision']['scope'],'all')
            self.assertEqual(review['evidence']['scopes'][0]['name'],'project')
            self.client.bundle.side_effect=lambda *_:self.publish(self.server,raw=True,
                changes=dict(scopes=[dict(name='different',is_common=False)]))
            return 'decision'
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('local',change)
        self.client.edit_reference.assert_not_called()

    def test_prior_erased_on_mandatory_purge(self):
        from unittest.mock import patch
        import managed_purge
        self.prepare(server=b'server')
        with patch.object(cache,'git_available',return_value=False):
            self.choose('server')
        backups=list(self.work.parent.glob('*.prior'))
        self.assertCountEqual([p.read_bytes() for p in backups],[b'base',b'local',b'server'])
        managed_purge.purge_work(self.root/'.doitqa',self.project,self.board)
        self.assertFalse(self.work.exists())
        self.assertFalse(any(p.exists() for p in backups))
        self.assertFalse(any(self.work.parent.glob('*.prior')))

    def test_merge_reply_lost(self):
        self.prepare(b'A\n1\n2\n3\nB\n',b'C\n1\n2\n3\nB\n',b'A\n1\n2\n3\nD\n')
        def disconnect(args):
            self.client.reference_receipt.return_value=dict(self.commit(args),status='current')
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('merged')
        self.assertEqual(self.choose('verify')['status'],'verified')
        self.assertEqual(self.work.read_bytes(),b'C\n1\n2\n3\nD\n')
        self.client.edit_reference.assert_called_once()

    def test_unconfirmed_changed_reason_refused(self):
        self.prepare()
        self.client.edit_reference.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.choose('local')
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('local',lambda _:'other')
        self.client.edit_reference.assert_called_once()

    def late_atomic_save(self,choice):
        import managed_purge
        from unittest.mock import patch
        rename=Path.rename
        before=self.work.read_bytes()
        def race(path,to):
            if path!=self.work:
                return rename(path,to)
            cache.lh.put(path,before,before)
            with path.open('ab') as writer:
                result=rename(path,to)
                writer.write(b'-late')
            return result
        with patch.object(Path,'rename',race),self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose(choice)
        self.assertEqual(self.work.read_bytes(),before+b'-late')
        managed_purge.purge_work(self.root/'.doitqa',self.project,self.board)
        self.assertFalse(self.work.exists())
        self.assertFalse(list(self.work.parent.glob('*.prior')))

    def test_atomic_resave_and_late_write_on_choice(self):
        self.prepare(server=b'new')
        self.late_atomic_save('server')

    def test_atomic_resave_and_late_write_on_verify(self):
        self.prepare(b'A\n1\n2\n3\nB\n',b'C\n1\n2\n3\nB\n',b'A\n1\n2\n3\nD\n')
        def lose(args):
            receipt=self.commit(args)
            self.client.reference_receipt.return_value=dict(receipt,status='current')
            raise TimeoutError()
        self.client.edit_reference.side_effect=lose
        with self.assertRaises(TimeoutError):
            self.choose('merged')
        self.late_atomic_save('verify')
        self.client.edit_reference.assert_called_once()

    def test_open_file_handle_retained(self):
        self.prepare(server=b'new')
        with self.work.open('ab') as editor:
            self.choose('server')
            editor.write(b' late edit')
        self.assertEqual(next(self.work.parent.glob('*.prior')).read_bytes(),b'local late edit')
        self.assertEqual(self.work.read_bytes(),b'new')

    def test_consecutive_no_git_unedited_server_choices(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        self.client.reference_access.return_value=False
        with patch.object(cache,'git_available',return_value=False):
            self.choose('server')
            self.server=b'next'
            self.version+=1
            self.choose('server')
            cache.check_workspace(self.root,self.client,self.project,self.board)
        folder=cache.lh.withdrawn_edits(self.root/'.doitqa',self.client.binding,self.project,self.board)
        self.assertEqual([p.read_bytes() for p in folder.iterdir()],[b'local'])

    def test_consecutive_no_git_backup(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        with patch.object(cache,'git_available',return_value=False):
            self.choose('server')
            self.work.write_bytes(b'second')
            self.server=b'next'
            self.version+=1
            self.choose('server')
        self.assertEqual({p.read_bytes() for p in self.work.parent.glob('*.prior')},{b'base',b'local',b'second',b'new',b'next'})
        self.assertEqual(Path(str(self.work).replace('/work/','/base/')).read_bytes(),b'next')

        self.client.reference_access.return_value=False
        with patch.object(cache,'git_available',return_value=False):
            cache.check_workspace(self.root,self.client,self.project,self.board)
        folder=cache.lh.withdrawn_edits(self.root/'.doitqa',self.client.binding,self.project,self.board)
        self.assertEqual({p.read_bytes() for p in folder.iterdir()},{b'local',b'second'})

    def test_forged_pending_status_does_not_advance_base(self):
        import json
        self.prepare()
        def disconnect(args):
            self.commit(args)
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('local')
        manifest=self.root/'.doitqa/references/index'/self.project/(self.board+'.json')
        records=json.loads(manifest.read_bytes())
        records[self.doc]['resolution']['status']='verified'
        manifest.write_bytes(cache.lh.encode(records))
        with self.assertRaises(cache.lh.UnsafeWorkspace):
            self.choose('verify')
        self.assertEqual(Path(str(self.work).replace('/work/','/base/')).read_bytes(),b'base')

    def test_approval_text_preserves_korean_and_escapes_terminal_controls(self):
        output=resolution.terminal_json(dict(title='승인 근거\x1b[2J\u202e\x9b'))
        self.assertIn('승인 근거',output)
        for control in ('\x1b','\u202e','\x9b'):
            self.assertNotIn(control,output)

    def test_offline_intermediate_body_preserved(self):
        from unittest.mock import patch
        self.prepare()
        with patch.object(cache,'git_available',return_value=False):
            self.choose('local')
            self.work.write_bytes(b'second')
            resolution.resolve(self.root,self.client,self.project,self.board,'all',self.doc,
                               'manual',lambda _:'decision',manual_body='third')
        self.publish(self.server,changes=dict(version=self.version,edit_revision=self.version))
        root=self.root/'.doitqa'
        self.assertEqual([cache.lh.git(root,'cat-file','blob',ref+':'+self.work.relative_to(root).as_posix())
                          for ref in ('HEAD^^','HEAD^','HEAD')],[b'local',b'second',b'third'])

    def test_superseded_does_not_block_new_decision(self):
        self.prepare()
        def disconnect(args):
            self.client.reference_receipt.return_value=dict(operation_id=args['operation_id'],status='superseded')
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('local')
        self.version+=1
        self.server=b'other'
        self.assertEqual(self.choose('verify')['status'],'superseded')
        self.client.edit_reference.side_effect=self.commit
        self.assertEqual(self.choose('local')['status'],'verified')

    def test_interrupted_rename_reselect(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        rename=Path.rename
        def interrupt(path,backup):
            rename(path,backup)
            if path==self.work:
                raise InterruptedError()
        with patch.object(Path,'rename',interrupt),self.assertRaises(InterruptedError):
            self.choose('server')
        self.assertFalse(self.work.exists())
        self.assertEqual(self.choose('server')['status'],'verified')
        self.assertEqual(self.work.read_bytes(),b'new')
        self.client.edit_reference.assert_not_called()

        self.assertEqual(cache.lh.git(self.root/'.doitqa','rev-list','--count','HEAD').strip(),b'3')

    def test_interrupted_initial_offline_checkpoint(self):
        from unittest.mock import patch
        self.prepare()
        put=cache.lh.put
        def interrupt(path,data,*args,**kwargs):
            if path.suffix=='.prior' and data==b'base':
                raise InterruptedError()
            return put(path,data,*args,**kwargs)
        with patch.object(cache,'git_available',return_value=False):
            with patch.object(cache.lh,'put',interrupt),self.assertRaises(InterruptedError):
                self.choose('local')
            self.choose('local')
            self.assertIn(b'base',[p.read_bytes() for p in self.work.parent.glob('*.prior')])
        self.publish(self.server,changes=dict(version=2,edit_revision=2))
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'cat-file','blob','HEAD^:'+self.work.relative_to(root).as_posix()),b'base')

    def test_replay_resumes_at_last_durable_checkpoint(self):
        from unittest.mock import patch
        self.prepare()
        with patch.object(cache,'git_available',return_value=False):
            self.choose('local')
        checkpoint=cache.lh.checkpoint
        def interrupt(*args):
            result=checkpoint(*args)
            if args[3]==b'local':
                raise InterruptedError()
            return result
        with patch.object(cache.lh,'checkpoint',interrupt),self.assertRaises(InterruptedError):
            self.publish(self.server,changes=dict(version=2,edit_revision=2))
        self.publish(self.server,changes=dict(version=2,edit_revision=2))
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'rev-list','--count','HEAD').strip(),b'2')
        self.assertEqual(cache.lh.git(root,'cat-file','blob','HEAD^:'+self.work.relative_to(root).as_posix()),b'base')

    def test_unconfirmed_prior_revision_can_be_reconsidered(self):
        self.prepare()
        def disconnect(args):
            self.client.reference_receipt.return_value=dict(operation_id=args['operation_id'],status='unconfirmed')
            raise TimeoutError()
        self.client.edit_reference.side_effect=disconnect
        with self.assertRaises(TimeoutError):
            self.choose('local')
        self.assertEqual(self.choose('verify')['status'],'unconfirmed')
        self.version+=1
        self.server=b'changed independently'
        self.assertEqual(self.choose('verify')['status'],'base_changed')
        self.client.edit_reference.side_effect=self.commit
        self.assertEqual(self.choose('local')['status'],'verified')

    def test_offline_replay_with_existing_local_checkpoint(self):
        from unittest.mock import patch
        self.prepare()
        self.publish(self.server)
        root=self.root/'.doitqa'
        self.assertEqual(cache.lh.git(root,'rev-list','--count','HEAD').strip(),b'2')
        with patch.object(cache,'git_available',return_value=False):
            self.choose('local')
        self.publish(self.server,changes=dict(version=2,edit_revision=2))
        self.assertEqual(cache.lh.git(root,'rev-list','--count','HEAD').strip(),b'2')

    def test_repeated_interruption_around_merge_rename(self):
        from unittest.mock import patch
        self.prepare(b'A\n1\n2\n3\nB\n',b'C\n1\n2\n3\nB\n',b'A\n1\n2\n3\nD\n')
        def commit(args):
            receipt=self.commit(args)
            self.client.reference_receipt.return_value=dict(receipt,status='current')
            return receipt
        self.client.edit_reference.side_effect=commit
        rename=Path.rename
        def interrupt(path,backup):
            rename(path,backup)
            if path==self.work:
                raise InterruptedError()
        with patch.object(Path,'rename',interrupt),self.assertRaises(InterruptedError):
            self.choose('merged')
        with patch.object(Path,'rename',interrupt),self.assertRaises(InterruptedError):
            self.choose('verify')
        self.assertFalse(self.work.exists())
        self.assertEqual(self.choose('verify')['status'],'verified')
        self.assertEqual(self.work.read_bytes(),self.server)
        self.client.edit_reference.assert_called_once()

    def test_completed_local_replacement_does_not_revive_deleted_work(self):
        self.prepare()
        self.work.unlink()
        resolution.restore_detached(self.work,dict(state='current',resolution=dict(status='local_only')))
        self.assertFalse(self.work.exists())

    def test_local_only_completed_then_removed_twice(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        install=resolution.preserve_replace
        def stop(*args):
            install(*args)
            raise InterruptedError()
        with patch.object(resolution,'preserve_replace',stop),self.assertRaises(InterruptedError):
            self.choose('server')
        self.publish(b'new',changes=dict(version=2,edit_revision=2))
        self.work.unlink()
        for _ in range(2):
            self.publish(b'new',changes=dict(version=2,edit_revision=2))
            self.assertFalse(self.work.exists())

    def test_local_only_offline_rename_recovery(self):
        from unittest.mock import patch
        self.prepare(server=b'new')
        rename=Path.rename
        def stop(path,backup):
            rename(path,backup)
            if path==self.work:
                raise InterruptedError()
        with patch.object(cache,'git_available',return_value=False):
            with patch.object(Path,'rename',stop),self.assertRaises(InterruptedError):
                self.choose('server')
            self.assertFalse(self.work.exists())
            self.assertEqual(self.choose('server')['status'],'checkpoint_pending')
            self.assertEqual(self.work.read_bytes(),b'new')

    def test_restored_hold_then_delete_online(self):
        self.hold_then_delete(True)

    def test_restored_hold_then_delete_offline(self):
        self.hold_then_delete(False)

    def hold_then_delete(self,git):
        from unittest.mock import patch
        self.prepare(server=b'new')
        rename=Path.rename
        def stop(path,backup):
            rename(path,backup)
            if path==self.work:
                raise InterruptedError()
        with patch.object(cache,'git_available',return_value=git):
            with patch.object(Path,'rename',stop),self.assertRaises(InterruptedError):
                self.choose('server')
            self.assertEqual(self.choose('hold')['status'],'held')
            self.assertEqual(self.work.read_bytes(),b'local')
            self.work.unlink()
        for _ in range(2):
            self.publish(b'new',changes=dict(version=2,edit_revision=2))
            self.assertFalse(self.work.exists())

    def test_offline_baseline_marker_interruption(self):
        from unittest.mock import patch
        self.prepare()
        put=cache.lh.put
        def stop(path,*args,**kwargs):
            put(path,*args,**kwargs)
            if path.suffix=='.json' and 'base' in path.parts:
                raise InterruptedError()
        with patch.object(cache,'git_available',return_value=False):
            with patch.object(cache.lh,'put',stop),self.assertRaises(InterruptedError):
                self.choose('local')
            self.assertEqual(self.choose('hold')['status'],'held')
            self.assertEqual(self.work.read_bytes(),b'local')
        self.publish(self.server,changes=dict(version=2,edit_revision=2))
        self.client.edit_reference.assert_called_once()

    def test_missing_target_restored_from_authorized_remote_after_further_edit(self):
        from unittest.mock import patch
        self.prepare()
        put=cache.lh.put
        def stop(path,content,*args,**kwargs):
            if path.suffix=='.prior' and content==b'local':
                raise InterruptedError()
            return put(path,content,*args,**kwargs)
        with patch.object(cache,'git_available',return_value=False):
            with patch.object(cache.lh,'put',stop),self.assertRaises(InterruptedError):
                self.choose('local')
            put(self.work,b'new local',b'local')
            self.assertEqual(self.choose('hold')['status'],'held')
        self.publish(self.server,changes=dict(version=2,edit_revision=2))
        self.assertEqual(self.work.read_bytes(),b'new local')
        self.client.edit_reference.assert_called_once()

    def test_interrupted_install_excludes_prior_offer_on_server_revert(self):
        from unittest.mock import patch
        self.prepare()
        put=cache.lh.put
        def stop(path,*args,**kwargs):
            put(path,*args,**kwargs)
            if path.suffix=='.json' and 'base' in path.parts:
                raise InterruptedError()
        with patch.object(cache,'git_available',return_value=False):
            with patch.object(cache.lh,'put',stop),self.assertRaises(InterruptedError):
                self.choose('local')
        offers=cache.offers(self.root/'.doitqa',self.project,self.board)
        self.assertNotIn(self.doc,offers)
        self.publish(b'base',changes=dict(version=3,edit_revision=3),offered=offers)
        self.assertEqual(self.work.read_bytes(),b'base')
        self.assertEqual(cache.offers(self.root/'.doitqa',self.project,self.board)[self.doc],cache.digest(b'base'))
