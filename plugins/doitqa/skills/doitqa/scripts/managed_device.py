"""Workspace-bound receipts. Never send credentials to caller-supplied URLs."""
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from uuid import UUID

import connect
import local_history as lh


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def origin():
    base = connect.BASE
    url = urlsplit(base)
    lh.check(url.scheme == 'https' and url.hostname and url.username is None and
             base == 'https://' + url.netloc and not any(c in base for c in '\\ \t\r\n'))
    return base


def key_path(workspace, account):
    root = Path(workspace).absolute()
    lh.owned(root)
    lh.check(root.resolve(strict=True) == root and str(UUID(account)) == account)
    home = Path(connect.HOME).absolute()
    lh.owned(home)
    lh.check(home.resolve(strict=True) == home)
    folder = home / 'devices'
    folder.mkdir(mode=0o700, exist_ok=True)
    lh.owned(folder)
    if hasattr(os, 'geteuid'):
        lh.check(not folder.stat().st_mode & 0o077)
    name = lh.sha(lh.encode([origin(), account, str(root)]))
    return folder / name


def device_key(workspace, account):
    root=Path(workspace).absolute()
    path=key_path(workspace, account)
    if not lh.exists(path):
        enrollment = root/'.doitqa'/('.device-'+lh.sha((origin()+'/'+account).encode()))
        try:
            enrollment.lstat()
        except FileNotFoundError:
            pass
        else:
            raise lh.UnsafeWorkspace('Original device key required')
        try:
            lh.put(path, secrets.token_hex(32).encode('ascii'))
        except FileExistsError:
            pass
    raw = lh.file_bytes(path)
    lh.check(raw and re.fullmatch(b'[0-9a-f]{64}', raw))
    if hasattr(os, 'geteuid'):
        lh.check(not path.stat().st_mode & 0o077)
    return raw.decode('ascii')


class Device:
    def __init__(self, workspace, account):
        self.account = account
        self.root = Path(workspace).absolute()/'.doitqa'
        self.binding = lh.sha((origin()+'/'+account).encode())
        self.origin = origin()
        self.key = device_key(workspace, account)
        self.id = None
        self.transport = build_opener(NoRedirect())

    @classmethod
    def recover(cls,workspace,account):
        path=key_path(workspace,account)
        root=Path(workspace).absolute()/'.doitqa'
        lh.owned(root)
        lh.check(root.resolve(strict=True)==root)
        binding=lh.sha((origin()+'/'+account).encode())
        enrollment=root/('.device-'+binding)
        with lh.exclusive(root):
            if lh.exists(path):
                return cls(workspace,account)
            old=lh.file_bytes(enrollment)
            lh.check(old)
            saved=json.loads(old)
            pending=path.with_suffix('.rotation')
            if not lh.exists(pending):
                lh.put(pending,secrets.token_hex(32).encode('ascii'))
            key=lh.file_bytes(pending)
            lh.check(key and re.fullmatch(b'[0-9a-f]{64}',key))
            client=cls.__new__(cls)
            client.account,client.root,client.binding=account,root,binding
            client.origin,client.key=origin(),key.decode('ascii')
            client.id=str(UUID(saved['device']))
            client.transport=build_opener(NoRedirect())
            client.request(dict(action='rotate',device_id=client.id,previous=saved['credential']))
            updated=lh.encode(dict(device=client.id,credential=lh.sha(key)))
            if updated!=old:
                lh.put(enrollment,updated,old)
            lh.check(not lh.exists(path) and lh.file_bytes(pending)==key)
            pending.rename(path)
            lh.sync_directory(path.parent)
            return client

    def _response(self, action):
        lh.check(origin() == self.origin)
        token = connect.access_token()
        lh.check(token)
        wire=json.dumps(action,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
        req = Request(self.origin + '/api/managed-copies', data=wire,
                      headers={'X-DoItQA-Device': self.key, 'X-DoItQA-Revision-Cache': '2', 'Authorization': 'Bearer ' + token,
                               'Content-Type': 'application/json'})
        with self.transport.open(req, timeout=30) as res:
            lh.check(res.status == 200 and res.url == req.full_url)
            limit=(16 if action.get('action') in ('editor_draft','scenario_draft') else 4)*1024*1024
            if action.get('action') == 'revision_read_v2':
                limit = 256 * 1024 * 1024
            raw = res.read(limit+1)
            lh.check(len(raw)<=limit)
            from legacy_cache import unique
            body = json.loads(raw,object_pairs_hook=unique)
        device = str(UUID(body['device_id']))
        lh.check(body['account'] == self.account and self.id in (None, device))
        self.id = device
        self._verified_connection = lh.sha(token.encode())
        return body

    def execution_draft(self, project, board, kind, item, revision, *, edit_revision=None, operation_id=None):
        """Fetch only the editable fields for an explicitly selected published revision."""
        lh.check(self.id and kind in lh.DRAFT_KINDS)
        editor=kind in lh.EDITOR_KINDS
        lh.check_number(kind,edit_revision)
        lh.check(all(str(UUID(value))==value for value in (project,board,item,revision)))
        action='scenario_draft' if kind in lh.SCENARIO_KINDS else ('editor_draft' if editor else 'execution_draft')
        request=dict(action=action,account=self.account,
                     project_id=project,board_id=board,kind=kind,item_id=item,revision=revision)
        if edit_revision is not None:
            request['edit_revision']=edit_revision
        if operation_id is not None:
            lh.check(kind in lh.RESOLVABLE and str(UUID(operation_id))==operation_id)
            request['operation_id']=operation_id
        body=self._response(request)
        if operation_id is not None:
            lh.check(body.pop('operation_id')==operation_id and body.pop('previous')==revision)
            status=body.pop('receipt_status')
            lh.check(status in ('current','unconfirmed','superseded','base_changed','rejected'))
            lh.check((body['version']==revision)==(status in ('unconfirmed','rejected')) and body['local_history_allowed'] is True)
            revision=str(UUID(body['version']))
            if kind in lh.NUMBERED_KINDS:
                edit_revision=body['edit_revision']
                lh.check_number(kind,edit_revision)
        lh.check(set(body)=={'account','device_id','project','board','kind','id','work_scope',
                            'editable','ordinary_shared','version','edit_revision','codec','policy_revision',
                            'local_copy_allowed','local_history_allowed','sha256','content',
                            'attachment_refs','temp_copy_ttl','purge_directives','ai_auto_apply_allowed'})
        ttl=body['temp_copy_ttl']
        lh.check(type(ttl) is int and 0 < ttl <= 3600 and (editor or body['attachment_refs']==[])
                 and body['ai_auto_apply_allowed'] is False)
        rows=self.directives(body)
        lh.check(all(r['action']=='purged' and (r['project_id'],r['board_id'])!=(project,board) for r in rows))
        lh.check((body['project'],body['board'],body['kind'],body['id'])==(project,board,kind,item))
        lh.check(body['version']==revision and body['edit_revision']==(edit_revision if edit_revision is not None else revision))
        content=body.pop('content').encode('utf-8')
        lh.check(lh.sha(content)==body['sha256'])
        row=dict(body,binding=self.binding)
        lh.draft_payload(row,content,temporary=True)
        if operation_id is not None:
            row['receipt_status']=status
        return row,content

    def request(self, action):
        return self.directives(self._response(action))

    @staticmethod
    def directives(body):
        rows = body['purge_directives']
        lh.check(isinstance(rows, list))
        for row in rows:
            lh.check(row['action'] in ('hold','purge','purged') and
                     set(row) == {'action','operation_id','board_id','project_id'})
            for k in ('operation_id','board_id','project_id'):
                lh.check(str(UUID(row[k])) == row[k])
        return rows

    def journal_key(self):
        path=key_path(self.root.parent,self.account).with_suffix('.journal')
        if not lh.exists(path):
            lh.put(path,secrets.token_hex(32).encode('ascii'))
        raw=lh.file_bytes(path)
        lh.check(raw and re.fullmatch(b'[a-f0-9]{64}',raw))
        if hasattr(os,'geteuid'):
            lh.check(not path.stat().st_mode & 0o077)
        return raw

    def sync_revisions(self):
        from revision_client import synchronize
        return synchronize(self,defer=True)

    def register(self):
        return self.request(dict(action='register', account=self.account))

    def verify_workspace(self,root,*,require_active=True,initial=False,existing_only=False):
        lh.check(self.id and root==self.root and root.resolve(strict=True)==root)
        lh.owned(root)
        enrollment = root/('.device-'+self.binding)
        if existing_only:
            lh.check(lh.exists(enrollment))
        stamp = lh.encode(dict(device=self.id,credential=lh.sha(self.key.encode())))
        if require_active or not lh.exists(enrollment):
            lh.owned(root/'.git')
            state=json.loads(lh.file_bytes(root/'.git/doitqa.json'))
            lh.check(state['binding']==self.binding and state['root']==str(root))
        if not lh.exists(enrollment):
            # Purge may run before sync preflight. Reconnecting without Git
            # may validate an existing stamp but must never issue a new one.
            lh.check(lh.git_program())
            if not initial:
                import legacy_cache
                lh.check(state['head']=='' and (not lh.exists(root/'references') or legacy_cache.can_enroll(root,self))
                         and not lh.exists(root/'.doitqa-isolate.json')
                         and not any(p.name.startswith('.removed-') for p in root.iterdir()))
            lh.put(enrollment,stamp)
        lh.check(lh.file_bytes(enrollment)==stamp)

    def rejection(self,root,project,board):
        return root/('.removed-'+lh.sha(lh.encode([self.binding,project,board])))

    def reject(self,root,project,board):
        path=self.rejection(root,project,board)
        if not lh.exists(path):
            lh.put(path,b'blocked')
        lh.check(lh.file_bytes(path)==b'blocked')

    def authorize(self,root,project,board,initial):
        self.verify_workspace(root,initial=initial)
        try:
            self.rejection(root,project,board).lstat()
        except FileNotFoundError:
            pass
        else:
            raise lh.UnsafeWorkspace('Copy withdrawn')
        rows=self.request(dict(action='poll'))
        lh.check(all(r['action']=='purged' and (r['project_id'],r['board_id'])!=(project,board) for r in rows))

    def _call(self, tool, args):
        # A reconnect or refresh after account verification requires a new
        # authenticated device response. Never store a bearer token here.
        verified = getattr(self, '_verified_connection', None)
        lh.check(verified)
        def publication_key():
            lh.check(origin()==self.origin and connect.MCP==self.origin+'/mcp')
            marker = 'local_policy' if tool=='edit_ai_reference' else 'local_reason'
            lh.check(isinstance(args.get(marker),str) and args[marker].strip()
                     and str(UUID(args['operation_id']))==args['operation_id'])
            self.verify_workspace(self.root,existing_only=True)
            lh.check(lh.file_bytes(key_path(self.root.parent,self.account))==self.key.encode())
            return self.key

        publish = tool in ('edit_ai_reference','edit_scenario_run','edit_case_result')
        return connect.call(tool, args, transport=self.transport, result_only=True,
                            verified_connection=verified,managed_publish=publication_key if publish else None)

    def publish_execution(self,kind,args):
        lh.check(self.id and origin()==self.origin and connect.MCP==self.origin+'/mcp')
        if kind in lh.EDITOR_KINDS:
            action='publish_scenario' if kind in lh.SCENARIO_KINDS else 'publish_editor'
            response=self._response(dict(args,action=action))
            lh.check(response['operation_id']==args['operation_id'])
            return response
        tool={'run':'edit_scenario_run','result':'edit_case_result'}[kind]
        return self._call(tool,args)

    def reference_receipt(self,item,operation):
        lh.check(self.id and origin()==self.origin and connect.MCP==self.origin+'/mcp')
        return self._call('read_ai_reference',dict(document_id=item,operation_id=operation))

    def edit_reference(self,args):
        lh.check(self.id and origin()==self.origin and connect.MCP==self.origin+'/mcp')
        return self._call('edit_ai_reference',args)

    def reference_access(self, project, board):
        lh.check(self.id and str(UUID(project)) == project and str(UUID(board)) == board)
        reply = self._response(dict(action='reference_access', project_id=project, board_id=board))
        lh.check(reply['project_id'] == project and reply['board_id'] == board)
        lh.check(all(row['action'] == 'purged' for row in self.directives(reply)))
        visible = reply['board_visible']
        lh.check(type(visible) is bool)
        return visible

    def reference_link(self,project,board):
        lh.check(self.id and origin()==self.origin and connect.MCP==self.origin+'/mcp')
        reply = self._call('get_ai_reference_bundle',dict(project_id=project,board_id=board))
        return reply['url']

    def bundle(self, link, offered=None):
        prefix = self.origin + '/api/ai-reference/bundle?token='
        lh.check(self.id and link.startswith(prefix) and re.fullmatch('[0-9a-f]{64}',link[len(prefix):]))
        headers = {'X-DoItQA-Device': self.key, 'X-DoItQA-Revision-Cache': '2'}
        if offered:
            lh.check(len(offered)<=64)
            token = link[len(prefix):]
            headers['X-DoItQA-Have'] = ','.join(lh.sha(f'v1:{token}:{key}:{sha}'.encode())
                                                for key,sha in offered.items())
        req = Request(link, headers=headers)
        res = self.transport.open(req, timeout=60)
        if res.status != 200 or res.url != link:
            res.close()
            raise lh.UnsafeWorkspace('Invalid download')
        return res
