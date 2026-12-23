from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

import local_history as lh
import managed_device as device
import revision_client as rc
import revision_store as store


class IsolatedRevisionCommand(unittest.TestCase):
    def test_isolated_entry_from_unenrolled_workspace(self):
        with TemporaryDirectory() as folder:
            args = [sys.executable, '-I', '-B', str(Path(rc.__file__).resolve()), '--kind', 'task']
            for key in ('account', 'project', 'board', 'item', 'revision', 'base'):
                args.extend(['--' + key, str(uuid4())])
            result = subprocess.run(args, cwd=folder, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b'')
            self.assertIn('등록된 작업 공간이 없습니다.', result.stderr.decode())
            self.assertEqual(list(Path(folder).iterdir()), [])


def uid():
    return str(uuid4())


@unittest.skipUnless(os.name == 'posix', 'POSIX storage')
class ClientTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = Path(tmp.name).resolve()
        for ctx in (patch.object(device.connect,'HOME',str(workspace)),
                    patch.object(device.connect,'BASE','https://example.invalid')):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.client = device.Device(workspace,uid())
        self.client.id = uid()
        self.client._response = self.response
        with lh.history(workspace,self.client.binding) as (root,_,_):
            self.client.verify_workspace(root,initial=True)
        self.root = root
        self.project,self.board,self.item,self.rev,self.base = [uid() for _ in range(5)]
        self.row = dict(project_id=self.project,board_id=self.board,action='active',
                        operation_id=None,generation=None,policy_prefix='1/v1/true/true/')
        self.rows = []
        self.offers = []
        self.acks = []
        self.failure = None
        self.bodies = {self.rev:'가\r\n',self.base:'가\n'}
        self.enabled = True
        self.online = False

    def response(self, req):
        action = req['action']
        if action == 'poll':
            return dict(purge_directives=[])
        if action == 'revision_directives_v2':
            return dict(enabled=self.enabled,revision_directives=[r.copy() for r in self.rows])
        if action == 'revision_ack_v2':
            self.assertEqual(self.files(),[])
            self.acks.append(req)
            self.row['action']='acknowledged'
            return {}
        if action == 'revision_confirm_v2':
            if self.failure:
                raise self.failure
            self.assertEqual(req['read_id'],self.info['read_id'])
            return dict(self.info,status='confirmed')
        self.assertEqual(action,'revision_read_v2')
        self.rows=[self.row]
        self.info=dict(read_id=uid(),project_id=self.project,board_id=self.board,
                       expires_at=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat())
        sides,parts=[],[]
        self.offers.append([o['revision'] for o in req['offers']])
        for rev in [req['revision']]+([req['base']] if 'base' in req else []):
            hit = rev in self.offers[-1] and not self.online
            raw = self.bodies[rev].encode()
            parts.append(dict(version=dict(revision=rev),body=None if hit else self.bodies[rev]))
            sides.append(dict(hit=hit,revision=rev,proof_id=uid(),policy_revision=self.row['policy_prefix']+'kr/1',
                              digest=lh.sha(raw),bytes=len(raw),expires_at=self.info['expires_at']))
        if len(parts)>1:
            parts[0]['base']=parts[1]
        return dict(self.info,status='online' if self.online else 'prepared',sides=sides,data=parts[0])

    def read(self,base=None):
        return rc.read(self.client,self.project,self.board,'task',self.item,self.rev,base)

    def files(self):
        return list(store.inventory(self.root))

    def test_only_server_confirmed_hits_refresh_eviction_order(self):
        with patch.object(store, 'mark_used', wraps=store.mark_used) as used:
            self.read()
            used.assert_not_called()
            self.read()
            used.assert_called_once_with(self.client,self.project,self.board,'task',self.item,self.rev)
            used.reset_mock()
            self.failure=HTTPError('',409,'',{},BytesIO(lh.encode(dict(error='busy'))))
            with self.assertRaises(HTTPError):
                self.read()
            used.assert_not_called()

    def test_mixed_then_pair(self):
        self.assertEqual(self.read()['body'],self.bodies[self.rev])
        self.assertTrue(self.read(self.base)['body_changed'])
        self.assertEqual(self.read(self.base)['base']['body'],self.bodies[self.base])
        self.assertEqual(self.offers,[[],[self.rev],[self.rev,self.base]])
        self.assertEqual(len(self.files()),2)

    def test_temporary_failure_and_revocation(self):
        self.failure=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.read()
        self.assertFalse(self.files())
        self.failure=None
        self.read()
        for code in ('busy','revision_changed'):
            self.failure=HTTPError('',409,'',{},BytesIO(lh.encode(dict(error=code))))
            with self.assertRaises(HTTPError):
                self.read()
            self.assertEqual(len(self.files()),int(code=='busy'))

    def test_policy_and_incomplete_write(self):
        self.read()
        path,=self.files()
        lh.put(path.parent/'.writing-aa',b'partial')
        self.row['policy_prefix']='2/v1/true/true/'
        rc.synchronize(self.client)
        self.assertFalse(self.files())
        self.read()
        self.online=True
        self.assertEqual(self.read()['body'],self.bodies[self.rev])
        self.assertFalse(self.files())

    def test_hold_and_retirement(self):
        self.read()
        rc.retire(self.root,self.client.binding)
        self.row['action']='hold'
        with self.assertRaises(lh.UnsafeWorkspace):
            rc.synchronize(self.client)
        self.assertTrue(self.files())
        self.row['action']='active'
        rc.synchronize(self.client)
        self.assertFalse(self.files())

    def test_disabled_then_no_git_purge(self):
        self.read()
        self.enabled=False
        self.row.update(action='disabled',policy_prefix=None)
        rc.synchronize(self.client)
        self.assertFalse(self.files())
        self.assertFalse(self.acks)
        self.row.update(action='purge',operation_id=uid(),generation=7)
        (self.root/'.git').rename(self.root/'offline')
        with patch.object(lh,'git_program',return_value=None):
            rc.synchronize(self.client)
        self.assertEqual(self.acks,[dict(action='revision_ack_v2',account=self.client.account,
            device_id=self.client.id,project_id=self.project,board_id=self.board,
            operation_id=self.row['operation_id'],generation=7)])

    def test_interrupted_rotation_and_purge(self):
        self.read()
        binding=self.client.binding
        marker=self.root/('.revision-retire-'+binding)
        lh.put(marker,binding.encode())
        self.row['action']='hold'
        with self.assertRaises(lh.UnsafeWorkspace):
            rc.synchronize(self.client)
        self.assertFalse((self.root/'revision-cache'/binding).exists())
        self.assertTrue((self.root/'revision-cache'/('.retired-'+binding)).exists())
        self.row.update(action='purge',operation_id=uid(),generation=4,policy_prefix=None)
        rc.synchronize(self.client)
        self.assertFalse(self.files())
        self.assertFalse(marker.exists())
        self.assertEqual(len(self.acks),1)

    def test_generation_changed_before_delete(self):
        self.read()
        self.row.update(action='purge',operation_id=uid(),generation=4,policy_prefix=None)
        old=rc.directives(self.client)
        self.row['generation']=5
        with patch.object(rc,'directives',side_effect=[old,rc.directives(self.client)]):
            with self.assertRaises(lh.UnsafeWorkspace):
                rc.synchronize(self.client)
        self.assertTrue(self.files())
        self.assertFalse(self.acks)

    def test_no_stamp_completed_only(self):
        self.rows=[self.row]
        self.row.update(action='purged',generation=7,operation_id=uid(),policy_prefix=None)
        (self.root/('.device-'+self.client.binding)).unlink()
        rc.synchronize(self.client)
        self.row['action']='purge'
        with self.assertRaises(lh.UnsafeWorkspace):
            rc.synchronize(self.client)
        self.assertFalse(self.acks)
