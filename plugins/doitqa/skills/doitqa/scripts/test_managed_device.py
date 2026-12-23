import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, MagicMock
from uuid import uuid4

import managed_device as d


class ManagedDeviceTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.home = self.directory/'private'
        self.home.mkdir(mode=0o700)
        self.account, self.device = str(uuid4()), str(uuid4())
        self.origin = 'https://qa.invalid'
        for context in [patch.object(d.connect,'HOME',str(self.home)),
                        patch.object(d.connect,'BASE',self.origin),
                        patch.object(d.connect,'access_token',return_value='fixture')]:
            context.start()
            self.addCleanup(context.stop)
        self.client = d.Device(self.directory,self.account)
        self.client.transport = MagicMock()

    def response(self, **changes):
        row = dict(account=self.account, device_id=self.device, purge_directives=[])
        row.update(changes)
        res = io.BytesIO(json.dumps(row).encode())
        res.status = 200
        res.url = self.origin + '/api/managed-copies'
        self.client.transport.open.return_value = res

    def test_reconnect_after_account_check_blocks_mcp_before_send(self):
        self.response()
        self.client.register()
        item, operation = str(uuid4()), str(uuid4())
        args = dict(operation_id=operation)
        self.client.transport.open.reset_mock()
        with patch.object(d.connect, 'MCP', self.origin+'/mcp'), patch.object(
                d.connect, 'access_token', return_value='another-connection'):
            for request in (lambda: self.client.edit_reference(args),
                            lambda: self.client.reference_receipt(item, operation),
                            lambda: self.client.reference_link(item, operation),
                            lambda: self.client.publish_execution('run', args),
                            lambda: self.client.publish_execution('result', args)):
                with self.assertRaisesRegex(ValueError, 'connection changed'):
                    request()
            self.client.transport.open.assert_not_called()
            self.response(account=str(uuid4()))
            with self.assertRaises(d.lh.UnsafeWorkspace):
                self.client.register()
            self.client.transport.open.reset_mock()
            with self.assertRaisesRegex(ValueError, 'connection changed'):
                self.client.edit_reference(args)
            self.client.transport.open.assert_not_called()

    def test_reverified_same_account_sends_one_edit(self):
        self.response()
        self.client.register()
        self.client.transport.open.reset_mock()
        def reply(data):
            response = io.BytesIO(json.dumps(data).encode())
            response.headers = {}
            return response
        self.client.transport.open.side_effect = [
            reply({}), reply({}), reply(dict(result=dict(content=[dict(text='{}')])))]
        with patch.object(d.connect, 'MCP', self.origin+'/mcp'), patch.object(
                d.connect, 'access_token', side_effect=['fixture']) as current:
            with d.lh.history(self.directory,self.client.binding) as (root,_,_):
                self.client.verify_workspace(root,initial=True)
                self.assertEqual(self.client.edit_reference(dict(operation_id=str(uuid4()),local_policy='v1')), {})
            current.assert_called_once()
        calls = [json.loads(c[0][0].data) for c in self.client.transport.open.call_args_list]
        self.assertEqual([c['method'] for c in calls],
                         ['initialize', 'notifications/initialized', 'tools/call'])
        self.assertEqual(calls[-1]['params']['name'], 'edit_ai_reference')
        requests=[c[0][0] for c in self.client.transport.open.call_args_list]
        for req in requests[:-1]:
            self.assertIsNone(req.get_header('X-doitqa-device'))
        self.assertEqual(requests[-1].get_header('X-doitqa-device'), self.client.key)
        self.assertEqual(requests[-1].get_header('X-doitqa-revision-cache'), '2')
        self.assertNotIn(self.client.key.encode(),requests[-1].data)

    def test_managed_publications_require_marker_and_original_key(self):
        self.response()
        self.client.register()
        def response():
            value=io.BytesIO(b'{"result":{"content":[{"text":"{}"}]}}')
            value.headers={}
            return value
        with patch.object(d.connect,'MCP',self.origin+'/mcp'), d.lh.history(
                self.directory,self.client.binding) as (root,_,_):
            self.client.verify_workspace(root,initial=True)
            for kind in ('run','result'):
                args=dict(operation_id=str(uuid4()))
                self.client.transport.open.side_effect=[response(),response()]
                with self.assertRaises(d.lh.UnsafeWorkspace):
                    self.client.publish_execution(kind,args)
                args['local_reason']='approved'
                self.client.transport.open.side_effect=[response(),response(),response()]
                self.assertEqual(self.client.publish_execution(kind,args),{})
                request=self.client.transport.open.call_args[0][0]
                self.assertEqual(request.get_header('X-doitqa-device'),self.client.key)
                self.assertEqual(request.get_header('X-doitqa-revision-cache'),'2')
            d.key_path(self.directory,self.account).unlink()
            self.client.transport.open.side_effect=[response(),response()]
            with self.assertRaises(d.lh.UnsafeWorkspace):
                self.client.publish_execution('run',args)

    def test_binding(self):
        key=self.client.key
        self.assertEqual(key,d.device_key(self.directory,self.account))
        self.assertNotEqual(key,d.device_key(self.directory,str(uuid4())))
        other=self.directory/'other'
        other.mkdir(mode=0o700)
        self.assertNotEqual(key,d.device_key(other,self.account))
        with patch.object(d.connect,'BASE','https://other.invalid'):
            self.assertNotEqual(key,d.device_key(self.directory,self.account))
            with self.assertRaises(ValueError):
                self.client.register()
        self.client.transport.open.assert_not_called()

    def test_execution_draft_binds_head_scope_and_content(self):
        self.response()
        self.client.register()
        project,board,item,head=[str(uuid4()) for _ in range(4)]
        for kind,scope,data in [('run','run_memo','{"memo":"메모"}'),
                                ('result','result_correction','{"note":"ok","verdict":"hold"}')]:
            response=dict(account=self.account,device_id=self.device,project=project,board=board,
                          kind=kind,id=item,work_scope=scope,editable=True,ordinary_shared=True,
                          version=head,edit_revision=head,codec='json',policy_revision='v1/true/true',
                          local_copy_allowed=True,local_history_allowed=True,temp_copy_ttl=3600,
                          attachment_refs=[],ai_auto_apply_allowed=False,purge_directives=[],sha256=d.lh.sha(data.encode()),content=data)
            def fetch(**changes):
                res=io.BytesIO(json.dumps(dict(response,**changes)).encode())
                res.status=200
                res.url=self.origin+'/api/managed-copies'
                self.client.transport.open.return_value=res
                return self.client.execution_draft(project,board,kind,item,head)
            row,content=fetch()
            self.assertEqual(content,data.encode())
            self.assertEqual(row['binding'],self.client.binding)
            self.assertNotIn('content',row)
            for key in ('account','device_id','project','board','id','version','edit_revision'):
                with self.assertRaises(d.lh.UnsafeWorkspace):
                    fetch(**{key:str(uuid4())})
            temporary=dict(local_history_allowed=False,policy_revision='v1/true/false')
            self.assertFalse(fetch(**temporary)[0]['local_history_allowed'])
            for altered in [dict(temp_copy_ttl=True),dict(temp_copy_ttl=0),dict(temp_copy_ttl=3601),
                            dict(attachment_refs=[{}]),dict(ai_auto_apply_allowed=True),
                            dict(purge_directives=[dict(action='hold',operation_id=str(uuid4()),project_id=project,board_id=board)]),
                            dict(content='{}'),dict(ordinary_shared=False),dict(local_history_allowed=False),
                            dict(local_copy_allowed=False),dict(actor='other'),dict(codec='md')]:
                with self.assertRaises(d.lh.UnsafeWorkspace):
                    fetch(**altered)

    def test_editor_requires_integer_revision_and_explicit_scope(self):
        self.response()
        self.client.register()
        project,board,item,head=[str(uuid4()) for _ in range(4)]
        text='{"title":"Title","body":null}'
        row=dict(project=project,board=board,kind='task',id=item,work_scope='editor_body',
                 editable=True,ordinary_shared=True,version=head,edit_revision=2,codec='json',
                 policy_revision='v1/true/true',local_copy_allowed=True,local_history_allowed=True,
                 temp_copy_ttl=3600,attachment_refs=[],ai_auto_apply_allowed=False,
                 sha256=d.lh.sha(text.encode()),content=text)
        def read(**changes):
            self.response(**dict(row,**changes))
            return self.client.execution_draft(project,board,'task',item,head,edit_revision=2)
        self.assertEqual(read()[1],text.encode())
        request=json.loads(self.client.transport.open.call_args.args[0].data)
        self.assertEqual((request['action'],request['edit_revision']),('editor_draft',2))
        for wrong in (dict(edit_revision=3),dict(edit_revision=True),dict(work_scope='run_memo'),
                      dict(attachment_refs=[{'id':str(uuid4())}]),dict(kind='document')):
            with self.assertRaises(d.lh.UnsafeWorkspace):
                read(**wrong)

    def test_scenario_checkout_wire_contract_including_initial_case_zero(self):
        self.response()
        self.client.register()
        project,board,item,head=[str(uuid4()) for _ in range(4)]
        for kind,scope,number,fields in [
                ('case','case_markdown',0,dict(body_markdown='문장\r\n')),
                ('request','request_body',1,dict(body=None)),
                ('scenario','scenario_structure',None,dict(case_ids=[item]))]:
            raw=d.lh.encode(dict(title='Test',**fields))
            self.response(project=project,board=board,kind=kind,id=item,version=head,
                          edit_revision=number if number is not None else head,codec='json',
                          editable=True,ordinary_shared=True,policy_revision='v1/true/true',
                          local_copy_allowed=True,local_history_allowed=True,temp_copy_ttl=3600,
                          attachment_refs=[],ai_auto_apply_allowed=False,work_scope=scope,
                          content=raw.decode(),sha256=d.lh.sha(raw))
            self.assertEqual(self.client.execution_draft(project,board,kind,item,head,edit_revision=number)[1],raw)
            query=json.loads(self.client.transport.open.call_args.args[0].data)
            self.assertEqual(query['action'],'scenario_draft')
            self.assertEqual(query.get('edit_revision'),number)
            for wrong in (True,-1,None if number is not None else 1):
                with self.assertRaises(d.lh.UnsafeWorkspace):
                    self.client.execution_draft(project,board,kind,item,head,edit_revision=wrong)

    def test_poll(self):
        self.response()
        self.assertEqual(self.client.register(),[])
        self.assertEqual(self.client.id,self.device)
        for altered in [dict(device_id=str(uuid4())),dict(account=str(uuid4())),
                        dict(purge_directives=[dict(action='unknown')])]:
            self.response(**altered)
            with self.assertRaises(ValueError):
                self.client.request(dict(action='poll'))
        hold=dict(action='hold',operation_id=str(uuid4()),board_id=str(uuid4()),project_id=str(uuid4()))
        self.response(purge_directives=[hold])
        self.assertEqual(self.client.request(dict(action='poll')),[hold])

    def test_reference_access_requires_explicit_bound_decision(self):
        self.response()
        self.client.register()
        project, board = str(uuid4()), str(uuid4())
        reply = dict(project_id=project, board_id=board, board_visible=False)
        self.response(**reply)
        self.assertIs(self.client.reference_access(project,board), False)
        self.response(**reply)
        stream=self.client.transport.open.return_value
        stream.seek(-1,2)
        stream.write(b',"board_visible":false}')
        stream.seek(0)
        with self.assertRaises(ValueError):
            self.client.reference_access(project,board)
        for change in [dict(board_visible=0),dict(board_visible=None),
                       dict(board_id=str(uuid4())),dict(project_id=str(uuid4())),
                       dict(purge_directives=[dict(action='hold',project_id=project,
                            board_id=board,operation_id=str(uuid4()))])]:
            self.response(**dict(reply,**change))
            with self.assertRaises(ValueError):
                self.client.reference_access(project,board)

    def test_fixed_origin(self):
        self.client.id=self.device
        link=self.origin+'/api/ai-reference/bundle?token='+'a'*64
        for bad in [link+'&x=1',link+'#',link.replace('qa.invalid','qa.invalid.evil'),link.replace('https','http')]:
            with self.assertRaises(ValueError):
                self.client.bundle(bad)
        self.client.transport.open.assert_not_called()
        res=io.BytesIO()
        res.url=link
        res.status=200
        self.client.transport.open.return_value=res
        with self.client.bundle(link):
            req=self.client.transport.open.call_args.args[0]
            self.assertNotIn('Authorization',req.headers)
            self.assertEqual(req.get_header('X-doitqa-device'),self.client.key)
        self.assertTrue(res.closed)

    def test_credential_loss_and_stale_bundle(self):
        self.response()
        self.client.register()
        project,board=str(uuid4()),str(uuid4())
        with d.lh.history(self.directory,self.client.binding) as (root,state,new):
            self.response()
            self.client.authorize(root,project,board,new)
            self.client.reject(root,project,board)
            with self.assertRaises(ValueError):
                self.client.authorize(root,project,board,False)
            key,=(self.home/'devices').iterdir()
            key.unlink()
            with self.assertRaises(ValueError):
                d.Device(self.directory,self.account)

    def test_wrong_active_account(self):
        self.response()
        self.client.register()
        with d.lh.history(self.directory,d.lh.sha(b'different')) as (root,state,new):
            with self.assertRaises(ValueError):
                self.client.verify_workspace(root,initial=True)

    def test_no_git_purge_cannot_enroll_empty_workspace(self):
        import managed_purge
        self.response()
        self.client.register()
        with d.lh.history(self.directory,self.client.binding) as (root,_,_):
            pass
        self.response(enabled=False, revision_directives=[])
        before={p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
        directive=dict(action='purge',operation_id=str(uuid4()),project_id=str(uuid4()),board_id=str(uuid4()))
        with patch.object(d.lh,'git_program',return_value=None), patch.object(self.client,'request') as request:
            with self.assertRaises(d.lh.UnsafeWorkspace):
                managed_purge.apply(self.directory,self.client,[directive])
            request.assert_not_called()
        self.assertEqual(before,{p:p.read_bytes() for p in root.rglob('*') if p.is_file()})
        self.assertFalse(any(root.glob('.device-*')))

    def test_no_git_preflight_cannot_enroll_or_follow_link(self):
        import reference_cache
        self.response()
        self.client.register()
        with d.lh.history(self.directory,self.client.binding) as (root,_,_):
            pass
        with patch.object(d.lh,'git_program',return_value=None):
            before=set(root.rglob('*'))
            with self.assertRaises(d.lh.UnsafeWorkspace):
                reference_cache.check_workspace(self.directory,self.client)
            self.assertEqual(set(root.rglob('*')),before)
            outside=self.directory/'outside'
            root.rename(outside)
            try:
                root.symlink_to(outside,target_is_directory=True)
            except OSError:
                self.skipTest('Directory symlink unavailable')
            (outside/'.history-lock').unlink()
            with self.assertRaises(d.lh.UnsafeWorkspace):
                reference_cache.check_workspace(self.directory,self.client)
            self.assertFalse((outside/'.history-lock').exists())

    def test_interrupted_initial_enrollment(self):
        self.response()
        self.client.register()
        with d.lh.history(self.directory,self.client.binding):
            pass
        with d.lh.history(self.directory,self.client.binding) as (root,state,new):
            self.assertFalse(new)
            before=set(root.rglob('*'))
            with self.assertRaises(ValueError):
                self.client.verify_workspace(root,existing_only=True)
            self.assertEqual(before,set(root.rglob('*')))
            self.client.verify_workspace(root,require_active=False)
            self.client.verify_workspace(root,initial=False)

    def test_lost_key_recovers_same_device_after_lost_response(self):
        self.response()
        self.client.register()
        with d.lh.history(self.directory,self.client.binding) as (root,state,new):
            self.client.verify_workspace(root,initial=new)
        journal=self.client.journal_key()
        path=d.key_path(self.directory,self.account)
        path.unlink()
        with patch.object(d,'build_opener',return_value=self.client.transport):
            self.client.transport.open.side_effect=OSError('lost response')
            with self.assertRaises(OSError):
                d.Device.recover(self.directory,self.account)
            self.assertFalse(path.exists())
            req=self.client.transport.open.call_args.args[0]
            self.assertEqual(json.loads(req.data),dict(action='rotate',device_id=self.device,
                                                       previous=d.lh.sha(self.client.key.encode())))
            self.client.transport.open.side_effect=None
            self.response()
            recovered=d.Device.recover(self.directory,self.account)
        self.assertEqual(recovered.key,req.get_header('X-doitqa-device'))
        self.assertNotEqual(recovered.key,self.client.key)
        self.assertEqual(recovered.id,self.device)
        recovered.verify_workspace(root)
        self.assertEqual(journal,recovered.journal_key())
