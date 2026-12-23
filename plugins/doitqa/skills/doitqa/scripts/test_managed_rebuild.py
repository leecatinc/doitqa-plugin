from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import local_history as h
import managed_rebuild as rebuild


@unittest.skipUnless(shutil.which('git'), 'requires Git')
class ManagedRebuild(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.binding = h.sha(b'fixture')
        self.project, self.board, self.keep = uuid4(), uuid4(), uuid4()
        self.base = dict(binding=self.binding, project=self.project, board=self.board, id=uuid4(),
                         kind='reference', codec='md', local_copy_allowed=True,
                         local_history_allowed=True, policy_revision=1)
        self.excluded = [(self.project, self.board)]
        self.dest = self.root / 'detached'

    def populate(self, root, state):
        good = dict(self.base, board=self.keep, id=uuid4())
        for row, data in [(self.base,b'remove1'), (good,b'keep1'), (self.base,b'remove2'), (good,b'keep2')]:
            h.checkpoint(root, state, row, data, 'edit')
        return h.work_path('reference', self.project, self.keep, good['id'], 'md')

    def verify(self, path):
        self.assertEqual(h.git(self.dest,'rev-list','--count','HEAD').strip(), b'2')
        self.assertEqual(h.git(self.dest,'cat-file','blob','HEAD:'+path), b'keep2')
        self.assertEqual(h.git(self.dest,'cat-file','blob','HEAD^:'+path), b'keep1')
        objects = h.git(self.dest,'cat-file','--batch-all-objects','--batch-check=%(objectname)').splitlines()
        for content in (b'remove1', b'remove2'):
            self.assertNotIn(h.git(self.dest,'hash-object','--stdin',data=content).strip(), objects)

    def test_active(self):
        with h.history(self.root, self.binding) as (root,state,_):
            path = self.populate(root,state)
            before = state['head']
            rebuild.stage(root,self.binding,self.dest,self.excluded)
            self.verify(path)
            self.assertEqual(h.head(root),before)

    def test_archived(self):
        workspace=self.root/"workspace"
        workspace.mkdir(mode=0o700)
        with patch.object(Path, "home", return_value=self.root):
            with h.history(workspace,self.binding) as (root,state,_):
                path = self.populate(root,state)
                h.isolate(root,state,self.binding)
                old, = (self.root/'.doitqa-history-quarantine').iterdir()
                rebuild.stage(old,self.binding,self.dest,self.excluded,archived=True)
                self.verify(path)

    def test_shared_content_survives_and_other_accounts_refused(self):
        with h.history(self.root,self.binding) as (root,state,_):
            for board in (self.board,self.keep):
                h.checkpoint(root,state,dict(self.base,board=board),b'shared','edit')
            with self.assertRaises(h.UnsafeWorkspace):
                rebuild.stage(root,h.sha(b'another'),self.dest,self.excluded)
            rebuild.stage(root,self.binding,self.dest,self.excluded)
            self.assertEqual(h.git(self.dest,'rev-list','--count','HEAD').strip(),b'1')
            self.assertEqual(h.git(self.dest,'ls-tree','-r','--name-only','HEAD').decode().strip(),
                             h.work_path('reference',self.project,self.keep,self.base['id'],'md'))

    def test_manual_branch_stops_before_staging(self):
        with h.history(self.root,self.binding) as (root,state,_):
            self.populate(root,state)
            h.git(root,'branch','user')
            with self.assertRaises(h.UnsafeWorkspace):
                rebuild.stage(root,self.binding,self.dest,self.excluded)
            self.assertFalse(self.dest.exists())


class HistoryRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()
        self.binding = h.sha(b'owner')
        self.row = dict(binding=self.binding, project=uuid4(), board=uuid4(), id=uuid4(),
                        kind='reference', codec='md', local_copy_allowed=True,
                        local_history_allowed=True, policy_revision=1, sha256=h.sha(b'initial'))

    def test_user_branch_and_execution_not_changed(self):
        with h.history(self.workspace,self.binding) as (root,state,_):
            for kind in ['run','result']:
                with self.assertRaises(h.UnsafeWorkspace):
                    h.checkpoint(root,state,dict(self.row,kind=kind,codec='json'),b'{}','edit')
            h.checkpoint(root,state,self.row,b'initial','base')
            h.git(root,'branch','my-branch')
            with self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'new','edit')
            self.assertEqual(h.head(root),state['head'])

    def test_replay_after_head_before_published_marker(self):
        real=h.put
        def interrupt(path,data,*args):
            if path.name=='doitqa.pending' and b'published' in data:
                raise OSError('test interruption')
            return real(path,data,*args)
        with h.history(self.workspace,self.binding) as (root,state,_):
            with self.assertRaises(OSError),patch.object(h,'put',interrupt):
                h.checkpoint(root,state,self.row,b'initial','base')
        with h.history(self.workspace,self.binding) as (root,state,_):
            h.checkpoint(root,state,self.row,b'initial','base')
            self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(),b'1')
            self.assertFalse(list((root/'.git').glob('doitqa.index*')))

    def test_staging_replacement_stops_recovery(self):
        with h.history(self.workspace,self.binding) as (root,state,_):
            with self.assertRaises(OSError),patch.object(h,'recover',side_effect=[state,OSError('interrupted')]):
                h.checkpoint(root,state,self.row,b'initial','base')
            path, = (root/'.git').glob('doitqa.index.*')
            path.write_bytes(b'staging changed')
            with self.assertRaises(h.UnsafeWorkspace):
                h.recover(root,state)
            self.assertEqual(path.read_bytes(),b'staging changed')


    def test_replay_interrupted_private_index_before_commit(self):
        real = h.git
        def interrupted(root, *args, **kwargs):
            value = real(root, *args, **kwargs)
            if args[0] == 'update-index':
                h.put(Path(str(kwargs['index'])+'.lock'), b'partial')
                raise OSError('simulated crash')
            return value
        with h.history(self.workspace,self.binding) as (root,state,_):
            foreign = root/'.git/doitqa.index.foreign'
            foreign.write_bytes(b'user data')
            with self.assertRaises(OSError), patch.object(h, 'git', interrupted):
                h.checkpoint(root,state,self.row,b'initial','base')
        with h.history(self.workspace,self.binding) as (root,state,_):
            h.checkpoint(root,state,self.row,b'initial','base')
            self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(),b'1')
            self.assertEqual(list((root/'.git').glob('doitqa.index*')), [foreign])
            self.assertEqual(foreign.read_bytes(), b'user data')
            self.assertIn(b'partial',[p.read_bytes() for p in (root/'.git').glob('doitqa.incomplete.*')])

    @unittest.skipUnless(hasattr(h.os, 'geteuid'), 'requires POSIX modes')
    def test_reject_group_writable_interrupted_index(self):
        real = h.git
        def interrupted(root, *args, **kwargs):
            value = real(root, *args, **kwargs)
            if args[0] == 'read-tree':
                kwargs['index'].chmod(0o660)
                raise OSError('simulated crash')
            return value
        with h.history(self.workspace,self.binding) as (root,state,_):
            with self.assertRaises(OSError), patch.object(h, 'git', interrupted):
                h.checkpoint(root,state,self.row,b'initial','base')
            with self.assertRaises(h.UnsafeWorkspace):
                h.recover(root, state)
            self.assertTrue((root/'.git/doitqa.pending').exists())


    def test_manual_stage_after_recovery(self):
        recover=h.recover
        def external(root,state):
            result=recover(root,state)
            h.put(root/'manual',b'unrelated')
            h.git(root,'add','-f','manual')
            return result
        with h.history(self.workspace,self.binding) as (root,state,_):
            with patch.object(h,'recover',external), self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'initial','base')
            self.assertEqual(h.git(root,'show',':manual'),b'unrelated')
            self.assertEqual(h.head(root),'')

    def test_resume_after_cross_volume_quarantine_renames(self):
        with patch.object(h, 'needs_local_quarantine', return_value=True):
            self._resume_after_quarantine_renames(True)

    def test_resume_after_quarantine_renames(self):
        self._resume_after_quarantine_renames(False)

    def _resume_after_quarantine_renames(self, local):
        original=Path.rename
        other=h.sha(b'other')
        for name in ('references','history.git','.git'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as parent, patch.object(Path,'home',return_value=Path(parent)):
                project=Path(parent)/'work'
                project.mkdir(mode=0o700)
                with h.history(project,self.binding) as (root,state,_):
                    (root/'references').mkdir(mode=0o700)
                    h.put(root/'references/owned',b'private')
                    h.checkpoint(root,state,self.row,b'initial','base')
                def interrupt(path,target):
                    result=original(path,target)
                    if target.name==name:
                        raise OSError('crash after rename')
                    return result
                with patch.object(Path,'rename',interrupt), self.assertRaises(OSError), h.history(project,other,switch=True):
                    pass
                archive = h.quarantine_parent(root, local)
                markers = [archive/'.git', archive/'.doitqa']
                if local:
                    markers.append(archive.parent/'.git')
                for path in markers:
                    path.mkdir(mode=0o700)
                    with self.assertRaises(h.UnsafeWorkspace):
                        h.finish_isolation(root)
                    self.assertTrue((root/'.doitqa-isolate.json').exists())
                    path.rmdir()
                with h.history(project,other,switch=True) as (root,state,new):
                    self.assertTrue(new)
                    self.assertEqual(state['binding'],other)
                    self.assertFalse((root/'references').exists())
                    self.assertEqual(h.head(root),'')
                dest,=h.quarantine_parent(root, local).iterdir()
                self.assertEqual((dest/'references/owned').read_bytes(),b'private')
                self.assertTrue((dest/'history.git/doitqa.json').is_file())
