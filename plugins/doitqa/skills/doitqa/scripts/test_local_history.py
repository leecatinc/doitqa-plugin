import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import local_history as h


@unittest.skipUnless(shutil.which('git'), 'requires Git')
class LocalHistory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.account = h.sha(b'account')
        self.row = dict(binding=self.account, project=uuid4(), board=uuid4(), id=uuid4(),
                        local_copy_allowed=True, local_history_allowed=True, policy_revision=1,
                        kind='reference', codec='md', sha256=h.sha(b'base'))

    def start(self):
        return h.history(self.project, self.account)

    def test_first_writer_mkdir_race_and_stale_download(self):
        root = self.project/'.doitqa'
        real_exists = h.exists

        def lose_mkdir_race():
            # Both callers observed an absent root before the winner created it.
            def stale(path):
                if path == root and not seen:
                    seen.append(path)
                    return False
                return real_exists(path)
            seen = []
            with patch.object(h, 'exists', stale), self.start():
                self.fail('late initializer adopted the winner')

        with self.start():
            with self.assertRaises(h.HistoryBusy):
                lose_mkdir_race()
            with self.assertRaises(h.HistoryBusy), h.history(self.project, self.account, require_absent=True):
                self.fail('stale download accepted')
        marker = root/'.git/doitqa.json'
        original = marker.read_bytes()
        with self.assertRaises(h.UnsafeWorkspace):
            lose_mkdir_race()
        with self.assertRaises(h.UnsafeWorkspace), h.history(self.project, self.account, require_absent=True):
            self.fail('stale download accepted')
        self.assertEqual(marker.read_bytes(), original)
        with self.start() as (_, state, new):
            self.assertFalse(new)
            self.assertEqual(state['head'], '')

    def test_unmarked_directory_is_not_adopted_or_modified(self):
        root = self.project/'.doitqa'
        root.mkdir(mode=0o700)
        for locked_before in (False, True):
            if locked_before:
                (root/'.history-lock').touch(mode=0o600)
            before = set(root.iterdir())
            with self.assertRaises(h.UnsafeWorkspace), self.start():
                self.fail('unmarked workspace opened')
            self.assertEqual(set(root.iterdir()), before)

    def test_ignored_linked_worktree_keeps_shared_exclude(self):
        before = os.umask(0o077)
        self.addCleanup(os.umask,before)
        main = self.project/'primary'
        main.mkdir()
        h.git(main,'init')
        (main/'.gitignore').write_bytes(b'/.doitqa/\n')
        h.git(main,'add','.gitignore')
        h.git(main,'commit','-m','fixture')
        self.project = self.project/'linked'
        h.git(main,'worktree','add','--detach',str(self.project))
        exclude = main/'.git/info/exclude'
        prior = exclude.read_bytes()
        (self.project/'.gitignore').write_bytes(b'')
        with patch.object(Path,'mkdir',side_effect=AssertionError('unexpected mkdir')),self.assertRaises(h.UnsafeWorkspace),self.start():
            self.fail()
        self.assertFalse((self.project/'.doitqa').exists())
        self.assertEqual(exclude.read_bytes(),prior)
        (self.project/'.gitignore').write_bytes(b'/.doitqa/\n')
        with self.start() as (root,state,new):
            self.assertTrue(new)
            h.checkpoint(root,state,self.row,b'base','base')
        self.assertEqual(exclude.read_bytes(),prior)
        self.assertFalse(h.git(self.project,'ls-files','--','.doitqa'))
        (self.project/'.gitignore').write_bytes(b'')
        with self.assertRaises(h.UnsafeWorkspace), self.start():
            self.fail()
        self.assertEqual(exclude.read_bytes(),prior)

    def test_macos_missing_clt_never_launches_installer(self):
        from reference_cache import git_available
        for found in (None, '/usr/bin/git'):
            with patch.object(h.sys, 'platform', 'darwin'), patch.object(h.shutil, 'which', return_value=found), \
                    patch.object(h.subprocess, 'run') as launch:
                self.assertFalse(git_available())
                with self.assertRaises(h.UnsafeWorkspace), self.start():
                    self.fail('unavailable Git initialized history')
                launch.assert_not_called()
                self.assertFalse((self.project/'.doitqa').exists())

    def test_nested_parents_preserve_both_excludes(self):
        outer = self.project
        self.project = outer/'inner'
        self.project.mkdir(mode=0o700)
        h.git(outer, 'init')
        h.git(self.project, 'init')
        excludes = [folder/'.git/info/exclude' for folder in (outer, self.project)]
        before = [path.read_bytes() for path in excludes]
        with patch.object(Path, 'mkdir', side_effect=AssertionError('mkdir before parent validation')) as mkdir:
            with self.assertRaises(h.UnsafeWorkspace), self.start():
                self.fail('nested parents accepted')
            mkdir.assert_not_called()
        self.assertFalse((self.project/'.doitqa').exists())
        self.assertEqual([path.read_bytes() for path in excludes], before)

    @unittest.skipUnless(hasattr(os, 'geteuid'), 'requires POSIX permissions')
    def test_group_writable_parent_never_creates_history(self):
        self.project.chmod(0o770)
        with patch.object(Path, 'mkdir', side_effect=AssertionError('mkdir before parent validation')) as mkdir:
            with self.assertRaises(h.UnsafeWorkspace), self.start():
                self.fail('shared writable workspace accepted')
            mkdir.assert_not_called()
        self.assertFalse((self.project/'.doitqa').exists())

    def test_isolated_in_parent(self):
        parent = self.project
        h.git(parent,'init')
        self.assertEqual(h.git(parent,'status','--porcelain'),b'')
        exclude = parent/'.git/info/exclude'
        original = exclude.read_bytes()
        self.project = parent/'project'
        self.project.mkdir(mode=0o700)
        with patch.dict(os.environ, GIT_DIR=str(parent/'.git'), GIT_INDEX_FILE='/invalid'):
            with self.start() as (root,state,new):
                self.assertTrue(new)
                self.assertEqual(h.git(root,'symbolic-ref','HEAD').strip(), b'refs/heads/doitqa')
                self.assertEqual(state['exclude']['prior'], h.sha(original))
                self.assertEqual(state['exclude']['after'], h.sha(exclude.read_bytes()))
                self.assertEqual(exclude.read_bytes(), original + state['exclude']['rule'].encode())
                self.assertFalse((parent/'.gitignore').exists())
                first = h.checkpoint(root,state,self.row,b'base','base')
                self.assertEqual(h.checkpoint(root,state,self.row,b'base','edit'),first)
                h.checkpoint(root,state,self.row,b'local','edit')
                self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(), b'2')
                self.assertEqual(len(h.git(root,'ls-tree','--name-only','-r','HEAD').splitlines()),1)
                self.assertEqual(h.git(root,'remote'),b'')
        self.assertEqual(h.git(parent,'status','--porcelain'),b'')
        self.assertFalse((parent/'.git/index').exists())
        with self.start() as (_,_,new):
            self.assertFalse(new)

    def draft(self, kind, content):
        return dict(self.row, kind=kind, codec='json', version=1, edit_revision=2,
                    policy_revision='v1/true/true',
                    work_scope='run_memo' if kind == 'run' else 'result_correction',
                    ordinary_shared=True, editable=True, sha256=h.sha(content))

    def test_drafts_keep_exact_bytes_in_distinct_trees(self):
        with self.start() as (root,state,_):
            for kind, data in [('run', b'{"memo":null}'),
                               ('result', b'{"note":null,"verdict":"hold"}')]:
                row=self.draft(kind,data)
                h.checkpoint(root,state,row,data,'base')
                path=h.work_path(kind,row['project'],row['board'],row['id'],'json')
                self.assertEqual(h.git(root,'cat-file','blob','HEAD:'+path),data)
                key='memo' if kind=='run' else 'note'
                edit=(' { "' + key + '" : "한글\\r\\n끝" }\r\n').encode()
                self.assertEqual(h.execution_draft(row,edit),{key:'한글\r\n끝'})
                for code in range(28,32):
                    separated = h.encode({key:chr(code)})
                    self.assertEqual(h.execution_draft(row,separated),{key:chr(code)})
                row['policy_revision']=str(uuid4())+'/true/true'
                h.checkpoint(root,state,row,edit,'edit')
                self.assertEqual(h.git(root,'cat-file','blob','HEAD:'+path),edit)
            self.assertEqual(len(h.git(root,'ls-tree','-r','HEAD').splitlines()),2)

    def test_execution_snapshot_or_ambiguous_draft_not_written(self):
        with self.start() as (root,state,_):
            def objects():
                return set(h.git(root,'cat-file','--batch-all-objects','--batch-check=%(objectname)').splitlines())
            before=objects()
            before_head=h.head(root)
            before_paths=set(root.rglob('*'))
            for kind, good in [('run', b'{"memo":"ok"}'), ('result', b'{"note":"ok"}')]:
                row=self.draft(kind,good)
                if kind == 'result':
                    self.assertEqual(h.execution_draft(row,b'{"note":null}'),{'note':None})
                    self.assertEqual(h.execution_draft(row,b'{"verdict":"pass"}'),{'verdict':'pass'})
                for key in row:
                    missing=dict(row)
                    del missing[key]
                    with self.assertRaises(h.UnsafeWorkspace, msg=key):
                        h.checkpoint(root,state,missing,good,'edit')
                for key, bad_values in {
                    'binding': [None, '', 'A'*64],
                    'policy_revision': [str(uuid4()).upper()+'/true/true', 'v1//true/true', True, -1, 0, 'x', 'x/true/true', 'v1/false/true', 'v1/true/false'],
                    'version': [True,0], 'edit_revision': [True,-1],
                    'sha256': [None, 'a'*63, 'z'*64, 123], 'codec':['md'],
                    'id':['invalid'], 'board':['invalid'], 'project':['invalid'],
                    'work_scope':['run_memo' if kind=='result' else 'result_correction'],
                }.items():
                    for bad_value in bad_values:
                        with self.assertRaises(h.UnsafeWorkspace, msg=key):
                            h.checkpoint(root,state,dict(row,**{key:bad_value}),good,'resolve')
                with self.assertRaises(h.UnsafeWorkspace):
                    h.checkpoint(root,state,dict(row,sha256=h.sha(b'other')),good,'base')
                for key in ('editable','ordinary_shared','work_scope','version','edit_revision',
                            'local_copy_allowed','local_history_allowed','policy_revision','binding'):
                    with self.assertRaises(h.UnsafeWorkspace):
                        h.checkpoint(root,state,dict(row,**{key:None}),good,'edit')
                for key in ('local_copy_allowed','local_history_allowed','editable','ordinary_shared'):
                    missing=dict(row)
                    del missing[key]
                    for denied in (missing, dict(row,**{key:False})):
                        with self.assertRaises(h.UnsafeWorkspace):
                            h.execution_draft(denied,good)
                        with self.assertRaises(h.UnsafeWorkspace):
                            h.checkpoint(root,state,denied,good,'base')
                        self.assertEqual(h.head(root),'')
                with self.assertRaises(h.UnsafeWorkspace):
                    h.checkpoint(root,state,dict(row,sha256=h.sha(b'other')),good,'sync')
                for bad in [b'\xff',b'{"memo":',b'{"verdict":"fail","verdict":"hold"}',b'{"verdict":"pass","note":" "}',
                            b'{}', b'[]', b'{"memo":"a","memo":"b"}', b'{"note":"a","note":null}',
                            b'{"memo":" "}', b'{"note":""}', b'{"note":"\\ud800"}', b'{"note":"\\u0000"}',
                            b'{"verdict":"unsupported"}', b'{"verdict":null}', b'{"memo":false}',
                            b'{"memo":"x","actor":"x"}', b'{"note":"x","case_revision":"x"}',
                            b'{"verdict":"pass","executed_at":"x"}', b'{"version_base":{}}',
                            b'{"memo":null}' if kind=='result' else b'{"note":null}']:
                    with self.assertRaises(h.UnsafeWorkspace, msg=str(bad)):
                        h.checkpoint(root,state,row,bad,'edit')
                self.assertEqual(h.head(root),'')
                self.assertEqual(objects(),before)
                self.assertEqual(h.head(root),before_head)
                self.assertEqual(set(root.rglob('*')),before_paths)
                self.assertFalse((root/'references').exists())
                self.assertFalse((root/'.git/doitqa.pending').exists())

    def test_foreign_workspace(self):
        path=self.project/'.doitqa'
        path.mkdir(mode=0o700)
        h.git(path,'init')
        original=(path/'.git/config').read_bytes()
        with self.assertRaises(h.UnsafeWorkspace), self.start():
            pass
        self.assertEqual(original,(path/'.git/config').read_bytes())

    def test_parent_negation_rollback(self):
        h.git(self.project,'init')
        exclude=self.project/'.git/info/exclude'
        old=exclude.read_bytes()
        (self.project/'.gitignore').write_bytes(b'!/.doitqa/\n')
        with patch.object(Path, 'mkdir', side_effect=AssertionError('mkdir before parent validation')) as mkdir:
            with self.assertRaises(h.UnsafeWorkspace), self.start():
                pass
            mkdir.assert_not_called()
        self.assertEqual(exclude.read_bytes(),old)
        self.assertFalse((self.project/'.doitqa').exists())

    def test_nonstandard_admin_layout_stops_before_git_reads_history(self):
        with self.start() as (root, state, _):
            h.checkpoint(root, state, self.row, b'base', 'base')
            saved = h.head(root)
        admin = root/'.git'
        config = admin/'config'
        before = config.read_bytes()

        def refused():
            with patch.object(h.subprocess, 'run') as process:
                with self.assertRaises(h.UnsafeWorkspace):
                    h.inspect_repo(root, self.account)
                process.assert_not_called()

        for setting in (b'[include]\n', b'[filter "fixture"]\n'):
            with self.subTest(setting=setting):
                config.write_bytes(before + setting)
                refused()
                config.write_bytes(before)
        alternate = admin/'objects/info/alternates'
        alternate.touch()
        refused()
        alternate.unlink()
        moved = self.project/'fixture-admin'
        admin.rename(moved)
        admin.write_text('gitdir: ../fixture-admin\n')
        refused()
        admin.unlink()
        if os.name != 'nt':
            admin.symlink_to(moved, target_is_directory=True)
            refused()
            admin.unlink()
        moved.rename(admin)
        self.assertEqual(h.head(root), saved)

    def test_parent_removed_during_guard_preserves_refs(self):
        h.git(self.project, 'init')
        h.git(self.project, 'commit', '--allow-empty', '-m', 'fixture')
        original = h.git(self.project, 'rev-parse', 'HEAD')
        admin = self.project/'.git'
        moved = self.project/'fixture-parent'
        git = h.git
        def interrupt(directory, *args, **options):
            if directory == self.project and args[0] == 'ls-files':
                admin.rename(moved)
            return git(directory, *args, **options)
        with patch.object(h, 'git', interrupt), self.assertRaises(h.UnsafeWorkspace), self.start():
            self.fail('parent changed during guard')
        self.assertFalse((self.project/'.doitqa').exists())
        moved.rename(admin)
        self.assertEqual(h.git(self.project, 'rev-parse', 'HEAD'), original)

    def test_guard(self):
        with self.start() as (root,state,_):
            for key in ('binding','policy_revision','local_copy_allowed','local_history_allowed'):
                with self.assertRaises(h.UnsafeWorkspace):
                    h.checkpoint(root,state,dict(self.row,**{key:None}),b'base','base')
            self.assertEqual(h.head(root),'')
            with self.assertRaises(OSError), self.start():
                pass
        with self.assertRaises(h.UnsafeWorkspace), h.history(self.project,h.sha(b'other')):
            pass

    def test_crash_after_ref_update(self):
        with self.start() as (root,state,_):
            real=h.put
            def crash(path,*args):
                if path.name=='index':
                    raise OSError('interrupted')
                return real(path,*args)
            with self.assertRaises(OSError),patch.object(h,'put',crash):
                h.checkpoint(root,state,self.row,b'base','base')
        with self.start() as (root,state,_):
            h.checkpoint(root,state,self.row,b'base','base')
            self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(),b'1')
            self.assertFalse((root/'.git/doitqa.pending').exists())

    def test_detached_head_stops_and_preserves_index(self):
        with self.start() as (root,state,_):
            commit=h.checkpoint(root,state,self.row,b'base','base')
            h.git(root,'update-ref','--no-deref','HEAD',commit)
            def snapshot():
                return [(root/'.git'/name).read_bytes() for name in ('HEAD','index','doitqa.json')]
            before=snapshot()
            with self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'change','edit')
            self.assertEqual(snapshot(),before)

    def test_crash_before_ref_update(self):
        with self.start() as (root,state,_):
            real=h.git
            def crash(directory,*args,**kwargs):
                if args[0]=='update-ref':
                    raise OSError('interrupted')
                return real(directory,*args,**kwargs)
            with self.assertRaises(OSError),patch.object(h,'git',crash):
                h.checkpoint(root,state,self.row,b'base','base')
        with self.start() as (root,state,_):
            h.checkpoint(root,state,self.row,b'base','base')
            self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(),b'1')
            self.assertFalse((root/'.git/doitqa.pending').exists())

    def test_crash_before_marker_publish(self):
        with self.start() as (root,state,_):
            real=h.put
            def crash(path,*args):
                if path.name=='doitqa.json':
                    raise OSError('interrupted')
                return real(path,*args)
            with self.assertRaises(OSError),patch.object(h,'put',crash):
                h.checkpoint(root,state,self.row,b'base','base')
        with self.start() as (root,state,_):
            self.assertEqual(h.checkpoint(root,state,self.row,b'base','base'),state['head'])
            self.assertEqual(h.git(root,'rev-list','--count','HEAD').strip(),b'1')
            self.assertFalse((root/'.git/doitqa.pending').exists())

    def test_unfinished_merge_keeps_index_marker_and_head(self):
        with self.start() as (root,state,_):
            h.checkpoint(root,state,self.row,b'base','base')
            admin=root/'.git'
            (admin/'MERGE_HEAD').write_bytes(h.git(root,'rev-parse','HEAD'))
            def snapshot():
                return [h.head(root)]+[(admin/name).read_bytes() for name in ('index','doitqa.json','MERGE_HEAD')]
            before=snapshot()
            with self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'changed','edit')
            self.assertEqual(snapshot(),before)
            self.assertFalse((admin/'doitqa.pending').exists())

    def test_missing_admin_during_checkpoint_never_updates_parent(self):
        h.git(self.project,'init')
        h.git(self.project,'commit','--allow-empty','-m','parent')
        before=h.git(self.project,'show-ref')
        original_index=h.file_bytes(self.project/'.git/index')
        with self.start() as (root,state,_):
            git=h.git
            def interrupt(directory,*args,**kw):
                if args[0]=='read-tree':
                    (root/'.git').rename(root/'removed')
                return git(directory,*args,**kw)
            with patch.object(h,'git',interrupt),self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'base','base')
            self.assertEqual(git(self.project,'show-ref'),before)
            self.assertEqual(h.file_bytes(self.project/'.git/index'),original_index)

    def test_manual_staging(self):
        with self.start() as (root,state,_):
            (root/'manual').write_bytes(b'private')
            h.git(root,'add','-f','manual')
            with self.assertRaises(h.UnsafeWorkspace):
                h.checkpoint(root,state,self.row,b'base','base')
            self.assertEqual(h.git(root,'ls-files'),b'manual\n')

    def test_tracked_by_parent(self):
        h.git(self.project,'init')
        path=self.project/'.doitqa'
        path.mkdir(mode=0o700)
        (path/'user').write_bytes(b'manual')
        h.git(self.project,'add','.doitqa/user')
        shutil.rmtree(path)
        with patch.object(Path, 'mkdir', side_effect=AssertionError('mkdir before parent validation')) as mkdir:
            with self.assertRaises(h.UnsafeWorkspace), self.start():
                pass
            mkdir.assert_not_called()
        self.assertFalse(path.exists())

    def test_new_parent(self):
        with self.start():
            pass
        h.git(self.project,'init')
        with self.start():
            pass
        self.assertEqual(h.git(self.project,'status','--porcelain'),b'')
