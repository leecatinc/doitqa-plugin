import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import revision_store as store
import local_history as lh


def uid():
    return str(uuid4())


@unittest.skipUnless(os.name == 'posix', 'private POSIX storage')
class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / '.doitqa'
        root.mkdir(mode=0o700)
        self.client = SimpleNamespace(root=root, account=uid(), id=uid(), origin='https://example.invalid',
                                      binding=lh.sha(b'test'))
        self.args = self.client, uid(), uid(), 'task', uid()
        self.body = '한글\r\nunchanged\n'
        raw = self.body.encode()
        self.side = dict(revision=uid(), proof_id=uid(), digest=lh.sha(raw), bytes=len(raw),
                         policy_revision='alpha', expires_at=(datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat())

    def save(self):
        return store.install(*self.args, self.side, self.body, lambda *_: True)

    def get(self):
        return store.candidate(*self.args, self.side['revision'])

    def test_byte_equivalence_and_corruption(self):
        self.assertTrue(self.save())
        self.assertEqual(self.get()[1], self.body)
        path, = store.inventory(self.client.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        path.write_bytes(path.read_bytes()[:-1] + b'!')
        self.assertIsNone(self.get())
        self.assertTrue(self.save())
        self.client.id = uid()
        self.assertIsNone(self.get())

    def test_confirmed_use_changes_eviction_order_only(self):
        self.assertTrue(self.save())
        original, = store.inventory(self.client.root)
        saved = original.read_bytes()
        second = dict(self.side,revision=uid())
        third = dict(self.side,revision=uid())
        self.assertTrue(store.install(*self.args,second,self.body,lambda *_:True))
        other, = set(store.inventory(self.client.root)) - {original}
        os.utime(original,(1,1))
        os.utime(other,(2,2))
        store.mark_used(*self.args,self.side['revision'])
        self.assertEqual(saved,original.read_bytes())
        with patch.object(store,'LIMIT',2*len(saved)):
            self.assertTrue(store.install(*self.args,third,self.body,lambda *_:True))
        self.assertFalse(other.exists())
        self.assertEqual(saved,original.read_bytes())
        self.assertIsNotNone(store.candidate(*self.args,third['revision']))

    def test_temporary_space_and_obligation(self):
        self.assertTrue(self.save())
        path, = store.inventory(self.client.root)
        with patch.object(store, 'LIMIT', path.stat().st_size + 1):
            self.assertFalse(store.install(*self.args,self.side,self.body,lambda *_:False))
            self.assertEqual(self.get()[1], self.body)
            self.assertTrue(self.save())
        scratch = path.parent/'.writing-ab'
        lh.put(scratch,b'x')
        store.discard(*self.args[:3])
        self.assertEqual(list(store.inventory(self.client.root)), [])

    def test_refuse_links_and_loose_modes(self):
        self.save()
        path, = store.inventory(self.client.root)
        path.chmod(0o644)
        with self.assertRaises(lh.UnsafeWorkspace):
            self.get()
        path.chmod(0o600)
        target = self.client.root/'draft'
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(lh.UnsafeWorkspace):
            store.discard(*self.args[:3])
        self.assertTrue(target.exists())

    def test_discard_only_selected_board(self):
        self.assertFalse(store.valid_id('invalid'))
        self.save()
        path, = store.inventory(self.client.root)
        other = path.parent.parent/'invalid'
        other.symlink_to(self.client.root)
        store.discard(*self.args[:3])
        self.assertFalse(path.exists())
        self.assertTrue(other.is_symlink())

    def test_denied_install_preserves_existing_files(self):
        self.save()
        path, = store.inventory(self.client.root)
        board = uid()
        with patch.object(store,'LIMIT',path.stat().st_size+1):
            self.assertFalse(store.install(self.client,self.args[1],board,*self.args[3:],self.side,self.body,
                                           lambda p,b:b!=board))
        self.assertTrue(path.exists())
        self.assertIsNone(store.folder(self.client,self.args[1],board))

    def test_restrictive_umask(self):
        old = os.umask(0o277)
        try:
            self.assertTrue(self.save())
            self.assertEqual(self.get()[1], self.body)
        finally:
            os.umask(old)

    def test_no_install_when_expired_or_oversized(self):
        with patch.object(store,'LIMIT',2):
            self.assertFalse(self.save())
        self.side['expires_at']='2000-01-01T00:00:00Z'
        self.assertFalse(self.save())
        self.assertIsNone(self.get())
