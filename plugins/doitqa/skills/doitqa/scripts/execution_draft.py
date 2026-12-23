"""Read, compare or checkpoint authorized drafts. Publishing requires explicit interactive confirmation."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from time import monotonic, time
from uuid import UUID
from http.client import HTTPException
from urllib.error import HTTPError

if sys.flags.isolated:
    sys.path.insert(0,str(Path(__file__).resolve().parent))
import local_history as lh
import managed_device
import managed_purge
from reference_cache import git_available, path_for


def same_fields(left,right):
    # JSON has one numeric type. Python also treats True as 1 and False as 0.
    if type(left) is not type(right):
        return (type(left) in (int,float) and type(right) in (int,float)
                and abs(left)<9e15 and left==right)
    if isinstance(left,dict):
        return left.keys()==right.keys() and all(same_fields(v,right[k]) for k,v in left.items())
    if isinstance(left,list):
        return len(left)==len(right) and all(same_fields(x,y) for x,y in zip(left,right))
    return left==right


@contextmanager
def session(root,client,git):
    if git:
        with lh.history(root.parent,client.binding,switch=True,client=client) as active:
            yield active
        return
    # Without Git, require a previously enrolled store. Never switch accounts or repair Git.
    with lh.enrolled(root,client):
        state=verify_offline(root,client)
        yield root,state,False
        lh.check(verify_offline(root,client)==state)


def verify_offline(root,client):
    for name in ('.doitqa-isolate.json','.doitqa-prior.git','.doitqa-next',
                 '.doitqa-rebuild.json','.git/doitqa.pending','.git/index.lock'):
        lh.check(not lh.exists(root/name))
    lh.owned(root/'.git')
    state=json.loads(lh.file_bytes(root/'.git/doitqa.json'))
    lh.check(state['binding']==client.binding and state['root']==str(root))
    lh.check(state['config']==lh.sha(lh.file_bytes(root/'.git/config')))
    lh.check(lh.file_bytes(root/'.gitignore')==b'/*\n')
    lh.check(lh.file_bytes(root/'.git/HEAD')==b'ref: refs/heads/doitqa\n')
    lh.verify_offline_refs(root)
    ref=lh.file_bytes(root/'.git/refs/heads/doitqa')
    index=lh.file_bytes(root/'.git/index')
    if state['head']:
        lh.check(ref==(state['head']+'\n').encode() and index is not None)
        lh.check(lh.sha(index)==state.get('index_sha256'))
    else:
        lh.check(ref is None and index is None)
    return state


class _Recovered(Exception):
    """A prior publication committed after our first receipt check."""


def run(workspace,client,project,board,kind,item,revision,**options):
    return _deliver(workspace,client,project,board,kind,item,revision,serialize=False,**options)


def _deliver(*args,serialize,**options):
    try:
        result=_run(*args,**options)
    except _Recovered as recovery:
        result=recovery.args[0]
    deadline=result.pop('_temporary_deadline',None)
    output=json.dumps(result) if serialize else result
    if deadline is not None:
        # Include transport, withdrawal of older copies, lock release and encoding.
        # Wall time also covers machines suspended during the request.
        lh.check(monotonic()<deadline[0] and time()<deadline[1])
    return output


def _run(workspace,client,project,board,kind,item,revision,*,edit_revision=None,edit=None,base_sha=None,policy=None,compare=False,desktop=False,desktop_policy=None,resolve=None,approve=None,manual=None):
    directives=managed_purge.apply(workspace,client,client.register())
    lh.check(all(row['action']=='purged' for row in directives))
    lh.check(all(str(UUID(value))==value for value in (project,board,item,revision)))
    editor=kind in lh.EDITOR_KINDS
    lh.check(kind in lh.DRAFT_KINDS)
    lh.check_number(kind,edit_revision)
    path=lh.work_path(kind,project,board,item,'json')
    def projection(binding):
        start=monotonic(),time()
        row,base=client.execution_draft(project,board,kind,item,revision,edit_revision=edit_revision)
        lh.check(row['edit_revision']==(edit_revision if edit_revision is not None else revision))
        lh.check(row['binding']==binding)
        lh.check((row['project'],row['board'],row['kind'],row['id'],row['version'])==
                 (project,board,kind,item,revision))
        lh.check(lh.sha(base)==row['sha256'])
        fields=lh.draft_payload(row,base,temporary=True)
        if not row['local_history_allowed']:
            row=dict(row,_temporary_deadline=tuple(t+row['temp_copy_ttl'] for t in start))
        return row,base,fields

    def receipt(row,created):
        extra={} if row['local_history_allowed'] else {'_temporary_deadline':row['_temporary_deadline']}
        return dict(extra,history_created=created,revision=revision,sha256=row['sha256'],
                    edit_revision=row['edit_revision'],attachment_refs=row.get('attachment_refs',[]),
                    policy_revision=row['policy_revision'],saved_to_server=False,
                    local_history_allowed=row['local_history_allowed'],ai_auto_apply_allowed=False)

    def validate_edit(row, original):
        lh.check(row['local_history_allowed'] is True)
        if desktop and desktop_policy is not None:
            lh.check(row['policy_revision']==desktop_policy)
        if not desktop:
            lh.check(row['policy_revision']==policy and base_sha==row['sha256'])
        lh.check(len(edit)<=(8_000_000 if editor else 204800))
        proposal=lh.draft_payload(row,edit)
        if kind=='scenario':
            lh.check(set(proposal['case_ids'])==set(original['case_ids']))
        return {**original,**proposal} if kind=="result" else proposal

    root=Path(workspace).absolute()/'.doitqa'
    git=git_available()
    if resolve:
        lh.check(not compare and not desktop and kind in lh.RESOLVABLE
                 and resolve in ('hold','local','server','merged','manual','verify'))
        compare=True
    if compare:
        lh.check(edit is None and base_sha is None and policy is None and lh.exists(root))
    if not lh.exists(root):
        # A first refusal must not create a repository or change parent excludes.
        lh.check(root.parent.resolve(strict=True)==root.parent)
        lh.owned(root.parent)
        row,_,fields=projection(client.binding)
        if edit is not None:
            lh.check(git)
            if same_fields(validate_edit(row,fields),fields):
                if lh.exists(root):
                    lh.reject_existing_history(root)
                return dict(receipt(row,False),checkpointed=False)
            if desktop:
                base_sha,policy=row['sha256'],row['policy_revision']
        if not git or not row['local_history_allowed']:
            lh.check(edit is None and not lh.exists(root))
            return dict(receipt(row,False),editable_fields=fields)
    with session(root,client,git) as (root,state,created):
        relative='references/draft-index/'+project+'/'+board+'.json'
        withdrawn=False
        def withdraw():
            nonlocal withdrawn
            if withdrawn:
                return
            withdrawn=True
            import revision_client
            revision_client.withdraw(root,client,project,board)
            preserved=set()
            # Denial can cover the board even if this item was never cached.
            # Move the mixed Git store intact, leaving unrelated work files in place.
            folders=[lh.work_path(k,project,board,item,'json').rsplit('/',1)[0]
                     for k in lh.DRAFT_KINDS]
            if not git:
                lh.check(verify_offline(root,client)==state)
                marker=lh.pending_rotation(root,client.binding)
                if not lh.exists(marker):
                    lh.put(marker,client.binding.encode())
            # A crash between hash-object and update-index can leave the first
            # blob outside HEAD. The private recovery index records this case.
            elif (state.get('unpublished') or any((root/'.git').glob('doitqa.incomplete.*')) or
                  (state['head'] and lh.git(root,'ls-tree','HEAD','--',*folders))):
                preserved=lh.isolate(root,state,client.binding,client=client,excluded=(project,board,kind+'/'+item))
            # A different board's refusal may already have rotated this repository.
            folder=root
            for part in ('references','draft-index',project):
                folder=folder/part
                if not lh.exists(folder):
                    return
                lh.owned(folder)
            index=folder/(board+'.json')
            old=lh.file_bytes(index)
            if old is not None:
                records=managed_purge.draft_records(old)
                keep={k:v for k,v in records.items() if (project,board,k) in preserved}
                if not git:
                    # Retain only authenticated metadata for a later Git-enabled
                    # recheck. Never read a blob or use an edit without Git.
                    for key,basis in records.items():
                        if key==kind+'/'+item or (basis.get('pending') and not lh.has_draft_intent(basis)):
                            continue
                        category,sibling=key.split('/')
                        try:
                            client.authorize(root,project,board,False)
                            lh.recheck_draft(client,project,board,category,sibling,basis)
                        except HTTPError as error:
                            if error.code not in (408,429) and error.code<500:
                                continue
                        except (OSError, HTTPException):
                            # No access until rechecked. Retain hashes only.
                            pass
                        except (KeyError,ValueError,TypeError,AttributeError):
                            continue
                        keep[key]=basis
                if not git:
                    lh.check(verify_offline(root,client)==state)
                lh.check(old==lh.file_bytes(index))
                if keep:
                    lh.put(index,lh.encode(keep),old)
                else:
                    index.unlink()
                    lh.sync_directory(index.parent)
        submission=None
        def verify_submission():
            from execution_resolution import verify
            try:
                return verify(client,root,state,project,board,kind,item,submission['prior'],path,index,withdraw,None if git else client)
            except HTTPError as error:
                if error.code in (401,403,404):
                    withdraw()
                raise
        observed_policy=None
        def fetch(initial):
            nonlocal observed_policy
            try:
                client.authorize(root,project,board,initial)
                row,base,fields=projection(state['binding'])
            except (HTTPError,lh.UnsafeWorkspace,KeyError,ValueError,TypeError,AttributeError) as error:
                if submission and isinstance(error,HTTPError) and error.code in (404,409):
                    retry=verify_submission()
                    if resolve:
                        raise _Recovered(retry)
                    raise lh.UnsafeWorkspace('Refresh the current execution head') from error
                if isinstance(error,HTTPError) and error.code not in (401,403,404):
                    raise
                withdraw()
                raise
            if row['local_history_allowed'] is not True:
                withdraw()
            elif observed_policy is not None and row['policy_revision']!=observed_policy:
                withdraw()
                raise lh.UnsafeWorkspace('Policy changed during approval')
            observed_policy=row['policy_revision']
            return row,base,fields
        verified=None
        # Read the previous policy stamp before any reuse, including run notes.
        index=root/relative
        raw=None
        for folder in reversed(index.relative_to(root).parents):
            if not lh.exists(root/folder):
                break
            lh.owned(root/folder)
        else:
            raw=lh.file_bytes(index)
        previous=managed_purge.draft_records(raw).get(kind+'/'+item,{}) if raw else {}
        if kind in lh.RESOLVABLE:
            submission=previous.get('submission')
            if submission:
                if not git:
                    import draft_reader
                    draft_reader.ready(root,state,client)
                verified=verify_submission()
                if resolve=='verify' or (resolve and verified['status']!='unconfirmed'):
                    return verified
                lh.check(verified['revision']==revision)
                if verified['status']!='unconfirmed' and not verified.get('git_sync_pending'):
                    submission=None
            else:
                lh.check(resolve!='verify')
        row,base,original=fetch(created)
        if (row['local_history_allowed'] and previous.get('policy_sha256') and
                previous['policy_sha256'] != lh.sha(row['policy_revision'].encode())):
            withdraw()
            raise lh.UnsafeWorkspace('Recheck the current board policy')
        result=receipt(row,created)
        if not git and verified and verified.get('git_sync_pending'):
            lh.check((row['version'],row['edit_revision'],row['sha256'])==
                     (verified['revision'],verified['edit_revision'],verified['sha256']))
            draft_reader.validate(root,state,index,raw,path,client)
            result['git_sync_pending']=True
            if compare:
                return dict(result,comparison={name:'unchanged' for name in original},
                            conflicted=False,base_revision=revision,base_sha256=row['sha256'],
                            local_sha256=row['sha256'])
        if git and row['local_history_allowed'] and (compare or edit is not None) and state['head']:
            journal=path_for(root,relative)
            saved=lh.file_bytes(journal)
            entries=managed_purge.draft_records(saved) if saved else {}
            active=entries.get(kind+'/'+item,{})
            if active.get('deferred') and lh.git(root,'ls-tree',state['head'],'--',path):
                import draft_reader
                from execution_resolution import stable,accept
                stable(root,state,journal,saved,path)
                current=draft_reader.matches(client,path,active,row)
                lh.check(active['policy_sha256']==lh.sha(row['policy_revision'].encode()))
                committed=lh.git(root,'cat-file','blob',state['head']+':'+path)
                choice=active['deferred']
                lh.check(lh.sha(committed) in (active['work_sha256'],choice['sha256']))
                lh.check(fetch(False)==(row,base,original))
                stable(root,state,journal,saved,path)
                if current:
                    accept(root,state,journal,saved,entries,kind+'/'+item,path,row,base)
                else:
                    # The approved checkpoint may already be in HEAD even if
                    # we crashed before updating this signed decision.
                    # Identical work before and after the choice is not
                    # evidence of an interrupted commit.
                    landed=lh.sha(committed)==choice['sha256']!=active['work_sha256']
                    if landed:
                        active.update(revision=choice['revision'],sha256=choice['sha256'],
                                      work_sha256=choice['sha256'],base_blob=lh.git(
                                          root,'rev-parse',state['head']+':'+path).strip().decode())
                        if kind in lh.NUMBERED_KINDS:
                            active['edit_revision']=choice['edit_revision']
                    # A stale, unapplied choice cannot authorize a write on
                    # comparison. Keep it until a new edit or explicit choice.
                    if landed or edit is not None:
                        del active['deferred']
                        lh.put(journal,lh.encode(entries),saved)
            # Isolation may have removed this path while keeping other boards.
            # A stale marker alone cannot authorize a comparison or replay.
            elif lh.has_draft_intent(active) or active.get('pending'):
                from execution_resolution import stable
                stable(root,state,journal,saved,path)
                if not lh.git(root,'ls-tree',state['head'],'--',path):
                    # Prune only this reauthorized path, under the same lock.
                    # No other board's index or submission receipt is touched.
                    del entries[kind+'/'+item]
                elif lh.has_draft_intent(active):
                    lh.recover_draft_intent(root,state['head'],path,active)
                updated=lh.encode(entries)
                if updated!=saved:
                    stable(root,state,journal,saved,path)
                    lh.put(journal,updated,saved)
        if compare:
            lh.check(row['local_history_allowed'] is True and state['head'])
            if git:
                index=path_for(root,relative)
            else:
                import draft_reader
                draft_reader.ready(root,state,client)
                index=root/relative
                for folder in reversed(index.relative_to(root).parents):
                    lh.owned(root/folder)
            old=lh.file_bytes(index)
            lh.check(old is not None and not lh.exists(root/path))
            basis=managed_purge.draft_records(old).get(kind+'/'+item)
            lh.check(basis and not basis.get('pending') and basis.get('policy_sha256')==lh.sha(row['policy_revision'].encode()))
            blob=basis['base_blob']
            git_index=root/'.git/index'
            snapshot=lh.file_bytes(git_index)
            if not git:
                lh.check(not lh.has_draft_intent(basis))
                if basis.get('submission'):
                    # A periodic comparison may inspect only the same pending order.
                    lh.check(verified and verified['status']=='unconfirmed' and basis['submission']==submission)
                original_basis=basis
                prior,work,basis=draft_reader.comparison_pair(root,state,path,original_basis,client,row)
            else:
                lh.check(snapshot and not lh.git(root,'diff','--cached','--no-ext-diff','--no-textconv','--name-only','-z'))
                head=state['head']
                # Purging a sibling board rewrites commit ids but retains this path's blobs.
                history=lh.git(root,'log','--format=','--raw','--no-abbrev','--no-renames',head,'--',path)
                lh.check(any(line.endswith(b'\t'+path.encode()) and line.split()[3]==blob.encode()
                             for line in history.splitlines() if line.startswith(b':')))
                prior=lh.git(root,'cat-file','blob',blob)
                work=lh.git(root,'cat-file','blob',head+':'+path)
            lh.check(lh.sha(prior)==basis['sha256'])
            lh.check(basis.get('work_sha256')==lh.sha(work))
            # Require the current schema and current attachment visibility even for older bytes.
            ancestor=lh.draft_payload(row,prior)
            local=lh.draft_payload(row,work)
            # A result correction is a patch. Omitted fields keep their original value.
            if kind=='result':
                local={**ancestor,**local}
            changes={}
            absent=object()
            for field in sorted(ancestor.keys() | local.keys() | original.keys()):
                a,b,c=(v.get(field,absent) for v in (ancestor,local,original))
                changes[field]=('unchanged' if a==b==c else 'same_change' if b==c
                                else 'server' if a==b else 'local' if a==c else 'conflict')
            lh.check(fetch(False)==(row,base,original))
            if git:
                lh.check(lh.inspect_repo(root,state['binding'])==state and lh.head(root)==head)
            else:
                draft_reader.ready(root,state,client)
                lh.check(draft_reader.comparison_pair(root,state,path,original_basis,client,row)==(prior,work,basis))
                draft_reader.ready(root,state,client)
            lh.check(lh.file_bytes(index)==old and not lh.exists(root/path))
            lh.check(lh.file_bytes(git_index)==snapshot and not lh.exists(root/'.git/index.lock'))
            if not git and original_basis.get('deferred'):
                if not basis.get('deferred'):
                    # Finish the previously authorized Git commit's metadata.
                    records=managed_purge.draft_records(old)
                    records[kind+'/'+item]=basis
                    revised=lh.encode(records)
                    lh.put(index,revised,old)
                    old=revised
                elif draft_reader.matches(client,path,basis,row):
                    changes={name:'unchanged' for name in original}
                    if not resolve:
                        return dict(result,comparison=changes,conflicted=False,base_revision=revision,
                                    base_sha256=row['sha256'],local_sha256=row['sha256'],git_sync_pending=True)
                    # An earlier server choice does not decide a later request.
                    # Review a new manual edit against the selected projection.
                    ancestor=local=original
            if resolve:
                from execution_resolution import decide
                try:
                    return decide(client,root,state,row,original,local,changes,path,index,old,
                                  resolve,approve,lambda:lh.check(fetch(False)==(row,base,original)),withdraw,ancestor,manual,None if git else client)
                except HTTPError as error:
                    if error.code in (401,403,404):
                        withdraw()
                    raise
            # Do not disclose historical values based solely on current read permission.
            return dict(result,comparison=changes,conflicted='conflict' in changes.values(),
                        base_revision=basis['revision'],base_sha256=basis['sha256'],local_sha256=lh.sha(work))
        if edit is None:
            return dict(result,editable_fields=original)
        lh.check(git)
        if desktop:
            if base_sha is not None:
                lh.check((row['sha256'],row['policy_revision'])==(base_sha,policy))
            base_sha,policy=row['sha256'],row['policy_revision']
        proposal=validate_edit(row,original)
        if same_fields(proposal,original):
            if not state['head'] or not lh.git(root,'ls-tree',state['head'],'--',path):
                return dict(result,checkpointed=False)
            # A revert must replace an existing local edit with the exact base.
            edit=base
        # The entire selected base is reauthorized before any blob or index is written.
        lh.check(not lh.exists(root/path))
        lh.check(fetch(False)==(row,base,original))
        lh.check(not lh.exists(root/path))
        index=path_for(root,relative)
        old=lh.file_bytes(index)
        records=managed_purge.draft_records(old) if old is not None else {}
        key=kind+'/'+item
        basis=dict(revision=revision,sha256=row['sha256'],policy_sha256=lh.sha(policy.encode()))
        if edit_revision is not None:
            basis['edit_revision']=edit_revision
        previous=state['head']
        basis['base_blob']=lh.git(root,'hash-object','--no-filters','--stdin',data=base).strip().decode()
        prior=records.get(key,{})
        lh.check(not prior.get("submission"))
        expected=dict(basis,work_sha256=lh.sha(edit))
        present=state['head'] and lh.git(root,'ls-tree',state['head'],'--',path)
        same_base=all(prior.get(k)==v for k,v in basis.items())
        if present and not same_base:
            # A new checkout is not consent to replace the base of an unsent edit.
            # Check the committed bytes, not just the untracked draft index.
            current=lh.git(root,'cat-file','blob',previous+':'+path)
            actual=lh.sha(current)
            if prior.get('pending'):
                lh.check(actual in (prior['sha256'],row['sha256'],prior.get('previous_clean')))
            else:
                lh.check(actual==prior.get('work_sha256'))
                if actual not in (prior['sha256'],row['sha256']):
                    return dict(result,checkpointed=False,review_required=True)
        if not present or not same_base or prior.get('pending'):
            # Publish an intent before the base, then record the path revision of this base.
            # Prior repetitions of the same A→B content never prove this operation ran.
            prepared=prior.get('prepared')
            resumed=False
            if present and prepared and prior==dict(expected,pending=True,prepared=prepared):
                # The path's sequence survives rebuilding the store after a sibling purge.
                # A commit id belonging to the old store does not.
                versions=lh.git(root,'rev-list','--reverse',previous,'--',path).splitlines()
                if type(prepared) is int:
                    lh.check(prepared<=len(versions)<=prepared+1)
                    base_commit=versions[prepared-1].decode()
                    lh.check(lh.git(root,'cat-file','blob',base_commit+':'+path)==base)
                    lh.check(len(versions)==prepared or lh.git(root,'cat-file','blob',previous+':'+path)==edit)
                    resumed=True
            if not resumed:
                records[key]=dict(expected,pending=True)
                if present:
                    # Only reached after confirming there is no outstanding edit.
                    records[key]['previous_clean']=lh.sha(lh.git(root,'cat-file','blob',previous+':'+path))
                intent=lh.encode(records)
                if intent!=old:
                    lh.put(index,intent,old)
                    old=intent
                base_commit=lh.checkpoint(root,state,row,base,'base')
                records[key].pop('previous_clean',None)
                records[key]['prepared']=int(lh.git(root,'rev-list','--count',base_commit,'--',path))
                staged=lh.encode(records)
                lh.put(index,staged,old)
                old=staged
        elif prior.get('work_sha256')!=expected['work_sha256']:
            current=lh.git(root,'cat-file','blob',previous+':'+path)
            lh.check(lh.sha(current)==prior.get('work_sha256'))
            # Electron and the CLI can serialize an identical structured edit
            # differently. Keep the already checked-in bytes and digest.
            # The current blob is already bound to the recorded digest. Its
            # old attachment pins need not be authorized for a clean replacement.
            # validate_edit checked the new bytes against the current manifest.
            if not prior.get('editing') and edit!=base and same_fields(
                    json.loads(current.decode('utf-8')),json.loads(edit.decode('utf-8'))):
                lh.check(lh.checkpoint(root,state,row,current,'edit')==previous)
                return dict(result,checkpointed=False,local_sha256=prior['work_sha256'])
            prior['editing']=expected['work_sha256']
            intent=lh.encode(records)
            lh.put(index,intent,old)
            old=intent
        commit=lh.checkpoint(root,state,row,edit,'edit')
        records[key]=expected
        if lh.encode(records)!=old:
            lh.put(index,lh.encode(records),old)
        return dict(result,checkpointed=commit!=previous,local_sha256=lh.sha(edit))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for field in ('account','project','board','item','revision'):
        parser.add_argument('--'+field,required=True,type=lambda v:str(UUID(v)))
    parser.add_argument('--kind',required=True,choices=lh.DRAFT_KINDS)
    parser.add_argument('--edit-revision',type=int)
    parser.add_argument('--compare',action='store_true')
    parser.add_argument('--resolve',choices=('hold','local','server','merged','manual','verify'))
    parser.add_argument('--checkpoint-base-sha')
    parser.add_argument('--policy-revision')
    args=parser.parse_args()
    lh.check((args.checkpoint_base_sha is None)==(args.policy_revision is None))
    workspace=Path.cwd()
    os.umask(0o077)
    try:
        client=managed_device.Device(workspace,args.account)
    except lh.UnsafeWorkspace:
        client=managed_device.Device.recover(workspace,args.account)
    data=sys.stdin.buffer.read(8_000_001 if args.kind in lh.EDITOR_KINDS else 204801) if args.checkpoint_base_sha is not None else None
    result=_deliver(workspace,client,args.project,args.board,args.kind,args.item,args.revision,
               serialize=True,edit_revision=args.edit_revision,edit=data,base_sha=args.checkpoint_base_sha,policy=args.policy_revision,compare=args.compare,resolve=args.resolve)
    print(result)


if __name__=='__main__':
    try:
        main()
    except lh.HistoryBusy:
        sys.exit(lh.BUSY_MESSAGE)
    except Exception:
        sys.exit('DoItQA could not verify this draft. Keep your edit and check the current server version.')
