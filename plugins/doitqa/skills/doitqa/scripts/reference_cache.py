"""Apply a freshly authorized, complete DoItQA board bundle without extracting paths."""
import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import time
import tarfile
import sys
if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_history as lh
import legacy_cache
from uuid import UUID, uuid4

CATEGORIES = ('plan','decision','temporary','policy','qa','constraint','reference','other')


def valid_category(value):
    if not isinstance(value, str):
        return False
    if value in CATEGORIES:
        return True
    if not value.startswith('custom_') or len(value) != 43:
        return False
    try:
        return str(UUID(value[7:])) == value[7:]
    except ValueError:
        return False


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unpack(stream):
    files = {}
    total = 0
    with tarfile.open(fileobj=stream, mode='r|') as archive:
        for member in archive:
            name = member.name
            if name != 'index.json' and name != str(UUID(name[:-3])) + '.md':
                raise ValueError('bad name')
            total += member.size
            if (not member.isfile() or member.issparse() or name in files or
                    total > 256*1024*1024 or len(files) >= 50000 or
                    member.size > (16*1024*1024 if name == 'index.json' else 204800)):
                raise ValueError('invalid archive')
            files[name] = archive.extractfile(member).read()
            files[name].decode('utf8')
    index = json.loads(files.pop('index.json'))
    docs = index['documents']
    if len(docs) != len(files)+len(index['sync'].get('reused',[])):
        raise ValueError('incomplete')
    return index['sync'], docs, files


def path_for(root, relative):
    parts = relative.split('/')
    dst = root
    for component in parts[:-1]:
        lh.check(component not in ('', '.', '..') and not set(component).intersection('\\:'))
        dst /= component
        dst.mkdir(mode=0o700, exist_ok=True)
        lh.owned(dst)
    return dst / parts[-1]


def validate(account, project, board, stream, device, offered=None):
    info, docs, files = unpack(stream)
    lh.check(info.get('complete') is True and info.get('account') == account and
             info.get('project') == project and info.get('board') == board and
             -30 <= time.time()-info['issued_at'] <= 600)
    rows=info.get('purge_directives')
    lh.check(info.get('device_id') == str(UUID(device)) and isinstance(rows,list))
    for row in rows:
        lh.check(row['action']=='purged' and (row['project_id'],row['board_id']) != (project,board))
    reused = info.get('reused',[])
    lh.check(isinstance(reused,list) and len(set(reused))==len(reused) and len(reused)<=64)
    missing = set(reused)
    items = {}
    seen = set()
    for doc in docs:
        k = str(UUID(doc['id']))
        name = k+'.md'
        lh.check(doc['board_id'] == board and doc['filename'] == name and k not in seen)
        seen.add(k)
        if k in missing:
            lh.check(offered and offered.get(k)==doc['sha256'] and name not in files)
            # A matching digest never overrides an explicit permission downgrade.
            missing.remove(k)
            remote = None
        else:
            remote = files.pop(name)
            lh.check(len(remote) == doc['size_bytes'] and digest(remote) == doc['sha256'])
        lh.check(valid_category(doc.get('category', 'other')))
        if (doc.get('local_copy_allowed') is not True or not doc.get('policy_revision') or
                doc.get('local_history_allowed') is not True):
            continue
        token = doc['policy_revision']
        lh.check(isinstance(token,str) and token.endswith('/true/true'))
        revision = token.split('/')[0]
        lh.check(token==revision+'/true/true' and (revision=='v1' or str(UUID(revision))==revision))
        ttl = doc.get('temp_copy_ttl')
        lh.check(type(ttl) is int and 0<ttl<=3600 and doc.get('ai_auto_apply_allowed') is False)
        lh.check(doc.get('attachment_refs')==[])
        lh.check(all(type(doc.get(key)) is int and doc[key]>0 for key in ('version','edit_revision')))
        items[k] = (doc, remote)
    lh.check(not files and not missing)
    return items, len(docs)-len(items)


def body_outcome(base,work,server):
    if work==base:
        return 'unchanged' if server==base else 'server'
    if work==server:
        return 'same_change'
    return 'local' if server==base else 'conflict'


def bind_backup(backup,record,persist):
    # This callback runs only after our own rename. A replacement inode
    # can already contain fresh edits from a still-open editor.
    lh.owned(backup,False)
    info=backup.lstat()
    record['identity']=[info.st_dev,info.st_ino]
    verify_backup(backup,record)
    record.pop('detaching',None)
    persist()


def replace_work(work, before, after, entry, persist, *, server_base=False, installing_server=False):
    from reference_resolution import preserve_replace
    info=work.lstat()
    lh.check(info.st_ino and lh.file_bytes(work)==before)
    operation=str(uuid4())
    backups=entry.setdefault('backups',{})
    backups[operation]=dict(identity=[info.st_dev,info.st_ino],sha256=digest(before),
                            order=len(backups),checkpointed=True,detaching=True,server_base=server_base)
    if installing_server:
        entry['installing_server']=digest(after)
    entry['replacing_work']=operation
    persist()
    backup=work.with_name(operation+'.prior')
    verify_backup(work,backups[operation])
    record=backups[operation]
    preserve_replace(work,before,after,backup,lambda:bind_backup(backup,record,persist))
    del entry['replacing_work']
    persist()


def recover_work(work,entry,persist):
    operation=entry.get('replacing_work')
    if not operation:
        return
    backup=work.with_name(str(UUID(operation))+'.prior')
    record=entry['backups'][operation]
    if lh.exists(backup):
        verify_backup(backup,record)
        record.pop('detaching',None)
        if not lh.exists(work):
            lh.put(work,lh.file_bytes(backup))
    else:
        del entry['backups'][operation]
    del entry['replacing_work']
    persist()


def reconcile(root, state, project, board, k, doc, remote, creating=None, initialized=None, preview=None, observed=None, progress=None):
    rel = lh.work_path('reference',project,board,k,'md')
    work = path_for(root,rel)
    base = path_for(root,rel.replace('/work/','/base/'))
    remote_copy = path_for(root,rel.replace('/work/','/server/'))
    marker = base.with_suffix('.json')
    old = lh.file_bytes(marker)
    latest = dict(sha256=doc['sha256'],version=doc['version'],edit_revision=doc['edit_revision'],
                  policy_revision=doc['policy_revision'])
    row = dict(doc,project=project,board=board,binding=state['binding'],kind='reference',codec='md')
    metadata=dict(work=str(work),category=doc.get('category','other'),
                  scopes=[dict(name=v['name'],is_common=v.get('is_common',False)) for v in doc.get('scopes',[])])
    local = lh.file_bytes(work)
    baseline = lh.file_bytes(base)
    previous=lh.file_bytes(remote_copy)
    if creating and creating.get('state') in ('creating','initialized'):
        from managed_purge import validate_creation
        if previous is not None:
            validate_creation(creating,'server',remote_copy,previous,base)
    if old is None:
        lh.check(creating and creating['state']=='creating')
        prior=creating['base']
        if baseline is None:
            lh.check(local is None)
            baseline=remote
            prior=latest
            lh.check(creating['base']['sha256']==digest(remote))
            lh.put(base,remote)
        lh.check(digest(baseline)==prior['sha256'])
        if local is None:
            lh.put(work,baseline)
            local=baseline
        lh.check(local==baseline)
        old=lh.encode(prior)
        lh.put(marker,old)
    else:
        prior = json.loads(old)
        lh.check(baseline is not None and digest(baseline) == prior['sha256'])
        if local is None:
            return dict(state='missing',base=prior,server=latest,**metadata)
    if creating and creating.get('state')=='creating':
        lh.check(initialized and prior==creating['base'] and local==baseline)
        initialized(prior,latest,previous)
    elif creating and creating.get('state')=='migrating':
        lh.check(previous is None and prior==creating['base'] and digest(local)==creating['work_hash'])
        initialized(prior,latest,previous)
    elif creating and creating.get('state')=='initialized':
        initialized(prior,latest,previous)
    pending=(creating or {}).get('resolution',{}).get('status') in ('pending','received','saved_local_changes_remain')
    # A completed rename can survive a crash before the base and index
    # advance. Do not checkpoint that server body as a user edit on retry.
    installed=digest(local)==(creating or {}).get('installing_server')
    if installed and pending:
        metadata['installing_server']=digest(local)
    synchronize=(installed or local in (baseline,remote)) and not pending
    if observed is not None:
        observed.update(outcome=body_outcome(baseline,local,remote),work=digest(remote if synchronize else local))
    history=(creating or {}).get('backups',{})
    repair_checkpoints(work,history,baseline,local)
    for op,record in sorted(history.items(),key=lambda pair:pair[1]['order']):
        if record['checkpointed']:
            continue
        backup=work.with_name(str(UUID(op))+'.prior')
        if not lh.exists(backup):
            continue
        verify_backup(backup,record)
        before=lh.file_bytes(backup)
        if digest(before)!=record['sha256']:
            # An open editor continued writing after detachment. Keep its
            # bytes separate from the confirmed sequence and purge inventory.
            continue
        if record.get('baseline'):
            if not lh.head(root) or not lh.git(root,'ls-tree','HEAD','--',rel):
                lh.checkpoint(root,state,dict(row,sha256=digest(before)),before,'base')
        else:
            lh.checkpoint(root,state,row,before,'resolve' if record.get('immutable') else 'edit')
        lh.check(lh.file_bytes(backup)==before and lh.file_bytes(work)==local)
        record['checkpointed']=True
        lh.check(progress is not None)
        progress()
    status = 'current'
    if local != baseline and not installed:
        if not lh.head(root) or not lh.git(root,'ls-tree','HEAD','--',rel):
            lh.checkpoint(root,state,dict(row,sha256=prior['sha256']),baseline,'base')
        lh.checkpoint(root,state,row,local,'edit')
    if synchronize:
        if state['head'] and lh.git(root,'ls-tree','HEAD','--',rel):
            if lh.git(root,'cat-file','blob','HEAD:'+rel) != remote:
                lh.checkpoint(root,state,row,remote,'sync')
        if local != remote:
            replace_work(work,local,remote,creating,progress,server_base=True,installing_server=True)
        if baseline != remote:
            lh.put(base,remote,baseline)
        if prior != latest:
            lh.put(marker,lh.encode(latest),old)
        prior = latest
    else:
        status = 'local' if prior == latest else 'conflict'
    if previous != remote:
        lh.put(remote_copy,remote,previous)
    if preview is not None and status in ('local', 'conflict'):
        from merge_preview import compare
        preview.update(compare(root, dict(work=work, base=base, server=remote_copy),
                               dict(work=digest(local), base=prior['sha256'], server=latest['sha256'])))
    return dict(state=status,base=prior,server=latest,**metadata)


def git_available():
    try:
        return bool(lh.git_program())
    except lh.UnsafeWorkspace:
        return False


def in_scope(doc,scope):
    return scope == 'all' or any(entry.get('is_common') or entry['name'].casefold() == scope.casefold()
                                 for entry in doc['scopes'])


def repair_checkpoints(work,history,baseline,local):
    # A crash may leave the inventory durable before its immutable copy.
    for op,record in history.items():
        if record['checkpointed'] or not record.get('immutable'):
            continue
        path=work.with_name(str(UUID(op))+'.prior')
        if not lh.exists(path):
            source=next((data for data in (baseline,local) if digest(data)==record['sha256']),None)
            lh.check(source is not None)
            lh.put(path,source)
        verify_backup(path,record)


def verify_backup(path,record):
    lh.owned(path,False)
    if record.get('immutable'):
        lh.check(digest(lh.file_bytes(path))==record['sha256'])
    else:
        info=path.lstat()
        identity=[info.st_dev,info.st_ino]
        # An editor may atomically resave between the final stat and rename.
        # Only the detached inventory path can adopt identical replacement bytes.
        if record.get('detaching') and path.suffix=='.prior' and identity!=record['identity']:
            lh.check(digest(lh.file_bytes(path))==record['sha256'] and os.path.samestat(info,path.lstat()))
            record['identity']=identity
        lh.check(info.st_ino and identity==record['identity'])


def remove_denied(root,project,board,saved,items,*,binding,client):
    lh.check(all(str(UUID(key))==key for key in saved))
    removals=[]
    for denied_id in set(saved)-set(items):
        rel=lh.work_path('reference',project,board,denied_id,'md')
        from managed_purge import validate_creation
        base=path_for(root,rel.replace('/work/','/base/'))
        for name in ('work','server','base'):
            path=path_for(root,rel.replace('/work/','/'+name+'/'))
            paths=[path,path.with_suffix('.json')] if name=='base' else [path]
            if name=='work':
                for operation,record in saved[denied_id].get('backups',{}).items():
                    backup=path.with_name(str(UUID(operation))+'.prior')
                    if lh.exists(backup):
                        verify_backup(backup,record)
                        paths.append(backup)
            for candidate in paths:
                if lh.exists(candidate):
                    lh.owned(candidate,False)
                    data=lh.file_bytes(candidate)
                    validate_creation(saved[denied_id],name,candidate,data,base)
                    if name=='work':
                        prior=saved[denied_id].get('backups',{}).get(candidate.stem,{}) if candidate!=path else {}
                        current=saved[denied_id]
                        decision=current.get('resolution',{}).get('decision',{})
                        server_hashes={current.get('installing_server'),current.get('server',{}).get('sha256')}
                        if decision.get('choice')=='server':
                            server_hashes.add(decision['target'])
                        if prior.get('server_base') or prior.get('baseline'):
                            server_hashes.add(prior['sha256'])
                        if digest(data) not in server_hashes:
                            lh.preserve_withdrawn(root,binding,project,board,denied_id,
                                                  saved[denied_id].get('base',{}),data)
                    removals.append((candidate,data))
    legacy_cache.purge(root,project,board,set(saved)-set(items),binding=binding,client=client)
    for candidate,data in removals:
        lh.check(lh.file_bytes(candidate)==data)
        candidate.unlink()
        lh.sync_directory(candidate.parent)


def offers(root,project,board):
    # Only previously authenticated server copies, never local edits or Git.
    project,board = str(UUID(project)),str(UUID(board))
    raw = lh.file_bytes(path_for(root,'references/index/'+project+'/'+board+'.json'))
    result = {}
    for key,row in sorted(json.loads(raw).items() if raw else []):
        if len(result)==64:
            break
        lh.check(str(UUID(key))==key)
        if row.get('state') not in ('current','local','conflict'):
            continue
        # The interrupted installer may already have changed the server copy.
        if row.get('resolution',{}).get('install'):
            continue
        sha = row['server']['sha256']
        lh.check(len(sha)==64 and all(c in '0123456789abcdef' for c in sha))
        result[key] = sha
    return result


def resolve_reused(root,project,board,items):
    count = 0
    for key,(doc,body) in items.items():
        if body is not None:
            continue
        rel = lh.work_path('reference',project,board,key,'md')
        path = path_for(root,rel.replace('/work/','/server/'))
        lh.check(0<=doc['size_bytes']<=204800 and lh.exists(path))
        lh.owned(path,False)
        lh.check(path.stat().st_size==doc['size_bytes'])
        data = lh.file_bytes(path)
        lh.check(len(data)==doc['size_bytes'] and digest(data)==doc['sha256'])
        data.decode('utf-8')
        items[key] = (doc,data)
        count += 1
    return count


def apply_permissions(root,state,client,project,board,manifest,items,*,git):
    """Use the validated, complete response while the workspace lock is held."""
    old = lh.file_bytes(manifest)
    saved = json.loads(old) if old else {}
    retained = lh.retained_references(saved,items)
    if set(saved)-set(retained):
        import revision_client
        revision_client.withdraw(root,client,project,board)
        binding = state['binding']
        if not git:
            marker = lh.pending_rotation(root,binding)
            if not lh.exists(marker):
                lh.put(marker,binding.encode())
            lh.check(lh.file_bytes(marker)==binding.encode())
        remove_denied(root,project,board,saved,retained,binding=binding,client=client)
        if git:
            lh.isolate(root,state,binding,client=client)
        saved = {k:v for k,v in saved.items() if k in retained}
        trimmed = lh.encode(saved)
        lh.put(manifest,trimmed,old)
        old=trimmed
        # Invalidate pre-rotation offers, approvals and desktop edits.
        lh.check(len(retained)==len(items))
    return saved,old


def sync(directory, account, project, board, scope, stream, *, client, compare=None, offered=None, desktop=None, held=None, fresh=False, manual_lock=False):
    project,board,account = (str(UUID(v)) for v in (project,board,account))
    lh.check(client.account==account)
    items, denied = validate(account,project,board,stream,client.id,offered)
    binding = digest((client.origin+'/'+account).encode())
    if manual_lock or not git_available():
        lh.check(held is None and all(body is not None for _,body in items.values()))
        if desktop:
            compare,version,revision,edit = desktop[:4]
        from merge_preview import manual
        preview=manual(Path(directory).absolute()/'.doitqa',binding,client,project,board,compare,items,
                       lambda doc: in_scope(doc,scope),remove_denied,locked=manual_lock)
        if desktop:
            doc = items[compare][0]
            lh.check(edit is None and doc['version']==version and doc['edit_revision']==revision)
            hashes = preview['hashes']
            return dict(status='compared',comparison=dict(body=body_outcome(hashes['base'],hashes['work'],hashes['server'])))
        return dict(items={compare:dict(state='manual',comparison=preview)},server_only=denied,history_created=False)
    adopted = held is None and legacy_cache.adopt(directory,client,binding,project,board,scope,items)
    guard = nullcontext(held) if held else lh.history(directory,binding,switch=not fresh,require_absent=fresh and not adopted,client=client)
    with guard as (root,state,new):
        lh.check(state['binding']==binding and (not fresh or new or adopted))
        if adopted:
            lh.check(not lh.exists(root/'references/index') and not state['head'])
        client.authorize(root,project,board,new or adopted)
        manifest = path_for(root,'references/index/'+project+'/'+board+'.json')
        saved,old = apply_permissions(root,state,client,project,board,manifest,items,git=True)
        if desktop:
            key,version,revision,edit = desktop[:4]
            lh.check(key in items)
            target = items[key][0]
            if edit is not None and len(desktop)>4:
                lh.check(desktop[4]==target['policy_revision'])
            if edit is not None and target['version']>=version and target['edit_revision']>=revision and (
                    target['version']>version or target['edit_revision']>revision):
                client.authorize(root,project,board,False)
                return dict(status='review_required')
            lh.check(target['version']==version and target['edit_revision']==revision)
        reused = resolve_reused(root,project,board,items)
        legacy_cache.seed(root,binding,project,board,items,manifest,client=client)
        old = lh.file_bytes(manifest)
        saved = json.loads(old) if old else {}
        # Register paths before they can contain bytes so erasure can find
        # the first copy even after a crash between writes.
        starting={}
        for k,(doc,remote) in items.items():
            if k in saved:
                if saved[k].get('state')!='creating':
                    continue
                rel=lh.work_path('reference',project,board,k,'md')
                if lh.exists(path_for(root,rel.replace('/work/','/base/'))):
                    continue
                # No local bytes were written yet. Rebind the intent to the
                # newest server digest durably before the next write.
            rel=lh.work_path('reference',project,board,k,'md')
            for name in ('base','work','server'):
                path=path_for(root,rel.replace('/work/','/'+name+'/'))
                lh.check(lh.file_bytes(path) is None)
                if name=='base':
                    lh.check(lh.file_bytes(path.with_suffix('.json')) is None)
            starting[k]=dict(state='creating',base={field:doc[field] for field in
                                ('sha256','version','edit_revision','policy_revision')})
        if starting:
            saved.update(starting)
            pending=lh.encode(saved)
            lh.put(manifest,pending,old)
            old=pending
        preview = {}
        observed = {}
        result = {}
        for k,(doc,remote) in items.items():
            def initialized(prior,latest,previous):
                nonlocal old
                saved[k].update(state='initialized',base=prior,server=latest,
                              previous_server=digest(previous) if previous is not None else None)
                value=lh.encode(saved)
                lh.put(manifest,value,old)
                old=value
            def progress():
                nonlocal old
                value=lh.encode(saved)
                lh.put(manifest,value,old)
                old=value
            from reference_resolution import validate_log, restore_detached
            validate_log(client,saved[k],project,board,k)
            if saved[k].get('replacing_work'):
                recover_work(path_for(root,lh.work_path('reference',project,board,k,'md')),saved[k],progress)
            if saved[k].get('resolution'):
                from reference_resolution import resume_baseline
                rel=lh.work_path('reference',project,board,k,'md')
                if resume_baseline(client,saved[k],path_for(root,rel),path_for(root,rel.replace('/work/','/base/')),
                                   path_for(root,rel.replace('/work/','/server/')),remote):
                    progress()
                if outcome := restore_detached(path_for(root,rel),saved[k]):
                    from reference_resolution import finish_recovery
                    finish_recovery(client,saved[k],outcome)
                    progress()
            result[k] = reconcile(root,state,project,board,k,doc,remote,saved[k],initialized,
                                  preview if k == compare and in_scope(doc,scope) else None,
                                  observed if desktop and key==k else None,progress)
            if 'backups' in saved[k]:
                result[k]['backups']=saved[k]['backups']
            if 'resolution' in saved[k]:
                log=saved[k]['resolution']
                if log.get('replacement')=='renaming' and result[k]['state']=='current':
                    from reference_resolution import seal
                    log['replacement']='installed'
                    log['seal']=seal(client,log)
                result[k]['resolution']=log
            if saved[k].get('desktop_hash') and result[k]['state']=='local':
                result[k]['desktop_hash'] = saved[k]['desktop_hash']
        lh.put(manifest,lh.encode(result),old)
        if desktop:
            client.authorize(root,project,board,False)
            return desktop_result(root,state,manifest,project,board,items,result,key,edit,observed)
        selected = {k:v for k,v in result.items() if in_scope(items[k][0],scope)}
        if preview:
            client.authorize(root,project,board,False)
            rel=lh.work_path('reference',project,board,compare,'md')
            for name,expected in preview['hashes'].items():
                path=path_for(root,rel.replace('/work/','/'+name+'/'))
                lh.check(digest(lh.file_bytes(path))==expected)
            from reference_resolution import evidence
            selected[compare]['evidence']=evidence(items[compare][0])
            selected[compare]['comparison'] = preview
        return dict(items=selected,reused=reused,server_only=denied,history_created=new or adopted)


def desktop_result(root,state,manifest,project,board,items,result,key,edit,observed):
    row = result[key]
    lh.check(row['state'] in ('current','local','conflict'))
    doc,remote = items[key]
    work = path_for(root,lh.work_path('reference',project,board,key,'md'))
    current = lh.file_bytes(work)
    lh.check(current is not None and lh.file_bytes(manifest)==lh.encode(result))
    lh.check(digest(current)==observed['work'])
    rel = lh.work_path('reference',project,board,key,'md')
    for group in ('base','server'):
        path = path_for(root,rel.replace('/work/','/'+group+'/'))
        lh.check(digest(lh.file_bytes(path))==row[group]['sha256'])
        if group=='base':
            lh.check(lh.file_bytes(path.with_suffix('.json'))==lh.encode(row['base']))
    if edit is None:
        return dict(status='compared',comparison=dict(body=observed['outcome']))
    if row['base']!=row['server']:
        return dict(status='review_required')
    if current==edit:
        return dict(status='unchanged')
    # An existing editor outside the app owns any divergent work. A repeated
    # desktop save is permitted only for the exact previously recorded bytes.
    lh.check(current==remote or digest(current)==row.get('desktop_hash'))
    info = dict(doc,project=project,board=board,binding=state['binding'],kind='reference',codec='md')
    if current==remote:
        lh.checkpoint(root,state,info,remote,'base')
    previous=lh.encode(result)
    def persist():
        nonlocal previous
        updated=lh.encode(result)
        lh.put(manifest,updated,previous)
        previous=updated
    replace_work(work,current,edit,row,persist,server_base=current==remote)
    lh.checkpoint(root,state,info,edit,'edit')
    lh.check(lh.file_bytes(work)==edit)
    before = lh.encode(result)
    row.update(state='local' if edit!=remote else 'current',desktop_hash=digest(edit))
    lh.put(manifest,lh.encode(result),before)
    return dict(status='recorded')


def desktop_draft(workspace,client,request):
    import managed_purge
    lh.check(client.account==request['account'])
    project,board,key = (str(UUID(request[k])) for k in ('project','board','item'))
    version = int(request['revision'])
    revision = request['editRevision']
    lh.check(str(version)==request['revision'] and version>0 and type(revision) is int and revision>0)
    edit = None
    if request['action']=='checkpoint':
        payload = json.loads(request['content'])
        lh.check(set(payload)=={'body'} and isinstance(payload['body'],str))
        edit = payload['body'].encode('utf-8')
        lh.check(len(edit)<=204800 and b'\x00' not in edit)
    else:
        lh.check(request['action']=='compare')
    rows = managed_purge.apply(workspace,client,client.register())
    lh.check(all(row['action']=='purged' for row in rows))
    return download(workspace,client,project,board,'all',desktop=(key,version,revision,edit,request.get('policyRevision')))


def download(workspace,client,project,board,scope,*,link=None,compare=None,full=False,desktop=None):
    project,board = str(UUID(project)),str(UUID(board))
    root = workspace/'.doitqa'
    git = git_available()
    fresh = git and (not lh.exists(root) or legacy_cache.candidate(workspace))
    # A slower reply must not rewind a later sync or revoke newer documents.
    # For the first download, sync refuses a workspace initialized in between.
    guard = lh.history(workspace,client.binding,switch=True,client=client) if git and not fresh else nullcontext()
    if not git:
        guard = lh.enrolled(root,client)
    with guard as held:
        if not git:
            client.authorize(root,project,board,False)
        offered = {}
        if held:
            active,_,created = held
            client.authorize(active,project,board,created)
            if not created and not full:
                offered = offers(active,project,board)
        if link is None:
            lh.check(desktop is not None)
            link = client.reference_link(project,board)
        with client.bundle(link,offered) as stream:
            return sync(workspace,client.account,project,board,scope,stream,client=client,compare=compare,
                        offered=offered,desktop=desktop,held=held,fresh=fresh,manual_lock=not git)


def _check_board(root, state, client, project, board, *, git):
    # A failed refresh or a partial list must never authorize cleanup.
    if board is None:
        return {}
    visible = client.reference_access(project,board)
    lh.check(type(visible) is bool)
    if not visible:
        import revision_client
        revision_client.withdraw(root,client,project,board)
        from managed_purge import purge_work
        # Validate every retained path before touching any files. An absent
        # index is normal before seed only if no active files exist.
        purge_work(root,project,board,validate_only=True)
        receipt = legacy_cache.receipt_for(root,project,board)
        if receipt:
            record,raw,folder = receipt
            lh.check(record['parts'][0]==lh.sha(client.account.encode())
                     and record['binding']==client.binding
                     and record['root']==lh.directory_identity(root))
            if record['complete'] is False:
                lh.check(legacy_cache.can_enroll(root,client))
            else:
                lh.check(record['complete'] is True and 'bootstrap' not in record)
            legacy_cache.verify_parents(root,record)
            legacy_cache.verify_inventory(folder,record,partial=True)
            lh.check(lh.file_bytes(root/'references'/'legacy.json')==raw)
        manifest = path_for(root,'references/index/'+project+'/'+board+'.json')
        if not json.loads(lh.file_bytes(manifest) or b'{}'):
            # A missing index does not establish absence of historical blobs.
            if git:
                if state.get('unpublished') or state['head'] and lh.git(root,'log','-1','--format=%H',state['head'],'--',
                                             'references/work/'+project+'/'+board+'/'):
                    lh.isolate(root,state,state['binding'],client=client)
            else:
                marker=lh.pending_rotation(root,state['binding'])
                if not lh.exists(marker):
                    lh.put(marker,state['binding'].encode())
                lh.check(lh.file_bytes(marker)==state['binding'].encode())
        apply_permissions(root,state,client,project,board,manifest,{},git=git)
        # An interrupted migration may have enrolled the device before
        # publishing the first index. The verified receipt still owns its files.
        legacy_cache.purge(root,project,board,binding=state["binding"])
    # Board-level access alone does not authorize any cached document.
    return dict(ready=False,board_visible=visible)


def check_workspace(workspace,client,project=None,board=None):
    if project is not None or board is not None:
        lh.check(project and board and str(UUID(project))==project and str(UUID(board))==board)
    if legacy_cache.candidate(workspace):
        return dict(ready=False,migration_required=True)
    root=workspace/'.doitqa'
    if lh.exists(root):
        if not git_available():
            with lh.enrolled(root,client):
                lh.check(all(r['action']=='purged' for r in client.request(dict(action='poll'))))
                status = _check_board(root,dict(binding=client.binding),client,project,board,git=False)
                return dict(status,ready=False,manual_only=True)
        with lh.history(workspace,client.binding,switch=True,client=client) as (root,state,new):
            client.verify_workspace(root,initial=new)
            lh.check(all(r['action']=='purged' for r in client.request(dict(action='poll'))))
            return dict({'ready':True},**_check_board(root,state,client,project,board,git=True))
    return dict(ready=board is None)


if __name__=='__main__':
    import sys
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account',required=True)
    parser.add_argument('--compare', type=lambda value: str(UUID(value)))
    parser.add_argument('--resolve', choices=('hold','server','local','merged','manual','verify'))
    parser.add_argument('--full',action='store_true')
    parser.add_argument('--check-only',action='store_true')
    for field in ('project','board','scope'):
        parser.add_argument('--'+field)
    args=parser.parse_args()
    os.umask(0o077)
    import managed_device, managed_purge
    try:
        workspace = Path.cwd()
        try:
            client = managed_device.Device(workspace, args.account)
        except lh.UnsafeWorkspace:
            client = managed_device.Device.recover(workspace,args.account)
        directives = managed_purge.apply(workspace,client,client.register())
        lh.check(all(row['action']=='purged' for row in directives))
        if args.check_only:
            print(json.dumps(check_workspace(workspace,client,args.project,args.board)))
            sys.exit(0)
        del args.check_only
        lh.check(args.scope and args.board and args.project)
        if args.resolve:
            from reference_resolution import resolve
            lh.check(args.compare and (args.resolve in ('hold','verify') or sys.stdin.isatty()))
            print(json.dumps(resolve(workspace,client,args.project,args.board,args.scope,args.compare,args.resolve)))
            sys.exit(0)
        link = sys.stdin.readline(2049).strip()
        result = download(workspace,client,args.project,args.board,args.scope,link=link,
                          compare=args.compare,full=args.full)
        print(json.dumps(result))
    except lh.HistoryBusy:
        sys.exit(lh.BUSY_MESSAGE)
    except managed_purge.UnverifiedResidue as error:
        sys.exit('DoItQA preserved unverified local Git data at '+str(error)+'. Purge not acknowledged.')
    except lh.UnsafeWorkspace:
        sys.exit('DoItQA local workspace needs inspection. Use the server copy until resolved.')
    except Exception:
        # HTTP exceptions and command lines must not disclose one-use URLs.
        sys.exit('DoItQA local sync unavailable. Check server access before reuse.')
