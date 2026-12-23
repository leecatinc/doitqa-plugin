"""Human-confirmed run memo and result correction, never execution creation."""
import hmac
import sys
from urllib.error import HTTPError
from uuid import uuid4

import local_history as lh
from managed_purge import draft_records
from reference_resolution import check_session, confirm, terminal_json


def signature(client,project,board,key,basis,submit):
    fields=[client.binding,project,board,key,{k:v for k,v in basis.items() if k!='submission'},
            {k:v for k,v in submit.items() if k!='seal'}]
    return hmac.digest(client.journal_key(),b'execution/1'+lh.encode(fields),'sha256').hex()


def stable(root,state,index,raw,path,offline=None):
    if offline is not None:
        import draft_reader
        return draft_reader.validate(root,state,index,raw,path,offline)
    lh.check(lh.file_bytes(index)==raw and not lh.exists(root/path))
    lh.check(lh.inspect_repo(root,state['binding'])==state and lh.head(root)==state['head'])
    lh.check(lh.sha(lh.file_bytes(root/'.git/index'))==state['index_sha256'])
    lh.check(not lh.exists(root/'.git/doitqa.pending'))


def accept(root,state,index,raw,records,key,path,row,body):
    check_session()
    stable(root,state,index,raw,path)
    target=dict(revision=row['version'],sha256=lh.sha(body),work_sha256=lh.sha(body),
                policy_sha256=lh.sha(row['policy_revision'].encode()),
                base_blob=lh.git(root,'hash-object','--no-filters','--stdin',data=body).strip().decode())
    if row['kind'] in lh.NUMBERED_KINDS:
        target['edit_revision']=row['edit_revision']
    if not records[key].get('submission') and not records[key].get('deferred'):
        # Server choice is local-only, so it has no server operation receipt.
        records[key]['adopting']=target
        intent=lh.encode(records)
        lh.put(index,intent,raw)
        raw=intent
    lh.checkpoint(root,state,row,body,'resolve')
    stable(root,state,index,raw,path)
    records[key]=target
    lh.put(index,lh.encode(records),raw)


def authorized(withdraw,call,*args,**kwargs):
    try:
        value=call(*args,**kwargs)
        if isinstance(value,tuple):
            lh.check(value[0]['local_history_allowed'] is True)
        return value
    except lh.UnsafeWorkspace:
        withdraw()
        raise


def verify(client,root,state,project,board,kind,item,revision,path,index,withdraw,offline=None):
    key=kind+'/'+item
    raw=lh.file_bytes(index)
    records=draft_records(raw)
    basis=records[key]
    submit=basis['submission']
    lh.check(submit['prior']==revision and hmac.compare_digest(
        submit['seal'],signature(client,project,board,key,basis,submit)))
    authorized(withdraw,client.authorize,root,project,board,False)
    row,body=authorized(withdraw,client.execution_draft,project,board,kind,item,revision,operation_id=submit['id'],edit_revision=basis.get('edit_revision'))
    lh.check((row['binding'],row['project'],row['board'],row['kind'],row['id'])==
             (state['binding'],project,board,kind,item))
    lh.check(row['sha256']==lh.sha(body))
    if kind in lh.NUMBERED_KINDS:
        lh.check_number(kind,row['edit_revision'])
    else:
        lh.check(row['version']==row['edit_revision'])
    if lh.sha(row['policy_revision'].encode())!=basis['policy_sha256'] or row['local_history_allowed'] is not True:
        withdraw()
        raise lh.UnsafeWorkspace('Policy changed before receipt verification')
    status=row['receipt_status']
    if status in ('superseded','base_changed','unconfirmed','rejected'):
        lh.check((row['version']==revision)==(status in ('unconfirmed','rejected')))
        authorized(withdraw,client.authorize,root,project,board,False)
        stable(root,state,index,raw,path,offline)
        if status!='unconfirmed':
            # A crash may leave the canonical server bytes committed in Git
            # while the index still describes the reviewed local JSON.
            work=stable(root,state,index,raw,path,offline) if offline is not None else lh.git(root,'cat-file','blob',state['head']+':'+path)
            if lh.sha(work)!=basis['work_sha256']:
                lh.check(status=='superseded' and
                         lh.canonical_draft_hash(work)==submit['target'])
                basis['work_sha256']=lh.sha(work)
            check_session()
            stable(root,state,index,raw,path,offline)
            del basis['submission']
            lh.put(index,lh.encode(records),raw)
        return dict(status=status,revision=row['version'],operation_id=submit['id'],edit_revision=row['edit_revision'])
    lh.check(status=='current' and row['version']!=revision)
    lh.check(lh.sha(row['policy_revision'].encode())==basis['policy_sha256'])
    fields=lh.draft_payload(row,body)
    lh.check(lh.sha(lh.encode(fields))==submit['target'])
    work=stable(root,state,index,raw,path,offline) if offline is not None else lh.git(root,'cat-file','blob',state['head']+':'+path)
    lh.check(lh.sha(work) in (basis['work_sha256'],lh.sha(body)))
    authorized(withdraw,client.authorize,root,project,board,False)
    if offline is not None:
        stable(root,state,index,raw,path,offline)
        return dict(status='verified',operation_id=submit['id'],revision=row['version'],edit_revision=row['edit_revision'],
                    sha256=row['sha256'],saved_to_server=True,git_sync_pending=True)
    accept(root,state,index,raw,records,key,path,row,body)
    return dict(status='verified',operation_id=submit['id'],revision=row['version'],edit_revision=row['edit_revision'],
                sha256=row['sha256'],saved_to_server=True)


def decide(client,root,state,row,original,local,changes,path,index,raw,choice,approve,recheck,withdraw,ancestor,manual,offline=None):
    lh.check(choice in ('hold','local','server','merged','manual'))
    if choice=='hold':
        return dict(status='held',saved_to_server=False)
    kind,item,project,board=(row[k] for k in ('kind','id','project','board'))
    key=kind+'/'+item
    records=draft_records(raw)
    basis=records[key]
    target=dict(original)
    if choice=='manual':
        limit=8_000_000 if kind in lh.EDITOR_KINDS else 204800
        if manual is None:
            lh.check(sys.stdin.isatty() and sys.stderr.isatty())
            print(terminal_json(dict(base=ancestor,local=local,server=original,comparison=changes)),file=sys.stderr)
            print('병합한 내용을 JSON 한 줄로 입력하세요. 보류하려면 Enter를 누르세요.',file=sys.stderr)
            manual=sys.stdin.buffer.readline(limit+2)
            if not manual.strip():
                return dict(status='held',saved_to_server=False)
        lh.check(isinstance(manual,bytes) and len(manual)<=limit)
        selected=lh.draft_payload(row,manual)
        target.update(selected)
    elif choice!='server':
        for field,change in changes.items():
            if change=='conflict' and choice=='merged':
                raise lh.UnsafeWorkspace('Conflicting field requires review')
            if change in ('local','conflict'):
                target[field]=local[field]
    if kind in lh.EDITOR_KINDS:
        def pins(node):
            if node:
                if node['type'] in ('attachment','image'):
                    yield node['type'],node['attrs']['assetId'].lower()
                for child in node.get('content',[]):
                    yield from pins(child)
        lh.check(sorted(pins(target.get('body')))==sorted(pins(original.get('body'))))
        if row['work_scope']=='case_markdown':
            allowed={pin['id'] for pin in row['attachment_refs']}
            lh.check(lh.markdown_pins(target['body_markdown'],allowed)==
                     lh.markdown_pins(original['body_markdown'],allowed))
        if kind=='scenario':
            lh.check(sorted(target['case_ids'])==sorted(original['case_ids']))
        if target['title']!=original['title']:
            target['title']=target['title'].strip()
            lh.check(len(target['title'])<=200)
            if kind in ('scenario','case'):
                lh.check(bool(target['title']))
    lh.draft_payload(row,lh.encode(target))
    revision=row['version']
    reason=(approve or confirm)(dict(account=client.account,project=project,board=board,kind=kind,
        item=item,choice=choice,revision=revision,comparison=changes,base=ancestor,local=local,server=original,selected=target,
        base_revision=basis['revision'],base_edit_revision=basis.get('edit_revision'),base_sha256=basis['sha256'],work_sha256=basis['work_sha256'],
        policy=row['policy_revision'],edit_revision=row['edit_revision'],attachment_refs=row.get('attachment_refs',[]),
        recommendation='변경할 내용과 근거가 불확실하면 보류하세요.'))
    if reason is None:
        return dict(status='held',saved_to_server=False)
    lh.check(isinstance(reason,str) and reason.strip() and chr(0) not in reason and len(reason.encode())<=1400)
    recheck()
    stable(root,state,index,raw,path,offline)
    # Supersede any offline server selection only after the user approves
    # the new choice. Cancellation leaves the durable journal untouched.
    basis.pop('deferred',None)
    previous=basis.get('submission')
    if target==original:
        lh.check(not previous)
        current,body=authorized(withdraw,client.execution_draft,project,board,kind,item,revision,
                                edit_revision=row['edit_revision'] if kind in lh.NUMBERED_KINDS else None)
        if current.get('policy_revision')!=row['policy_revision'] or current.get('local_history_allowed') is not True:
            withdraw()
            raise lh.UnsafeWorkspace('Policy changed before server choice')
        lh.check(current==row and lh.sha(body)==row['sha256'])
        if offline is not None:
            import draft_reader
            stable(root,state,index,raw,path,offline)
            check_session()
            stable(root,state,index,raw,path,offline)
            draft_reader.defer(client,index,raw,records,key,path,row)
            return dict(status='verified',revision=revision,saved_to_server=False,git_sync_pending=True)
        accept(root,state,index,raw,records,key,path,row,body)
        return dict(status='verified',revision=revision,saved_to_server=False)
    op=previous['id'] if previous else str(uuid4())
    submit=dict(id=op,prior=revision,target=lh.sha(lh.encode(target)),reason=lh.sha(reason.encode()))
    submit['seal']=signature(client,project,board,key,basis,submit)
    lh.check(not previous or previous==submit)
    args=dict(operation_id=op,version_base=dict(head=revision,policy_revision=row['policy_revision']))
    if kind in lh.SCENARIO_KINDS:
        args=dict(source=dict(account=client.account,project_id=project,board_id=board,kind=kind,
                              item_id=item,revision=revision,edit_revision=row['edit_revision'] if kind!='scenario' else None),
                  operation_id=op,policy_revision=row['policy_revision'],selected=target)
    elif kind in ('task','document'):
        args=dict(source=dict(account=client.account,project_id=project,board_id=board,kind=kind,
                              item_id=item,revision=revision,edit_revision=row['edit_revision']),
                  operation_id=op,policy_revision=row['policy_revision'],title=target['title'],body=target['body'])
    elif kind=='run':
        args.update(board_id=board,run_id=item,memo=target['memo'])
    else:
        args.update(result_id=item)
        if target['verdict']!=original['verdict']:
            args['verdict']=target['verdict']
        if target['note']!=original['note']:
            lh.check(target['note'] is not None)
            args['evidence']=target['note']
    args['local_reason']=reason
    check_session()
    stable(root,state,index,raw,path,offline)
    basis['submission']=submit
    pending=lh.encode(records)
    if not previous:
        lh.put(index,pending,raw)
    stable(root,state,index,pending,path,offline)
    try:
        client.publish_execution(kind,args)
    except HTTPError as error:
        # Only a first request with a definitive validation failure can be
        # abandoned. A prior timeout, pending order or proxy failure may commit.
        aborted=False
        rejected=error.code in (400,413,422)
        if error.code in (409,413) and error.fp is not None:
            import json
            try:
                data=json.loads(error.read(8192))
                aborted=isinstance(data,dict) and (error.code,data.get('error')) in (
                    (409,'repo_operation_aborted'),(413,'storage_full'))
                rejected=rejected or isinstance(data,dict) and data.get('error') in (
                    'version_source_mismatch','invalid_document','invalid_title')
            except (ValueError,OSError):
                pass
        if kind in lh.EDITOR_KINDS and (aborted or (not previous and rejected)):
            fresh=verify(client,root,state,project,board,kind,item,revision,path,index,withdraw,offline)
            if fresh['status']=='unconfirmed':
                stable(root,state,index,pending,path,offline)
                del basis['submission']
                lh.put(index,lh.encode(records),pending)
            else:
                return fresh
        raise
    return verify(client,root,state,project,board,kind,item,revision,path,index,withdraw,offline)
