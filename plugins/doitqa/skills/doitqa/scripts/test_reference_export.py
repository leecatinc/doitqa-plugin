from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import local_history as lh
import reference_export as exporter
import test_reference_cache as fixtures


class Export(unittest.TestCase):
    setUp = fixtures.Cache.setUp
    publish = fixtures.Cache.publish

    def prepare(self):
        self.output_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.output_dir.cleanup)
        self.output = Path(self.output_dir.name).resolve()/'current.bundle'
        self.root = self.root.resolve()
        self.other = str(uuid4())
        path = Path(self.publish(b'old')['items'][self.doc]['work'])
        lh.put(path, b'unsent', b'old')
        self.path = path
        self.client = Mock(account=self.account, id=self.device)
        self.client.bundle.side_effect = lambda *_: self.publish(b'current', raw=True, extra=(self.other,True))

    def run_export(self, docs=None, approve=lambda _: True):
        return exporter.export(self.root,self.client,self.project,self.board,'project',
                               [self.doc] if docs is None else docs,self.output,approve)

    def test_snapshot_excludes_private_history_and_user_remote(self):
        self.prepare()
        history = self.root/'.doitqa'
        lh.git(history,'remote','add','custom','https://example.invalid/example.git')
        before = lh.head(history)
        def accept(summary):
            self.assertEqual(summary['documents'][0]['sha256'],lh.sha(b'current'))
            self.assertEqual(summary['destination'],str(self.output))
            return True
        with patch.object(lh.subprocess,'run',wraps=lh.subprocess.run) as process:
            with self.assertRaises(lh.UnsafeWorkspace):
                self.publish(b'old')
            result = self.run_export(approve=accept)
            self.assertTrue(process.called)
            for call in process.call_args_list:
                self.assertNotIn('push',call.args[0])
        self.assertEqual(result,dict(status='exported',count=1,sha256=lh.sha(self.output.read_bytes())))
        self.assertEqual(lh.head(history),before)
        self.assertEqual(lh.git(history,'remote'),b'custom\n')
        self.assertEqual(self.path.read_bytes(),b'unsent')
        copy = self.output.parent/'check'
        copy.mkdir(mode=0o700)
        lh.git(copy,'init','--template=','--initial-branch=doitqa')
        lh.git(copy,'bundle','verify',str(self.output))
        out = lh.git(copy,'bundle','unbundle',str(self.output)).splitlines()
        self.assertEqual(len(out),1)
        commit, ref = out[0].decode().split()
        self.assertEqual(ref,'refs/heads/doitqa')
        self.assertEqual(lh.git(copy,'rev-list','--parents',commit).decode().strip(),commit)
        self.assertEqual(lh.git(copy,'ls-tree','-r','--name-only',commit).decode().strip(),self.doc+'.md')
        self.assertEqual(lh.git(copy,'cat-file','blob',commit+':'+self.doc+'.md'),b'current')
        objects = lh.git(copy,'cat-file','--batch-all-objects','--batch-check=%(objecttype)').splitlines()
        self.assertEqual(sorted(objects),[b'blob',b'commit',b'tree'])

    def test_multiple_selection_and_cancel(self):
        self.prepare()
        self.assertEqual(self.run_export(approve=lambda _:False),dict(status='held'))
        self.assertFalse(self.output.exists())
        self.assertEqual(self.run_export([self.doc,self.other])['count'],2)

    def test_reject_existing_managed_or_duplicate(self):
        self.prepare()
        for docs in [[],[self.doc,self.doc],[self.doc,str(uuid4())]]:
            with self.assertRaises(lh.UnsafeWorkspace):
                self.run_export(docs)
        self.output.write_bytes(b'existing')
        with self.assertRaises(lh.UnsafeWorkspace):
            self.run_export()
        self.assertEqual(self.output.read_bytes(),b'existing')
        self.output=self.root/'.doitqa'/'nested.bundle'
        with self.assertRaises(lh.UnsafeWorkspace):
            self.run_export()

    def test_change_or_revocation_after_approval_never_publishes(self):
        self.prepare()
        for changed in [dict(allowed=False),dict(changes=dict(edit_revision=2)),
                        dict(changes=dict(scopes=[])),dict(changes=dict(local_copy_allowed=False))]:
            self.client.bundle.side_effect = [self.publish(b'ok',raw=True),self.publish(b'ok',raw=True),
                                              self.publish(b'ok',raw=True,**changed)]
            with self.assertRaises(lh.UnsafeWorkspace):
                self.run_export()
            self.assertEqual(list(self.output.parent.iterdir()),[])

    def test_recheck_account_and_block_parent_repository(self):
        self.prepare()
        def disconnect(_):
            # A pending confirmation must not block a concurrent revocation.
            with lh.exclusive(self.root/'.doitqa'):
                pass
            self.client.authorize.side_effect=lh.UnsafeWorkspace()
            return True
        with patch.object(exporter,'pack',side_effect=AssertionError),self.assertRaises(lh.UnsafeWorkspace):
            self.run_export(approve=disconnect)
        (self.output.parent/'.git').mkdir()
        with self.assertRaises(lh.UnsafeWorkspace):
            exporter.destination(self.root,self.output)
        self.assertFalse(self.output.exists())

    def test_private_folder_only_and_bare_repository_ancestors(self):
        self.prepare()
        parent = self.output.parent
        lh.git(parent, 'init', '--bare', '--template=', '--quiet')
        nested = parent/'nested'
        nested.mkdir(mode=0o700)
        for folder in [parent,nested]:
            self.output=folder/'private.bundle'
            with patch.object(exporter,'pack',side_effect=AssertionError),self.assertRaises(lh.UnsafeWorkspace):
                self.run_export()
            self.assertFalse(self.output.exists())

    def test_windows_drive_and_stream_names(self):
        exporter.windows_location('C:/private/selected.bundle')
        for path in ['//server/share/doc.bundle', '//?/UNC/host/share/doc.bundle',
                     'C:/private/file:secret.bundle', 'C:relative.bundle']:
            with self.assertRaises(lh.UnsafeWorkspace):
                exporter.windows_location(path)

    def test_real_terminal_requires_exact_confirmation(self):
        import io
        self.prepare()
        for terminal, answer in [(False,'0123abcd'),(True,'wrong'),(True,''),(True,'0123abcd')]:
            stdin, stderr = io.StringIO(answer+'\n'), io.StringIO()
            with patch.object(exporter.sys,'stdin',stdin), patch.object(exporter.sys,'stderr',stderr), \
                 patch.object(stdin,'isatty',return_value=terminal),patch.object(stderr,'isatty',return_value=True), \
                 patch.object(exporter.secrets,'token_hex',return_value='0123abcd'):
                if terminal:
                    result=self.run_export(approve=exporter.confirm)
                    self.assertEqual(result['status'],'exported' if answer=='0123abcd' else 'held')
                else:
                    with self.assertRaises(lh.UnsafeWorkspace):
                        self.run_export(approve=exporter.confirm)
            self.assertEqual(self.output.exists(),terminal and answer=='0123abcd')

    def test_mapped_drive_blocked_before_file_probe(self):
        from pathlib import PureWindowsPath
        self.prepare()
        from types import SimpleNamespace
        with patch.object(exporter,'os',SimpleNamespace(name='nt')),patch.object(exporter,'windows_drive_type',return_value=4), \
             patch.object(lh,'exists',side_effect=AssertionError),patch.object(exporter,'pack',side_effect=AssertionError):
            for name in ['Z:/private/out.bundle', '//server/share/out.bundle']:
                self.output=PureWindowsPath(name)
                with self.assertRaises(lh.UnsafeWorkspace):
                    self.run_export()
            self.client.bundle.assert_not_called()

    def test_windows_permission_probe(self):
        import ctypes
        from types import SimpleNamespace
        self.prepare()
        def locate(buf, size):
            buf.value=str(self.root)
            return len(buf.value)
        report=b'S-1-5-21-42\nS-1-5-21-42\nS-1-5-21-42|3|0\n'
        with patch.object(ctypes,'windll',create=True) as dll, patch('subprocess.run') as run, \
             patch.object(exporter,'os',SimpleNamespace(name='nt')),patch.object(exporter,'local_drive'), \
             patch.object(exporter,'pack',side_effect=AssertionError):
            locate_api=dll.kernel32.GetSystemDirectoryW
            locate_api.return_value=0
            with self.assertRaises(lh.UnsafeWorkspace):
                self.run_export()
            run.assert_not_called()
            locate_api.side_effect=locate
            run.return_value=SimpleNamespace(returncode=0,stdout=report)
            exporter.windows_private(self.output.parent)
            self.assertEqual(run.call_args.kwargs['input'],str(self.output.parent).encode())
            for code,data in [(1,report),(0,b'\xff'),(0,report+b'bad')]:
                run.return_value=SimpleNamespace(returncode=code,stdout=data)
                with self.assertRaises(lh.UnsafeWorkspace):
                    self.run_export()
            self.assertEqual(run.call_count,4)
            self.client.bundle.assert_not_called()
            self.assertEqual(list(self.output.parent.iterdir()),[])

    def test_windows_acl_fail_closed(self):
        user=b'S-1-5-21-42'
        prefix=user+b'\n'+user+b'\n'
        good=prefix+user+b'|3|0\r\nS-1-5-18|3|0\r\n'
        exporter.private_rules(good)
        for report in [b'',prefix,good+b'S-1-1-0|3|0',user+b'\nS-1-5-18\n'+user+b'|3|0',
                       prefix+user+b'|1|0',prefix+user+b'|3|1']:
            with self.assertRaises(lh.UnsafeWorkspace):
                exporter.private_rules(report)

    def test_new_head_after_approval_stops_before_packing(self):
        self.prepare()
        self.client.bundle.side_effect=[self.publish(b'approved',raw=True),
                                        self.publish(b'new',raw=True),self.publish(b'new',raw=True)]
        with patch.object(exporter,'pack',side_effect=AssertionError),self.assertRaises(lh.UnsafeWorkspace):
            self.run_export()
        self.assertFalse(self.output.exists())

    def test_private_path_boundaries(self):
        import os
        self.prepare()
        parent = self.output.parent
        other = parent/'workspace'
        (other/'.doitqa').mkdir(parents=True)
        inside = other/'inside'
        inside.mkdir(mode=0o700)
        quarantine=parent/'.doitqa-history-quarantine'
        quarantine.mkdir(mode=0o700)
        forbidden = [self.root,inside,quarantine]
        if os.name=='posix':
            public=parent/'public'
            public.mkdir()
            public.chmod(0o755)
            alias=parent/'alias'
            alias.symlink_to(parent,target_is_directory=True)
            forbidden.extend([public,alias])
        for folder in forbidden:
            with self.subTest(folder=folder), self.assertRaises(lh.UnsafeWorkspace):
                self.output=folder/'new.bundle'
                with patch.object(exporter,'pack',side_effect=AssertionError):
                    self.run_export()
            self.client.bundle.assert_not_called()
            self.assertFalse((folder/'new.bundle').exists())
        self.assertEqual(list(quarantine.iterdir()),[])

    def test_no_cache_or_out_of_scope_approval(self):
        import os
        self.prepare()
        self.client.bundle.side_effect=lambda *_: self.publish(b'current',raw=True,changes=dict(scopes=[]))
        approve=Mock()
        with self.assertRaises(lh.UnsafeWorkspace):
            self.run_export(approve=approve)
        approve.assert_not_called()
        self.client.bundle.side_effect=lambda *_: self.publish(b'current',raw=True)
        self.run_export()
        self.assertEqual(len(self.client.bundle.call_args_list),4)
        self.assertTrue(all(call.args[1]=={} for call in self.client.bundle.call_args_list))
        if os.name=='posix':
            self.assertEqual(self.output.stat().st_mode & 0o777,0o600)

    def test_hold_stops_cli_before_reading_documents(self):
        import managed_device
        self.prepare()
        self.client.register.return_value=[dict(action='hold')]
        argv=['reference_export.py','--account',self.account,'--project',self.project,'--board',self.board,
              '--scope','all','--document',self.doc,'--output',str(self.output)]
        with patch.object(exporter.sys,'argv',argv),patch.object(exporter.os,'umask'), \
             patch.object(managed_device,'Device',return_value=self.client),patch.object(exporter,'export',return_value={}) as publish:
            with self.assertRaises(lh.UnsafeWorkspace):
                exporter.main()
        publish.assert_not_called()
        self.client.bundle.assert_not_called()
        self.assertFalse(self.output.exists())
