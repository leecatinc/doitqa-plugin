"""Read one explicit revision or compare two in an enrolled workspace."""
import argparse
import json
import errno
from pathlib import Path
import sys
from urllib.error import HTTPError

if sys.flags.isolated and __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_history as lh
import revision_store as store


def directives(client):
    data = client._response({'action': 'revision_directives_v2'})
    lh.check(type(data['enabled']) is bool and isinstance(data['revision_directives'], list))
    rows = {}
    for row in data['revision_directives']:
        key = row['project_id'], row['board_id']
        lh.check(all(store.valid_id(x) for x in key) and key not in rows)
        action = row['action']
        lh.check(action in {'hold', 'active', 'disabled', 'purge', 'purged', 'acknowledged'})
        if row['operation_id'] is None:
            lh.check(action in {'hold','active','disabled'} and row['generation'] is None)
        else:
            lh.check(action not in {'active','disabled'} and store.valid_id(row['operation_id'])
                     and type(row['generation']) is int)
        rows[key] = row
    return data['enabled'], rows


def retire(root, binding):
    """Do not delete another account's copies until its holds can be checked."""
    if not lh.exists(root/'revision-cache'):
        return
    store.private(root/'revision-cache')
    lh.check(store.HEX.fullmatch(binding))
    base = root/'revision-cache'
    previous = base/binding
    retired = base/('.retired-'+binding)
    if lh.exists(previous) or lh.exists(retired):
        marker = root/('.revision-retire-'+binding)
        if not lh.exists(marker):
            lh.put(marker, binding.encode())
        lh.check(lh.file_bytes(marker)==binding.encode())
        if lh.exists(previous):
            store.private(previous)
            lh.check(not lh.exists(retired))
            previous.rename(retired)
            lh.sync_directory(base)
        store.private(retired)


def withdraw(root, client, project=None, board=None):
    if not lh.exists(root/'revision-cache'):
        return
    lh.check(client is not None and client.root==root)
    client.verify_workspace(root,require_active=False,existing_only=True)
    if project is None:
        retire(root,client.binding)
        sync_locked(client)
    elif store.folder(client,project,board) is not None:
        row = directives(client)[1].get((project,board))
        lh.check(row and row['action']!='hold')
        store.discard(client,project,board)


def sync_locked(client, *, defer=False):
    """Caller holds .history-lock and verified the account's enrollment stamp."""
    enabled, rows = directives(client)
    marker = client.root/('.revision-retire-'+client.binding)
    base = client.root/'revision-cache'
    if lh.exists(base):
        store.private(base)
        if lh.exists(base/('.retired-'+client.binding)):
            retire(client.root,client.binding)
    retiring = lh.exists(marker)
    if retiring:
        lh.check(lh.file_bytes(marker)==client.binding.encode())
        retire(client.root,client.binding)
    for key, row in rows.items():
        action = row['action']
        if action == 'hold':
            continue
        if action == 'active' and not retiring:
            for path in store.stale(client,*key,row['policy_prefix']):
                lh.check(directives(client)[1].get(key) == row)
                store.remove(path)
            continue
        if action != 'purge' and store.folder(client, *key) is None:
            continue
        lh.check(directives(client)[1].get(key) == row)
        store.discard(client, *key)
        if action == 'purge':
            lh.check(directives(client)[1].get(key) == row)
            client._response(dict(action='revision_ack_v2', account=client.account, device_id=client.id,
                                  project_id=key[0], board_id=key[1], operation_id=row['operation_id'],
                                  generation=row['generation']))
    if not enabled and not any(row['action']=='hold' for row in rows.values()):
        marker_path = client.root/('.revision-disabled-'+client.binding)
        if not lh.exists(marker_path):
            lh.put(marker_path,b'cleaned')
        lh.check(lh.file_bytes(marker_path)==b'cleaned')
    if any(row['action']=='purge' for row in rows.values()):
        enabled, rows = directives(client)
    if any(row['action'] in ('hold','purge') for row in rows.values()):
        lh.check(defer)
        return enabled, rows
    if retiring:
        root = client.root/'revision-cache'/('.retired-'+client.binding)
        if lh.exists(root):
            store.private(root)
            for project in root.iterdir():
                store.private(project)
                lh.check(store.valid_id(project.name) and not any(project.iterdir()))
                project.rmdir()
            root.rmdir()
            lh.sync_directory(root.parent)
        marker.unlink()
        lh.sync_directory(client.root)
    return enabled, rows


def synchronize(client, *, defer=False):
    root = client.root
    if lh.exists(root):
        lh.check(root.resolve(strict=True) == root)
        lh.owned(root)
    if not lh.exists(root) or not lh.exists(root/('.device-'+client.binding)):
        # No device stamp means no authority to acknowledge a purge.
        lh.check(all(row['action'] in ('acknowledged','purged')
                     for row in directives(client)[1].values()))
        base = root/'revision-cache'
        if lh.exists(base):
            store.private(base)
            lh.check(not lh.exists(base/client.binding)
                     and not lh.exists(base/('.retired-'+client.binding)))
        return
    with lh.exclusive(root,create=False):
        client.verify_workspace(root,require_active=False,existing_only=True)
        lh.finish_isolation(root)
        _, rows = sync_locked(client,defer=defer)
        return {key for key,row in rows.items() if row['action'] in ('hold','purge')}


def allowed(client, project, board):
    enabled, rows = directives(client)
    return (enabled and rows.get((project,board),{}).get('action') == 'active'
            and not any(r['action'] in ('hold','purge') for r in rows.values()))


def read(client, project, board, kind, item, revision, base=None):
    ids = [revision] if base is None else [revision, base]
    lh.check(kind in store.KINDS and len(set(ids)) == len(ids)
             and all(store.valid_id(i) for i in [project,board,item,*ids]))
    with lh.enrolled(client.root,client):
        lh.check(not lh.exists(client.root/'.doitqa-isolate.json'))
        lh.parent_guard(client.root.parent)
        lh.inspect_repo(client.root,client.binding)
        lh.check(not lh.git(client.root,'ls-files','--','revision-cache'))
        client.authorize(client.root,project,board,False)
        enabled, rows = sync_locked(client)
        key = project,board
        lh.check(enabled and (key not in rows or rows[key]['action']=='active'))
        local = {}
        if key in rows:
            for rev in ids:
                candidate = store.candidate(client,project,board,kind,item,rev)
                if candidate is not None:
                    local[rev] = candidate
        args = dict(action='revision_read_v2',kind=kind,id=item,revision=revision,
                    offers=[v[0] for v in local.values()])
        if base:
            args['base']=base
        try:
            reply = client._response(args)
            if reply['status']=='disabled':
                sync_locked(client)
                raise lh.UnsafeWorkspace('Revision retention disabled')
            lh.check((reply['project_id'],reply['board_id']) == key)
            data = reply['data']
            if reply['status']=='online':
                if key in rows:
                    lh.check(allowed(client,*key))
                    store.discard(client,*key)
                return data
            lh.check(reply['status']=='prepared' and store.valid_id(reply['read_id'])
                     and [s['revision'] for s in reply['sides']] == ids)
            parts = [data] if not base else [data,data['base']]
            for rev,side,part in zip(ids,reply['sides'],parts):
                lh.check(part['version']['revision']==rev and store.valid_id(side['proof_id']))
                if side['hit']:
                    lh.check(rev in local and part['body'] is None)
                    part['body'] = local[rev][1]
                raw = part['body'].encode('utf-8')
                lh.check(len(raw)==side['bytes'] and lh.sha(raw)==side['digest'])
            if base:
                data['body_changed'] = parts[0]['body'] != parts[1]['body']
            def confirm():
                confirmed = client._response(dict(action='revision_confirm_v2',read_id=reply['read_id']))
                if confirmed['status']=='disabled':
                    sync_locked(client)
                    raise lh.UnsafeWorkspace('Revision retention disabled')
                lh.check(confirmed['status']=='confirmed' and confirmed['read_id']==reply['read_id']
                         and (confirmed['project_id'],confirmed['board_id'])==key
                         and confirmed['expires_at']==reply['expires_at'] and store.unexpired(reply['expires_at']))

            confirm()
            client.verify_workspace(client.root,existing_only=True)
            # Refresh both confirmed hits before making room for a missing side.
            for side in reply['sides']:
                if side['hit']:
                    try:
                        store.mark_used(client,*key,kind,item,side['revision'])
                    except OSError:
                        pass  # Optional eviction metadata, never a source of authorization.
            if any(not side['hit'] for side in reply['sides']):
                active, current = directives(client)
                prefix = current.get(key,{}).get('policy_prefix')
                lh.check(active and prefix and current[key]['action']=='active'
                         and all(r['action'] not in ('hold','purge') for r in current.values()))
                for side,part in zip(reply['sides'],parts):
                    lh.check(side['policy_revision'].startswith(prefix))
                    if side['hit']:
                        continue
                    try:
                        store.install(client,*key,kind,item,side,part['body'],allowed=lambda p,b:allowed(client,p,b))
                    except OSError as error:
                        if error.errno not in (errno.ENOSPC,getattr(errno,'EDQUOT',-1),errno.EROFS,errno.EIO):
                            raise
                confirm()
        except HTTPError as error:
            changed = False
            if error.code == 409:
                try:
                    changed = json.loads(error.read(4096)).get('error') == 'revision_changed'
                except (ValueError, AttributeError):
                    pass
            if (changed or error.code in (403,404,410)) and allowed(client,*key):
                store.discard(client,*key)
            raise
        return data


def main():
    from managed_device import Device
    import managed_purge
    from uuid import UUID
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('account','project','board','item','revision','base'):
        parser.add_argument('--'+key,type=lambda value:str(UUID(value)),required=key!='base')
    parser.add_argument('--kind',choices=sorted(store.KINDS),required=True)
    args = parser.parse_args()
    try:
        root = Path.cwd()
        from managed_device import origin
        binding = lh.sha((origin()+'/'+args.account).encode())
        if not lh.exists(root/'.doitqa'/('.device-'+binding)):
            print('등록된 작업 공간이 없습니다. 온라인에서 판본을 조회해 주세요.',file=sys.stderr)
            return 1
        client=Device(root,args.account)
        rows = managed_purge.apply(root,client,client.register())
        lh.check(all(row['action']=='purged' for row in rows))
        result = read(client,args.project,args.board,args.kind,args.item,args.revision,args.base)
        sys.stdout.buffer.write(json.dumps(result,ensure_ascii=False).encode('utf-8')+b'\n')
    except Exception:
        print('판본을 확인할 수 없습니다. 연결과 접근 권한, 보존 상태를 확인해 주세요.',file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
