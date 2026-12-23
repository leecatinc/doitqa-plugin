"""Apply a server-issued purge to one account in one workspace.

A signed local journal binds each rename and cleanup to exact file contents.
Never recursively remove an arbitrary directory or acknowledge a partial run.
"""
import hmac
import json
import os
import re
from pathlib import Path
from uuid import UUID, uuid4

import local_history as lh
import managed_rebuild as rebuild


def exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


class UnverifiedResidue(lh.UnsafeWorkspace):
    pass


def inventory(admin):
    lh.owned(admin)
    files = {}
    for parent, dirs, names in os.walk(admin, onerror=lambda e: lh.check(False)):
        for d in dirs:
            path = Path(parent)/d
            lh.owned(path)
            lh.check(re.fullmatch(r'objects(?:/info|/pack|/[0-9a-f]{2})?|(?:logs/)?refs(?:/heads|/tags)?|logs',
                                  path.relative_to(admin).as_posix()))
        for name in names:
            path = Path(parent)/name
            rel = path.relative_to(admin).as_posix()
            if re.fullmatch(r'doitqa\.incomplete\.[a-f0-9-]+|objects/[a-f0-9]{2}/tmp_obj_[a-zA-Z0-9]+',rel):
                raise UnverifiedResidue(admin.name+'/'+rel)
            lh.check(re.fullmatch(r'(?:logs/)?(?:HEAD|refs/heads/doitqa)|config|index|doitqa\.json|objects/[a-f0-9]{2}/(?:[a-f0-9]{38}|[a-f0-9]{62})', rel))
            files[rel] = lh.sha(lh.file_bytes(path))
    return files


def discard(admin, expected):
    # Only delete files that this transaction recorded before the rename.
    for rel, digest in inventory(admin).items():
        lh.check(expected.get(rel) == digest)
    for parent, _, names in os.walk(admin, topdown=False, onerror=lambda e: lh.check(False)):
        directory = Path(parent)
        lh.owned(directory)
        for name in names:
            path = directory/name
            lh.check(lh.sha(lh.file_bytes(path)) == expected[path.relative_to(admin).as_posix()])
            path.unlink()
        directory.rmdir()
    lh.sync_directory(admin.parent)


def promote(source, root, client, directive, archived):
    admin = source / ('history.git' if archived else '.git')
    stamp = source / '.doitqa-rebuild.json'
    old = source / '.doitqa-prior.git'
    stage = source / '.doitqa-next'
    binding = lh.sha((client.origin+'/'+client.account).encode())
    scope = [str(source),str(root),binding,directive]
    journal_key=client.journal_key()
    def sign(receipt):
        return hmac.digest(journal_key,lh.encode([scope,receipt]),'sha256').hex()
    data = lh.file_bytes(stamp)
    if data is None:
        lh.check(not exists(old) and not exists(stage))
        lh.owned(admin)
        state=json.loads(lh.file_bytes(admin/'doitqa.json'))
        if state['root'] != str(root) or state['binding'] != binding:
            return False
        if not archived:
            lh.recover(source,lh.inspect_repo(source,binding))
        receipt = dict(before=inventory(admin),root=str(root),binding=binding,directive=directive)
        data = lh.encode(dict(receipt=receipt,signature=sign(receipt)))
        lh.put(stamp,data)
    record = json.loads(data)
    receipt = record['receipt']
    lh.check(hmac.compare_digest(sign(receipt),record['signature']))
    if exists(stage):
        lh.owned(stage)
    if 'after' not in receipt:
        lh.check(not exists(old) and inventory(admin)==receipt['before'])
        # Keep interrupted attempts until deterministic replay proves
        # each file is a byte-for-byte output of a retained checkpoint.
        def save():
            nonlocal data
            payload=lh.encode(dict(receipt=receipt,signature=sign(receipt)))
            lh.put(stamp,payload,data)
            data=payload
        if exists(stage):
            lh.check(set(stage.iterdir()) <= {stage/'.git',stage/'.gitignore'})
            if exists(stage/'.git'):
                inventory(stage/'.git')
            token=str(uuid4())
            receipt.setdefault('attempts',[]).append(token)
            save()
            stage.rename(source/('.doitqa-attempt-'+token))
            lh.sync_directory(source)
        allowed={}
        indexes=set()
        def index_entries(path):
            return lh.git(stage,'ls-files','--stage','-v','-z',index=path)
        def observe():
            if exists(stage/'.git/index'):
                indexes.add(index_entries(stage/'.git/index'))
            for rel,digest in inventory(stage/'.git').items():
                allowed.setdefault(rel,set()).add(digest)
        def prepared():
            observe()
            receipt['after']=inventory(stage/'.git')
            lh.check(inventory(admin)==receipt['before'])
            marker=dict(binding=binding,root=str(stage),config=receipt['after']['config'],
                        head='',exclude=json.loads(lh.file_bytes(admin/'doitqa.json')).get('exclude'))
            allowed['doitqa.json'].add(lh.sha(lh.encode(marker)))
            for token in receipt.get('attempts',[]):
                attempt=source/('.doitqa-attempt-'+str(UUID(token)))
                if not exists(attempt):
                    continue
                lh.owned(attempt)
                scratch=attempt/'.git'
                ignore=attempt/'.gitignore'
                lh.check(set(attempt.iterdir()) <= {scratch,ignore})
                if exists(ignore):
                    lh.check(lh.file_bytes(ignore)==b'/*\n')
                if exists(scratch):
                    known=inventory(scratch)
                    for rel,digest in known.items():
                        # Git caches filesystem timestamps in the index.
                        # Compare all staged modes, paths, flags and OIDs to
                        # an actual replay prefix, using the trusted config.
                        if rel=='index' and index_entries(scratch/'index') in indexes:
                            continue
                        if rel=='doitqa.json' and 'index' in known and 'index' in receipt['after']:
                            # The final marker binds the exact index, including the
                            # platform-specific stat cache. Require all other bytes
                            # and every staged entry to match the finished replay.
                            final=json.loads(lh.file_bytes(stage/'.git/doitqa.json'))
                            final['index_sha256']=known['index']
                            if (digest==lh.sha(lh.encode(final)) and
                                    index_entries(scratch/'index')==index_entries(stage/'.git/index')):
                                continue
                        if digest not in allowed.get(rel,()):
                            raise UnverifiedResidue('.doitqa-attempt-'+token+'/'+rel)
                    discard(scratch,known)
                if exists(ignore):
                    ignore.unlink()
                attempt.rmdir()
                lh.sync_directory(source)
            save()
        rebuild.stage(source,binding,stage,[(directive['project_id'],directive['board_id'])],
                      archived=archived,prepared=prepared,observe=observe if receipt.get('attempts') else None)
    if exists(stage/'.git'):
        lh.check(inventory(stage/'.git') == receipt['after'])
        if not exists(old):
            lh.check(inventory(admin) == receipt['before'])
            admin.rename(old)
            lh.sync_directory(source)
        lh.check(not exists(admin) and inventory(old) == receipt['before'])
        (stage/'.git').rename(admin)
        lh.sync_directory(stage)
        lh.sync_directory(source)
    lh.check(inventory(admin) == receipt['after'])
    if exists(old):
        discard(old,receipt['before'])
    if exists(stage):
        ignore = stage/'.gitignore'
        if exists(ignore):
            lh.check(lh.file_bytes(ignore)==b'/*\n')
            ignore.unlink()
        stage.rmdir()
    lh.check(lh.file_bytes(stamp)==data)
    stamp.unlink()
    lh.sync_directory(source)
    return True


def validate_creation(record,category,path,data,baseline):
    if record.get('state')=='migrating':
        if category=='work':
            lh.check(lh.sha(data)==record['work_hash'])
        elif category=='base':
            lh.check(data==lh.encode(record['base']) if path.suffix=='.json'
                     else lh.sha(data)==record['base']['sha256'])
        else:
            lh.check(False)
        return
    if record.get('state')=='initialized':
        if category=='server':
            lh.check(lh.sha(data) in (record['server']['sha256'],record.get('previous_server')))
        return
    if record.get('state')!='creating':
        return
    prior=record['base']
    if path.suffix=='.json':
        lh.check(category=='base' and data==lh.encode(prior))
    else:
        lh.check(lh.sha(data)==prior['sha256'])
        if category in ('work','server'):
            lh.check(baseline and lh.file_bytes(baseline)==data)


def purge_work(source, project, board, *, validate_only=False):
    import legacy_cache
    directory = source/'references'
    if not exists(directory):
        return
    lh.owned(directory)
    def locate(*parts):
        path = directory
        for part in parts:
            path /= part
            if not exists(path):
                return None
            lh.owned(path)
        return path
    manifests=locate('index',project)
    manifest = manifests/(board+'.json') if manifests else None
    raw = lh.file_bytes(manifest) if manifest else None
    records=json.loads(raw,object_pairs_hook=legacy_cache.unique) if raw is not None else {}
    lh.check(isinstance(records,dict))
    ids=set(records)
    lh.check(all(str(UUID(k))==k for k in ids))
    # Reject unknown files and partial unindexed writes instead of claiming
    # success. The index is removed last, so every interrupted step can retry.
    paths=[]
    for category in ('work','server','base'):
        parent=locate(category,project,board)
        if parent:
            for path in parent.iterdir():
                if category=='work' and path.suffix=='.prior':
                    from reference_cache import verify_backup
                    known=[record['backups'][path.stem] for record in records.values()
                           if path.stem in record.get('backups',{})]
                    lh.check(len(known)==1 and str(UUID(path.stem))==path.stem)
                    verify_backup(path,known[0])
                    paths.append((path,lh.sha(lh.file_bytes(path))))
                    continue
                lh.check(path.stem in ids and (path.suffix=='.md' or (category=='base' and path.suffix=='.json')))
                lh.owned(path,False)
                record=records[path.stem]
                data=lh.file_bytes(path)
                base=locate('base',project,board)
                validate_creation(record,category,path,data,base/path.name if base else None)
                paths.append((path,lh.sha(data)))
        for kind in ('task','document','case','scenario','request','run','result'):
            lh.check(locate(category,kind,project,board) is None)
    if validate_only:
        return
    drafts=locate('draft-index',project)
    if drafts:
        index=drafts/(board+'.json')
        data=lh.file_bytes(index)
        if data is not None:
            draft_records(data)
            paths.append((index,lh.sha(data)))
    legacy_cache.purge(source,project,board)
    for path,digest in paths:
        lh.check(lh.sha(lh.file_bytes(path))==digest)
        path.unlink()
        lh.sync_directory(path.parent)
    if raw is not None:
        lh.check(lh.file_bytes(manifest)==raw)
        manifest.unlink()
        lh.sync_directory(manifest.parent)


def draft_records(data):
    rows=json.loads(data)
    lh.check(isinstance(rows,dict))
    for key,basis in rows.items():
        kind,_,item=key.partition('/')
        lh.check(kind in lh.DRAFT_KINDS and str(UUID(item))==item)
        fields={'revision','sha256'}
        if 'work_sha256' in basis:
            fields.add('work_sha256')
            lh.check(re.fullmatch('[0-9a-f]{64}',basis['work_sha256']))
            if 'pending' in basis:
                fields.add('pending')
                lh.check(basis['pending'] is True)
                if 'prepared' in basis:
                    fields.add('prepared')
                    sequence=basis['prepared']
                    lh.check((type(sequence) is int and sequence>0) or
                             (isinstance(sequence,str) and re.fullmatch('[0-9a-f]{40}(?:[0-9a-f]{24})?',sequence)))
        if 'deferred' in basis:
            fields.add('deferred')
            choice=basis['deferred']
            lh.check('work_sha256' in basis and 'base_blob' in basis and
                     not {'submission','pending','adopting','editing','previous_clean'}.intersection(basis))
            lh.check(set(choice)=={'revision','edit_revision','sha256','seal'} and
                     str(UUID(choice['revision']))==choice['revision'])
            if kind in lh.NUMBERED_KINDS:
                lh.check_number(kind,choice['edit_revision'])
            else:
                lh.check(choice['edit_revision']==choice['revision'])
            for name in ('sha256','seal'):
                lh.check(re.fullmatch('[0-9a-f]{64}',choice[name]))
        if 'adopting' in basis:
            fields.add('adopting')
            target=basis['adopting']
            required={'revision','sha256','work_sha256','base_blob','policy_sha256'}
            if kind in lh.NUMBERED_KINDS:
                required.add('edit_revision')
            lh.check(isinstance(target,dict) and set(target)==required and
                     target['sha256']==target['work_sha256'] and
                     'work_sha256' in basis and 'base_blob' in basis and
                     not {'submission','editing','pending','previous_clean'}.intersection(basis))
            draft_records(lh.encode({key:target}))
        if 'editing' in basis or 'previous_clean' in basis:
            token='previous_clean' if basis.get('pending') else 'editing'
            fields.add(token)
            lh.check('submission' not in basis and 'prepared' not in basis and
                     'work_sha256' in basis and 'base_blob' in basis and
                     re.fullmatch('[0-9a-f]{64}',basis.get(token,'')))
        if 'base_blob' in basis:
            fields.update(('base_blob','policy_sha256'))
            lh.check(re.fullmatch('[0-9a-f]{40}(?:[0-9a-f]{24})?',basis['base_blob']))
            lh.check(re.fullmatch('[0-9a-f]{64}',basis['policy_sha256']))
        if 'submission' in basis:
            fields.add('submission')
            submit=basis['submission']
            lh.check(kind in lh.RESOLVABLE and 'pending' not in basis and
                     set(submit)=={'id','prior','target','reason','seal'})
            for name in ('id','prior'):
                lh.check(str(UUID(submit[name]))==submit[name])
            for name in ('target','reason','seal'):
                lh.check(re.fullmatch('[0-9a-f]{64}',submit[name]))
        if kind in lh.EDITOR_KINDS and 'edit_revision' in basis:
            lh.check_number(kind,basis['edit_revision'])
            fields.add('edit_revision')
        lh.check(set(basis)==fields and str(UUID(basis['revision']))==basis['revision'])
        lh.check(re.fullmatch('[0-9a-f]{64}',basis['sha256']))
    return rows


def apply(workspace,client,rows):
    # Device protocols without v2 support must not attest for revision copies.
    sync = getattr(type(client), 'sync_revisions', None)
    pending_v2 = (sync(client) if sync else None) or set()
    root=Path(workspace).absolute()/'.doitqa'
    todo=[row for row in rows if row['action']=='purge'
          and (not pending_v2 or (row['project_id'],row['board_id']) not in pending_v2)]
    if not todo:
        lh.check(not pending_v2)
        return rows
    # No registered workspace stamp on pre-Git copies. Never acknowledge
    # deletion of a folder whose origin we cannot establish.
    if exists(root):
        lh.check(root.resolve(strict=True)==root)
        lh.owned(root)
        admin = root/'.git'
        if exists(admin):
            lh.owned(admin)
        if not exists(admin/'doitqa.json'):
            lh.check(exists(root/'.history-lock') and any(exists(root/name) for name in
                     ('.doitqa-isolate.json','.doitqa-rebuild.json','.doitqa-prior.git')))
        else:
            lh.owned(admin/'doitqa.json',False)
    if not exists(root):
        # The server still recognizes this workspace credential. Bootstrap
        # an empty active repository and scan the old quarantines as usual.
        with lh.history(workspace,client.binding) as (active,_,created):
            client.verify_workspace(active,initial=created)
    lh.check(root.resolve(strict=True)==root)
    lh.owned(root)
    with lh.exclusive(root):
        lh.finish_isolation(root)
        client.verify_workspace(root, require_active=False)
        binding=lh.sha((client.origin+'/'+client.account).encode())
        sources=[]
        pending=[]
        candidates=[root]
        # A workspace can move between volumes. Inspect both locations before
        # acknowledging a purge, regardless of the current device.
        for local in (False, True):
            archive=lh.quarantine_parent(root, local)
            if exists(archive):
                lh.checked_quarantine(root, local, scanning=True)
                candidates.extend(sorted(archive.iterdir()))
        for source in candidates:
            lh.owned(source)
            label=None
            if source!=root:
                label=lh.file_bytes(source/'scope.json')
                if label is not None and json.loads(label)!=dict(root=str(root),binding=binding):
                    for name in ('history.git','.doitqa-prior.git'):
                        admin=source/name
                        if exists(admin):
                            lh.owned(admin)
                            raw=lh.file_bytes(admin/'doitqa.json')
                            if raw:
                                marker=json.loads(raw)
                                lh.check(marker['root']!=str(root) or marker['binding']!=binding)
                    continue
                # Never acknowledge while a crashed isolation may still hold
                # retained blobs in a not-yet-published replacement.
                lh.check(not exists(source/'.git'))
                if not any(exists(source/name) for name in ('history.git','.doitqa-prior.git','references','.doitqa-rebuild.json')):
                    continue
            data=lh.file_bytes(source/'.doitqa-rebuild.json')
            if data is not None:
                state=json.loads(data)['receipt']
            else:
                admin=source/('.git' if source==root else 'history.git')
                lh.owned(admin)
                state=json.loads(lh.file_bytes(admin/'doitqa.json'))
            if state['root']!=str(root) or state['binding']!=binding:
                lh.check(label is None and data is None)
                continue
            if data is not None:
                lh.check(state['directive'] in todo)
                pending.append(state['directive'])
            sources.append(source)
        todo.sort(key=lambda row: row not in pending)
        for row in todo:
            for key in ('operation_id','project_id','board_id'):
                lh.check(str(UUID(row[key]))==row[key])
            client.verify_workspace(root, require_active=False)
            current=client.request(dict(action='poll'))
            if row not in current:
                rows=current
                continue
            matched=False
            for source in sources:
                lh.owned(source)
                if promote(source,root,client,row,source!=root):
                    matched=True
                    purge_work(source,row['project_id'],row['board_id'])
            lh.check(matched)
            edits=lh.withdrawn_edits(root,binding,row['project_id'],row['board_id'])
            if edits is not None:
                for path in edits.iterdir():
                    lh.owned(path,False)
                    path.unlink()
                lh.sync_directory(edits)
                edits.rmdir()
                lh.sync_directory(edits.parent)
            # A download from before this operation must never resurrect it.
            client.reject(root,row['project_id'],row['board_id'])
            rows=client.request(dict(row,action='acknowledge'))
            lh.check(row not in rows)
    lh.check(not pending_v2)
    return rows
