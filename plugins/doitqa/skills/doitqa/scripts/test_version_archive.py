import copy
import hashlib
import io
import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import version_archive as archive


class Archive(unittest.TestCase):
    def setUp(self):
        self.user, self.item, self.first, self.second = [str(uuid4()) for _ in range(4)]
        self.args = ['--account', self.user, '--kind', 'task', '--item', self.item]
        self.pages = self.fixture('task')

    def fixture(self, kind):
        ids = [self.first, self.second]
        manifest = json.dumps([kind, self.item, self.user, ids], separators=(',', ':'))
        snapshot = hashlib.sha256(manifest.encode()).hexdigest()
        def page(rev, body, cursor):
            actions = [] if kind == 'reference' else ['archive']
            if body is not None:
                actions += ['read', 'download']
            v = dict(kind=kind, item_id=self.item, revision=rev, actions=actions,
                     available=body is not None, codec='expired' if body is None else 'markdown',
                     alias='v1', ordinal=1, saved_at=None, actor=self.user, actor_name=None,
                     previous_revision=None, restored_from=None, reason=None, protected=False,
                     current=body is not None, protection_reasons=[],
                     local_resolution=None, bytes=None if body is None else len(body.encode()),
                     digest=None if body is None else hashlib.sha256(body.encode()).hexdigest())
            return dict(snapshot=snapshot, entry=dict(version=v, body=body), next_cursor=cursor)
        return [page(self.first, '본문\r\n🐈', self.second), page(self.second, None, None)]

    def run_cli(self, pages, success=False):
        out, err = Mock(buffer=io.BytesIO()), io.StringIO()
        with patch.object(archive.connect, 'access_token', return_value='synthetic'), \
             patch.object(archive.connect, 'call', side_effect=pages) as call, \
             patch.object(archive.sys, 'stdout', out), patch.object(archive.sys, 'stderr', err):
            code = archive.main(self.args)
        self.assertEqual(code, 0 if success else 1)
        if success:
            self.assertEqual(json.loads(out.buffer.getvalue()), dict(versions=[p['entry'] for p in pages]))
            self.assertEqual(err.getvalue(), '')
        else:
            self.assertEqual(out.buffer.getvalue(), b'')
            self.assertNotIn('본문', err.getvalue())
        return call

    def test_scope_cursor_and_connection(self):
        for kind in archive.KINDS:
            with self.subTest(kind=kind):
                self.args[3] = kind
                pages = self.fixture(kind)
                calls = self.run_cli(pages, True).call_args_list
                query = dict(kind=kind, item_id=self.item)
                self.assertEqual(calls[0].args, ('export_versions', query))
                self.assertEqual(calls[1].args, ('export_versions', dict(query, snapshot=pages[0]['snapshot'], cursor=self.second)))
                for c in calls:
                    self.assertTrue(c.kwargs['result_only'])
                    self.assertEqual(c.kwargs['verified_connection'], hashlib.sha256(b'synthetic').hexdigest())

    def test_discard_interrupted_or_changed_archive_and_restart(self):
        for failure in [TimeoutError(), ValueError('version_archive_changed 본문'), {}, None]:
            self.run_cli([self.pages[0], failure])
        self.run_cli(self.pages, True)

    def test_reject_inconsistent_history(self):
        for mutate in [
            lambda p: p[1]['entry']['version'].update(body='expired'),
            lambda p: p[0]['entry']['version'].update(reference_details={}),
            lambda p: p[1]['entry']['version'].update(reason={'body': 'expired'}),
            lambda p: p[0]['entry']['version'].pop('actor'),
            lambda p: p[0]['entry'].update(base=p[1]['entry']),
            lambda p: p[0]['entry'].update(reference={'attachments': []}),
            lambda p: p[0]['entry']['version'].update(actor=str(uuid4()), local_resolution={'source': 'local'}),
            lambda p: p[0]['entry']['version'].update(actor=None, local_resolution={'source': 'local'}),
            lambda p: p[0]['entry']['version'].update(codec=None),
            lambda p: p[0]['entry']['version'].update(bytes=1),
            lambda p: p[0]['entry'].update(body='different'),
            lambda p: p[0]['entry']['version'].update(digest='0'*64),
            lambda p: p[0]['entry'].update(body='본문\r\n🐕'),
            lambda p: p[1]['entry']['version'].update(bytes=0),
            lambda p: p[1]['entry']['version'].update(local_resolution={'source': 'local'}),
            lambda p: p[1]['entry']['version'].update(digest='0'*64),
            lambda p: p[1]['entry'].update(reference={'attachments': []}),
            lambda p: p[1]['entry']['version'].update(actions=['download', 'archive']),
            lambda p: p[0].update(next_cursor=None),
            lambda p: p[0].pop('next_cursor'),
            lambda p: p[0].update(next_cursor=self.first),
            lambda p: p[1].update(snapshot='0'*64),
            lambda p: p[1]['entry']['version'].update(kind='case'),
            lambda p: p[1]['entry']['version'].update(item_id=str(uuid4())),
            lambda p: p[1]['entry']['version'].update(revision=self.first),
            lambda p: p[1]['entry']['version'].update(revision=str(uuid4())),
            lambda p: p[1]['entry'].update(body='expired'),
            lambda p: p[0]['entry']['version'].update(actions=['archive']),
            lambda p: p[1]['entry']['version'].update(actions=[]),
        ]:
            pages = copy.deepcopy(self.pages)
            mutate(pages)
            self.run_cli(pages)

    def test_account_mismatch(self):
        self.args[1] = str(uuid4())
        self.run_cli(self.pages)

    def test_real_connector_stops_before_sending_second_page_after_account_change(self):
        def response(value):
            stream = io.BytesIO(json.dumps(value).encode())
            stream.headers = {}
            return stream
        opener = Mock()
        opener.open.side_effect = [
            response({'result': {}}), response({}),
            response({'result': {'content': [{'type': 'text', 'text': json.dumps(self.pages[0])}]}}),
        ]
        out = Mock(buffer=io.BytesIO())
        with patch.object(archive.connect, 'access_token', side_effect=['first', 'first', 'changed']), \
             patch.object(archive, 'build_opener', return_value=opener), \
             patch.object(archive.sys, 'stdout', out), patch.object(archive.sys, 'stderr', io.StringIO()):
            self.assertEqual(archive.main(self.args), 1)
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(out.buffer.getvalue(), b'')

    def test_connection_changes_during_final_page(self):
        out = Mock(buffer=io.BytesIO())
        with patch.object(archive.connect, 'access_token', side_effect=['first', 'changed']), \
             patch.object(archive.connect, 'call', side_effect=self.pages), \
             patch.object(archive.sys, 'stdout', out), patch.object(archive.sys, 'stderr', io.StringIO()):
            self.assertEqual(archive.main(self.args), 1)
        self.assertEqual(out.buffer.getvalue(), b'')

    def test_authors_own_resolution_retained(self):
        self.pages[0]['entry']['version'].update(actor=self.user, local_resolution={'source': 'local'})
        self.run_cli(self.pages, True)
