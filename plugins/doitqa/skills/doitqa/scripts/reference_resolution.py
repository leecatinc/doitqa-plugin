"""Resolve a reviewed Markdown divergence. No automated acceptance of a candidate."""
from contextvars import ContextVar
import hmac
import json
import secrets
import sys
from uuid import UUID, uuid4

import local_history as lh
import reference_cache as cache


# The private desktop worker can veto an approved operation after the last
# server read. CLI approvals still use the terminal and the same CAS checks.
desktop_guard=ContextVar('desktop_guard',default=None)


def check_session():
    check=desktop_guard.get()
    if check is not None:
        lh.check(check() is True)


def terminal_json(review):
    rendered=json.dumps(review, ensure_ascii=False, indent=2)
    return ''.join(c if c=='\n' or c.isprintable() else ascii(c)[1:-1] for c in rendered)


def confirm(review):
    # This is a human decision. Never treat a pipe, repository text or an
    # environment variable as delegation. Escape terminal control characters.
    lh.check(sys.stdin.isatty() and sys.stderr.isatty())
    print(terminal_json(review), file=sys.stderr)
    nonce=secrets.token_hex(4)
    print('선택한 내용과 문서 ID를 확인하세요. 확정하려면 '+nonce+' 입력, 보류하려면 Enter',file=sys.stderr)
    if sys.stdin.readline().strip()!=nonce:
        return None
    print('결정 근거를 입력하세요. 비밀번호 등 민감한 정보는 제외하세요.',file=sys.stderr)
    return sys.stdin.readline().strip()


def seal(client,log):
    data={k:v for k,v in log.items() if k!='seal'}
    return hmac.digest(client.journal_key(),b'resolution/state/v1'+lh.encode(data),'sha256').hex()


def validate_log(client,record,project,board,item):
    log=record.get('resolution')
    if log is None:
        return
    lh.check(hmac.compare_digest(log['seal'],seal(client,log)))
    d=log['decision']
    lh.check((d['account'],d['project'],d['board'],d['document'])==
             (client.account,project,board,item))


def offline_checkpoint(work,entry,content,persist,*,baseline=False,install=None,client=None):
    # Without Git, protect each approved body until the next authorized replay.
    op=str(uuid4())
    path=work.with_name(op+'.prior')
    lh.check(not lh.exists(path))
    backups=entry.setdefault('backups',{})
    backups[op]=dict(immutable=True,baseline=baseline,sha256=lh.sha(content),order=len(backups),checkpointed=False)
    if install is not None:
        log=entry['resolution']
        lh.check(lh.sha(content)==install['sha256']==log['decision']['target'])
        lh.check(lh.file_bytes(work)==content)
        backups[op]['server_base']=log['decision']['choice']=='server'
        log['install']=dict(backup=op,meta=install)
        log['seal']=seal(client,log)
    persist()
    lh.put(path,content)
    return op


def resume_baseline(client,entry,work,base,server,remote):
    log=entry.get('resolution',{})
    install=log.get('install')
    if not install:
        return False
    meta=install['meta']
    backup=work.with_name(str(UUID(install['backup']))+'.prior')
    content=lh.file_bytes(backup)
    if content is None:
        content=next((v for v in (remote,lh.file_bytes(work)) if v is not None and
                      lh.sha(v)==meta['sha256']==log['decision']['target']),None)
        lh.check(content is not None)
        lh.put(backup,content)
    lh.check(content is not None and lh.sha(content)==meta['sha256']==log['decision']['target'])
    marker=base.with_suffix('.json')
    prior=lh.file_bytes(marker)
    lh.check(json.loads(prior) in (entry['base'],meta))
    lh.check(lh.sha(lh.file_bytes(base)) in (entry['base']['sha256'],meta['sha256']))
    for path,data in ((base,content),(server,content),(marker,lh.encode(meta))):
        before=lh.file_bytes(path)
        if before!=data:
            lh.put(path,data,before)
    entry.update(base=meta,server=meta,state='current')
    del log['install']
    log.update(status='verified',version=meta['version'],edit_revision=meta['edit_revision'])
    log['seal']=seal(client,log)
    return True


def restore_detached(work, entry):
    # Restore only an interrupted approved rename, never a deliberately
    # removed working copy from a completed operation.
    log=entry.get('resolution',{})
    if log.get('status') not in ('received','local_only','pending'):
        return
    if log.get('replacement')!='renaming':
        return
    if lh.exists(work):
        # It may already have been installed and edited again before the seal.
        return 'preserved'
    op=log.get('backup_id',log['operation_id'])
    record=entry.get('backups',{}).get(op)
    if not record:
        return
    backup=work.with_name(str(UUID(op))+'.prior')
    if not lh.exists(backup):
        return
    cache.verify_backup(backup,record)
    data=lh.file_bytes(backup)
    lh.check(lh.sha(data)==record['sha256']==log['decision']['inputs']['work'])
    lh.put(work,data)
    return 'recovered_backup'


def finish_recovery(client,entry,outcome):
    log=entry['resolution']
    log['replacement']=outcome
    log['seal']=seal(client,log)


def preserve_replace(path, expected, target, backup, detached=None):
    # Keep the detached inode, including late writes through open handles.
    lh.check(not lh.exists(backup) and lh.file_bytes(path)==expected)
    path.rename(backup)
    lh.sync_directory(path.parent)
    if detached:
        detached()
    prior=lh.file_bytes(backup)
    if prior!=expected:
        lh.put(path,prior)
        raise lh.UnsafeWorkspace('Work changed before replacement')
    lh.put(path,target)
    lh.check(lh.file_bytes(backup)==expected)


def evidence(doc):
    return {key:doc.get(key) for key in ('title','category','scopes','source','last_saved_at','saved_by','reason')}


def resolve(workspace,client,project,board,scope,item,choice,approve=confirm,manual_body=None):
    lh.check(choice in ('hold','local','server','merged','manual','verify'))
    for key in (project,board,item):
        lh.check(str(UUID(key))==key)
    root=workspace/'.doitqa'
    lh.check(lh.exists(root))
    git=cache.git_available()
    guard=lh.history(workspace,client.binding,client=client) if git else lh.enrolled(root,client)
    with guard as held:
        if git:
            root,state,new=held
            lh.check(not new)
        else:
            from execution_draft import verify_offline
            state=verify_offline(root,client)
        manifest=cache.path_for(root,'references/index/'+project+'/'+board+'.json')
        def fetch():
            client.authorize(root,project,board,False)
            return client.bundle(client.reference_link(project,board),{})
        def refresh():
            from merge_preview import manual
            with fetch() as stream:
                check_session()
                if git:
                    return cache.sync(workspace,client.account,project,board,scope,stream,
                                      client=client,held=held,compare=item)['items'].get(item)
                items,_=cache.validate(client.account,project,board,stream,client.id)
            check_session()
            preview=manual(root,client.binding,client,project,board,item,items,
                           lambda doc: cache.in_scope(doc,scope),cache.remove_denied,locked=True)
            doc=items[item][0]
            record=json.loads(lh.file_bytes(manifest))[item]
            validate_log(client,record,project,board,item)
            server={k:doc[k] for k in ('sha256','version','edit_revision','policy_revision')}
            return dict(record,server=server,state='conflict',comparison=preview,evidence=evidence(doc))
        current=refresh()
        lh.check(current is not None)
        if choice=='hold':
            return dict(status='held',saved_to_server=False)
        if choice=='verify':
            log=current.get('resolution')
            lh.check(log and log['decision']['choice'] in ('local','merged','manual'))
            op=log['operation_id']
            decision=log['decision']
            signed=hmac.digest(client.journal_key(),b'resolution/v1'+lh.encode([decision,op]),'sha256').hex()
            lh.check(hmac.compare_digest(signed,log['stamp']))
            lh.check((decision['account'],decision['project'],decision['board'],decision['document'])==
                     (client.account,project,board,item))
            def terminal(status):
                check_session()
                raw=lh.file_bytes(manifest)
                entries=json.loads(raw)
                lh.check(entries[item]['resolution']==log)
                log.update(status=status)
                log['seal']=seal(client,log)
                entries[item]['resolution']=log
                lh.put(manifest,lh.encode(entries),raw)
                return dict(status=status,operation_id=op)
            reply=client.reference_receipt(item,op)
            lh.check(reply['operation_id']==op)
            if reply['status']=='superseded':
                return terminal('superseded')
            if reply['status']=='unconfirmed':
                # A write using the old CAS can no longer commit. Do not
                # promote the base or claim ownership of an identical body.
                if any(current['server'][k]!=decision['server'][k] for k in ('version','edit_revision')):
                    return terminal('base_changed')
                return dict(status=reply['status'],operation_id=op)
            lh.check(reply['status']=='current' and reply['id']==item and reply['board_id']==board)
            check_session()
            latest=refresh()
            lh.check(latest and latest.get('resolution')==log)
            server=latest['server']
            lh.check(reply['current_version']==server['version']>decision['server']['version']
                     and reply['edit_revision']==server['edit_revision']>decision['server']['edit_revision']
                     and reply['sha256']==server['sha256']==decision['target']
                     and server['policy_revision']==decision['server']['policy_revision'])
            work=cache.path_for(root,lh.work_path('reference',project,board,item,'md'))
            raw=lh.file_bytes(manifest)
            entries=json.loads(raw)
            lh.check(entries[item]['resolution']==log)
            old_work=lh.file_bytes(work)
            if lh.sha(old_work)!=decision['target']:
                if (log['status'] in ('verified','saved_local_changes_remain') or log.get('replacement') not in (None,'recovered_backup')
                        or decision['choice'] not in ('merged','manual')
                        or lh.sha(old_work)!=decision['inputs']['work'] or decision['scope']!=scope):
                    return terminal('saved_local_changes_remain')
                target=latest['comparison']['server'].encode()
                lh.check(lh.sha(target)==decision['target'])
                check_session()
                backup_id=log.get('backup_id',op)
                if lh.exists(work.with_name(backup_id+'.prior')):
                    backup_id=str(uuid4())
                log['backup_id']=backup_id
                log['replacement']='renaming'
                log['seal']=seal(client,log)
                entries[item]['resolution']=log
                backup=work.with_name(backup_id+'.prior')
                info=work.lstat()
                lh.check(info.st_ino and not lh.exists(backup))
                backups=entries[item].setdefault('backups',{})
                backups[backup_id]=dict(identity=[info.st_dev,info.st_ino],sha256=lh.sha(old_work),
                                 checkpointed=git,order=len(backups),detaching=True)
                new=lh.encode(entries)
                lh.put(manifest,new,raw)
                raw=new
                def persist_identity():
                    nonlocal raw
                    data=lh.encode(entries)
                    lh.put(manifest,data,raw)
                    raw=data
                preserve_replace(work,old_work,target,backup,
                                 lambda:cache.bind_backup(backup,backups[backup_id],persist_identity))
                log['replacement']='installed'
                log['seal']=seal(client,log)
                new=lh.encode(entries)
                lh.put(manifest,new,raw)
                raw=new
            check_session()
            lh.check(lh.file_bytes(manifest)==raw and lh.sha(lh.file_bytes(work))==decision['target'])
            if not git:
                def persist():
                    nonlocal raw
                    data=lh.encode(entries)
                    lh.put(manifest,data,raw)
                    raw=data
                if log['status']!='verified':
                    target=latest['comparison']['server'].encode()
                    entries[item]['resolution']=log
                    offline_checkpoint(work,entries[item],target,persist,install=server,client=client)
                    rel=lh.work_path('reference',project,board,item,'md')
                    resume_baseline(client,entries[item],work,cache.path_for(root,rel.replace('/work/','/base/')),
                                    cache.path_for(root,rel.replace('/work/','/server/')),target)
            check_session()
            lh.check(lh.file_bytes(manifest)==raw and lh.sha(lh.file_bytes(work))==decision['target'])
            log.update(status='verified',version=server['version'],edit_revision=server['edit_revision'])
            log['seal']=seal(client,log)
            entries[item]['resolution']=log
            lh.put(manifest,lh.encode(entries),raw)
            if git:
                final=refresh()
                lh.check(final['state']=='current' and final['server']==server and lh.sha(lh.file_bytes(work))==decision['target'])
            return dict(status='verified' if git else 'checkpoint_pending',operation_id=op,version=server['version'],
                        edit_revision=server['edit_revision'],sha256=server['sha256'])
        preview=current.get('comparison')
        lh.check(preview and current['state'] in ('local','conflict'))
        if choice=='merged':
            lh.check(preview['status']=='clean' and preview['candidate'] is not None)
        if choice=='manual':
            if manual_body is None:
                lh.check(sys.stdin.isatty() and sys.stderr.isatty())
                print('직접 병합한 Markdown을 JSON 문자열 한 줄로 입력하세요.',file=sys.stderr)
                manual_body=json.loads(sys.stdin.readline(1250000))
            lh.check(isinstance(manual_body,str))
            target=manual_body.encode()
        else:
            target=preview[dict(local='work',server='server',merged='candidate')[choice]].encode()
        lh.check(len(target)<=204800 and b'\x00' not in target)
        rel=lh.work_path('reference',project,board,item,'md')
        files={key:cache.path_for(root,rel.replace('/work/','/'+key+'/')) for key in ('base','work','server')}
        manifest=cache.path_for(root,'references/index/'+project+'/'+board+'.json')
        prior=lh.file_bytes(manifest)
        saved=json.loads(prior)
        server=current['server']
        decision=dict(account=client.account,project=project,board=board,document=item,
                      scope=scope,evidence_digest=lh.sha(lh.encode(current['evidence'])),
                      choice=choice,inputs=preview['hashes'],server=server,target=lh.sha(target))
        reason=approve(dict(decision=decision,comparison=preview,selected=target.decode(),
                            evidence=current['evidence'],base=current['base'],
                            recommendation='충돌이 있거나 결정을 확인할 수 없으면 보류하세요. 확정 전까지 서버 판본이 기준입니다.'))
        if reason is None:
            return dict(status='held',saved_to_server=False)
        lh.check(isinstance(reason,str) and reason.strip() and len(reason.encode())<=1400)
        decision['reason_digest']=lh.sha(reason.encode())
        def sign(op):
            return hmac.digest(client.journal_key(),b'resolution/v1'+lh.encode([decision,op]),'sha256').hex()
        previous=saved[item].get('resolution',{})
        operation=previous.get('operation_id') if previous.get('status') in ('pending','received') else None
        if not operation or not hmac.compare_digest(previous['stamp'],sign(operation)):
            lh.check(previous.get('status') not in ('pending','received'))
            operation=str(uuid4())
        stamp=sign(operation)
        lh.check(str(UUID(operation))==operation)
        log=dict(operation_id=operation,stamp=stamp,decision=decision,status='pending')

        def unchanged():
            lh.check(lh.file_bytes(manifest)==prior)
            for key,path in files.items():
                if git or key!='server':
                    lh.check(lh.file_bytes(path)==preview[key].encode())
            if git:
                lh.check(lh.inspect_repo(root,client.binding)==state and lh.head(root)==state['head'])
                lh.check(lh.sha(lh.file_bytes(root/'.git/index'))==state.get('index_sha256'))
            else:
                lh.check(verify_offline(root,client)==state)
            lh.check(not lh.exists(root/'.git/doitqa.pending'))
            lh.check(lh.file_bytes(files['base'].with_suffix('.json'))==lh.encode(current['base']))

        def latest():
            with fetch() as stream:
                items,_=cache.validate(client.account,project,board,stream,client.id)
            if item not in items or items[item][0]['policy_revision']!=server['policy_revision']:
                # The approved session is already locked. A second download
                # might fail or mask a permission loss observed in this reply.
                cache.apply_permissions(root,state,client,project,board,manifest,items,git=git)
                raise lh.UnsafeWorkspace('Reference withdrawn')
            doc,body=items[item]
            lh.check(cache.in_scope(doc,scope) and doc['policy_revision']==server['policy_revision'])
            client.authorize(root,project,board,False)
            unchanged()
            return doc,body

        def record():
            nonlocal prior
            log['seal']=seal(client,log)
            saved[item]['resolution']=log
            data=lh.encode(saved)
            lh.put(manifest,data,prior)
            prior=data

        doc,body=latest()
        lh.check(evidence(doc)==current['evidence'])
        lh.check(all(doc[k]==v for k,v in server.items()) and body==preview['server'].encode())
        if target==body and choice!='server' and previous.get('status') in ('pending','received'):
            raise lh.UnsafeWorkspace('Verify the previous operation first')
        check_session()
        unchanged()
        changed=target!=body
        if not changed:
            log['status']='local_only'
        record()
        if not git:
            cache.repair_checkpoints(files['work'],saved[item].get('backups',{}),
                                     preview['base'].encode(),preview['work'].encode())
            pending=[b for b in saved[item].get('backups',{}).values() if not b['checkpointed']]
            if not pending:
                offline_checkpoint(files['work'],saved[item],preview['base'].encode(),record,baseline=True)
        if changed:
            args=dict(document_id=item,operation_id=operation,body=target.decode(),
                      edit_revision=server['edit_revision'],base_version=server['version'],
                      local_policy=server['policy_revision'],reason='[local '+choice+' '+operation+'] '+reason)
            unchanged()
            check_session()
            unchanged()
            receipt=client.edit_reference(args)
            lh.check(receipt['operation_id']==operation and receipt['id']==item and receipt['board_id']==board)
            lh.check(receipt['sha256']==decision['target'] and type(receipt['current_version']) is int
                     and type(receipt['edit_revision']) is int and receipt['current_version']>server['version']
                     and receipt['edit_revision']>server['edit_revision'])
            check_session()
            log.update(status='received',receipt={k:receipt[k] for k in
                       ('operation_id','id','board_id','sha256','current_version','edit_revision')})
            record()
            doc,body=latest()
            lh.check(doc['version']==receipt['current_version'] and doc['edit_revision']==receipt['edit_revision'])
        lh.check(body==target and doc['sha256']==decision['target'])
        row=dict(doc,binding=client.binding,project=project,board=board,kind='reference',codec='md')
        # refresh() checkpointed the local branch before any replacement.
        unchanged()
        if target!=preview['work'].encode():
            check_session()
            unchanged()
            backup=files['work'].with_name(operation+'.prior')
            info=files['work'].lstat()
            lh.check(info.st_ino and not lh.exists(backup))
            backups=saved[item].setdefault('backups',{})
            backups[operation]=dict(
                identity=[info.st_dev,info.st_ino],sha256=preview['hashes']['work'],
                server_base=preview['hashes']['work']==preview['hashes']['base'],
                checkpointed=git,order=len(saved[item]['backups']),detaching=True)
            log['replacement']='renaming'
            record()
            unchanged()
            preserve_replace(files['work'],preview['work'].encode(),target,backup,
                             lambda:cache.bind_backup(backup,backups[operation],record))
            log['replacement']='installed'
            record()
        check_session()
        lh.check(lh.file_bytes(manifest)==prior and lh.file_bytes(files['work'])==target)
        if not git:
            offline_checkpoint(files['work'],saved[item],target,record,
                               install={key:doc[key] for key in server},client=client)
            resume_baseline(client,saved[item],files['work'],files['base'],files['server'],target)
            record()
            return dict(status='checkpoint_pending',saved_to_server=changed,operation_id=operation,
                        version=doc['version'],edit_revision=doc['edit_revision'],sha256=doc['sha256'])
        # Commit only after replacement. A detached work file must resume
        # from the old local checkpoint without replaying the chosen target.
        lh.check(lh.file_bytes(files['work'])==target)
        lh.checkpoint(root,state,row,target,'resolve')
        result=cache.reconcile(root,state,project,board,item,doc,target)
        lh.check(result['state']=='current' and lh.file_bytes(files['work'])==target)
        log.update(status='verified',version=doc['version'],edit_revision=doc['edit_revision'])
        result['backups']=saved[item].get('backups',{})
        saved[item]=result
        record()
        return dict(status='verified',saved_to_server=changed,operation_id=operation,
                    version=doc['version'],edit_revision=doc['edit_revision'],sha256=doc['sha256'])
