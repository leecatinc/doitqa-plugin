"""Import the dedicated pre-Git reference cache once. Never follow user paths."""
from contextlib import contextmanager
from uuid import uuid4
import hmac
import json
import re
from pathlib import Path
from uuid import UUID
import local_history as lh


def candidate(directory):
    workspace = Path(directory).absolute()
    lh.check(workspace.resolve(strict=True) == workspace)
    lh.owned(workspace)
    root = workspace / '.doitqa'
    if not lh.exists(root):
        return False
    lh.owned(root)
    if lh.exists(root/'.git'):
        return False
    names = {p.name for p in root.iterdir()}
    if names=={'references','.history-lock'}:
        lh.owned(root/'references')
        if not lh.exists(root/'references/legacy.json'):
            return lh.file_bytes(root/'.history-lock')==b''
    if names == {'references'}:
        return True
    if {'references','.history-lock'} <= names:
        for name in names-{'references','.history-lock','.gitignore'}:
            if not re.fullmatch(r'[.]legacy-init-[0-9a-f]{32}',name):
                return False
        lh.owned(root/'references')
        return lh.exists(root/'references/legacy.json')
    return False


def exact(directory, names):
    lh.owned(directory)
    lh.check({p.name for p in directory.iterdir()} == set(names))


def unique(pairs):
    result = dict(pairs)
    lh.check(len(result) == len(pairs))
    return result


def collect(folder, items, locked):
    from reference_cache import valid_category
    lh.owned(folder)
    raw = lh.file_bytes(folder/'current.json')
    lh.check(raw and len(raw) <= 16*1024*1024)
    manifest = json.loads(raw, object_pairs_hook=unique)
    lh.check(set(manifest) == {'generation','items'} and manifest['items'])
    generation = str(UUID(manifest['generation']))
    lh.check(generation == manifest['generation'])
    exact(folder, ['current.json',generation] + (['sync.lock'] if locked else []))
    if locked:
        exact(folder/'sync.lock', [])
    source = folder/generation
    groups = {'base':set(), 'server':set()}
    for key, row in manifest['items'].items():
        lh.check(key in items and str(UUID(key)) == key)
        lh.check(set(row) == {'category','state','base_hash','sha256','edit_revision','version'})
        lh.check(valid_category(row['category']) and row['state'] in ('current','local','conflict'))
        for group in ('server','base',row['category']):
            groups.setdefault(group,set()).add(key+'.md')
    exact(source,groups)
    for group, names in groups.items():
        exact(source/group,names)
    files = {'current.json':lh.sha(raw)}
    copies = {}
    for key, row in manifest['items'].items():
        doc, remote = items[key]
        for field in ('version','edit_revision'):
            lh.check(type(row[field]) is int and 0 < row[field] == doc[field])
        def read(group):
            path = source/group/(key+'.md')
            lh.owned(path,False)
            lh.check(path.stat().st_size <= 16*1024*1024)
            data = lh.file_bytes(path)
            data.decode('utf-8')
            files[path.relative_to(folder).as_posix()] = lh.sha(data)
            return data
        base, server, local = read('base'), read('server'), read(row['category'])
        lh.check(lh.sha(base)==row['base_hash'] and lh.sha(server)==row['sha256'])
        # The old format did not authenticate historical hashes. A mismatched
        # baseline needs an explicit comparison with an authorized old version.
        lh.check(server==remote and base==remote)
        prior = dict(sha256=row['base_hash'],policy_revision=doc['policy_revision'],
                     version=row['version'],edit_revision=row['edit_revision'])
        copies[key] = (prior,base,local)
    return files,copies


def bootstrap_signature(client,receipt):
    intent = dict(receipt)
    intent.pop('bootstrap',None)
    return hmac.digest(client.journal_key(),lh.encode(['legacy',client.id,intent]),'sha256').hex()


def can_enroll(root,client):
    refs = root/'references'
    if not lh.exists(refs):
        return False
    lh.owned(refs)
    raw = lh.file_bytes(refs/'legacy.json')
    if not raw:
        return False
    receipt = json.loads(raw,object_pairs_hook=unique)
    return (not receipt['complete'] and receipt['binding']==client.binding
            and receipt['root']==lh.directory_identity(root)
            and hmac.compare_digest(receipt['bootstrap'],bootstrap_signature(client,receipt)))


def rollback_exclude(rule):
    if not rule:
        return
    admin = Path(rule['parent'])/'.git'
    lh.owned(admin)
    info = admin/'info'
    lh.owned(info)
    path = info/'exclude'
    lock = info/'exclude.lock'
    block = rule['rule'].encode()
    try:
        lock.touch(mode=0o600,exist_ok=False)
    except FileExistsError:
        return
    try:
        current = lh.file_bytes(path)
        if current and lh.sha(current)==rule['after'] and current.endswith(block):
            prior = current[:-len(block)]
            lh.check(lh.sha(prior)==rule['prior'])
            if rule.get('created'):
                lh.check(not prior and lh.file_bytes(path)==current)
                path.unlink()
                lh.sync_directory(info)
            else:
                lh.put(path,prior,current)
    finally:
        lock.unlink()


@contextmanager
def guarded(root):
    with lh.exclusive(root):
        rule = lh.parent_guard(root.parent)
        try:
            yield rule
        except BaseException:
            # Never unlink the OS lock while another process may hold a handle.
            # An empty existing lock is accepted by candidate() on the next run.
            if not lh.exists(root/'references/legacy.json') and not lh.exists(root/'.git'):
                rollback_exclude(rule)
            raise


def publish_git(root,receipt,binding,rule):
    # Only expose .git after its ownership marker is durable. Never adopt
    # an existing .git, even when a previous migration was interrupted.
    lh.check(re.fullmatch('[0-9a-f]{32}',receipt['stage']))
    stage = root/('.legacy-init-'+receipt['stage'])
    stage.mkdir(mode=0o700,exist_ok=True)
    exact(root,['references','.history-lock','.gitignore',stage.name])
    lh.owned(stage)
    admin = stage/'.git'
    if not lh.exists(admin):
        exact(stage,[])
        lh.initialize(stage,binding,rule)
    exact(stage,['.git'])
    lh.owned(admin)
    marker = admin/'doitqa.json'
    raw = lh.file_bytes(marker)
    exact(admin,['HEAD','config','objects','refs']+(['doitqa.json'] if raw else []))
    exact(admin/'objects',['info','pack'])
    exact(admin/'refs',['heads','tags'])
    for name in ['objects/info','objects/pack','refs/heads','refs/tags']:
        exact(admin/name,[])
    lh.check(lh.file_bytes(admin/'HEAD')==b'ref: refs/heads/doitqa\n')
    config = lh.file_bytes(admin/'config')
    if not raw:
        # Crash between git init and writing the marker. Compare with a
        # pristine configuration from this Git installation before recovery.
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            probe = Path(directory)
            lh.initialize(probe,binding,rule)
            lh.check(config==lh.file_bytes(probe/'.git/config'))
    else:
        state = json.loads(raw)
        lh.check(state['binding']==binding and state['head']=='' and
                 state['root'] in (str(root),str(stage)) and state['config']==lh.sha(config))
    value = dict(binding=binding,root=str(root),config=lh.sha(config),head='',exclude=rule)
    lh.put(marker,lh.encode(value),raw)
    lh.check(not lh.exists(root/'.git'))
    admin.rename(root/'.git')
    stage.rmdir()
    lh.sync_directory(root)


def adopt(directory, client, binding, project, board, scope, items):
    if not candidate(directory):
        return False
    root = Path(directory).absolute()/'.doitqa'
    lh.check(client.origin=='https://doitqa.com')
    parts = [lh.sha(client.account.encode()),project,board,lh.sha(scope.encode())]
    refs = root/'references'
    lh.owned(refs)
    restarting = lh.exists(refs/'legacy.json')
    folder = refs
    for name in parts:
        exact(folder,[name,'legacy.json'] if restarting and folder==refs else [name])
        folder /= name
    if restarting:
        entry = receipt_for(root,project,board)
        lh.check(entry is not None)
        receipt,raw,stored = entry
        lh.check(stored==folder and receipt['binding']==binding and not receipt['complete'])
        lh.check(receipt['root']==lh.directory_identity(root))
        lh.check(hmac.compare_digest(receipt['bootstrap'],bootstrap_signature(client,receipt)))
        lh.check(lh.file_bytes(root/'.gitignore') in (None,b'/*\n'))
    else:
        files, copies = collect(folder,items,False)
    rows = client.request(dict(action='poll'))
    lh.check(all(r['action']=='purged' and (r['project_id'],r['board_id'])!=(project,board) for r in rows))
    with guarded(root) as rule:
        if restarting:
            lh.check(lh.file_bytes(refs/'legacy.json')==raw and not lh.exists(root/'.git'))
            verify_inventory(folder,receipt)
            rule = rule or receipt['rule']
        else:
            exact(root,['references','.history-lock'])
            lock = folder/'sync.lock'
            lock.mkdir(mode=0o700)
            try:
                lh.check(collect(folder,items,True)==(files,copies))
                records = {k:dict(state='migrating',base=v[0],work_hash=lh.sha(v[2]))
                           for k,v in copies.items()}
                receipt = dict(parts=parts,files=files,binding=binding,complete=False,records=records,
                               root=lh.directory_identity(root),rule=rule,stage=uuid4().hex,
                               groups=sorted({n.split('/')[1] for n in files if '/' in n}))
                receipt['bootstrap'] = bootstrap_signature(client,receipt)
                lh.put(refs/'legacy.json',lh.encode(receipt))
            except BaseException:
                if not lh.exists(refs/'legacy.json'):
                    lock.rmdir()
                raise
        if not lh.exists(root/'.gitignore'):
            lh.put(root/'.gitignore',b'/*\n')
        publish_git(root,receipt,binding,rule)
        client.verify_workspace(root,initial=True)
    return True


def receipt_for(root,project,board):
    refs = root/'references'
    if not lh.exists(refs):
        return None
    lh.owned(refs)
    raw = lh.file_bytes(refs/'legacy.json')
    if raw is None:
        return None
    receipt = json.loads(raw,object_pairs_hook=unique)
    account,p,b,scope = receipt['parts']
    lh.check(all(re.fullmatch('[0-9a-f]{64}',v) for v in (account,scope)))
    lh.check(str(UUID(p))==p and str(UUID(b))==b)
    if (p,b)!=(project,board):
        return None
    folder = refs
    for part in receipt['parts']:
        folder /= part
        lh.owned(folder)
    return receipt,raw,folder


def verify_parents(root,receipt):
    parent = root/'references'
    for part in receipt['parts']:
        if parent==root/'references':
            lh.check({p.name for p in parent.iterdir()} <=
                     {part,'legacy.json','work','server','base','index','draft-index'})
        else:
            exact(parent,[part])
        parent /= part


def verify_inventory(folder,receipt,*,partial=False):
    from reference_cache import valid_category
    names = receipt['files']
    generations = {n.split('/')[0] for n in names if '/' in n}
    lh.check(len(generations)==1)
    generation = generations.pop()
    lh.check(str(UUID(generation))==generation)
    expected = {'sync.lock',generation}
    if 'current.json' in names and (not partial or lh.exists(folder/'current.json')):
        expected.add('current.json')
    exact(folder,expected)
    exact(folder/'sync.lock',[])
    source = folder/generation
    exact(source,receipt['groups'])
    groups = {g:set() for g in receipt['groups']}
    for name in names:
        if name!='current.json':
            _,group,filename = name.split('/')
            groups[group].add(filename)
    for group,allowed in groups.items():
        lh.check((group in ('base','server') or valid_category(group)))
        path = source/group
        lh.owned(path)
        found = {p.name for p in path.iterdir()}
        lh.check(found<=allowed if partial else found==allowed)


def seed(root,binding,project,board,items,manifest,*,client):
    from reference_cache import path_for
    entry = receipt_for(root,project,board)
    if not entry or entry[0]['complete']:
        return
    receipt,raw,folder = entry
    lh.check(receipt['binding']==binding and can_enroll(root,client))
    verify_parents(root,receipt)
    records = receipt['records']
    revoked = set(records)-items.keys()
    if revoked:
        purge(root,project,board,revoked,binding=binding,client=client)
        entry = receipt_for(root,project,board)
        if not entry:
            return
        receipt,raw,folder = entry
        records = receipt['records']
    verify_inventory(folder,receipt)
    files = receipt['files']
    grouped = {key:{} for key in records}
    for name,digest in files.items():
        if name=='current.json':
            continue
        path = checked_path(folder,name)
        body = lh.file_bytes(path)
        lh.check(lh.sha(body)==digest)
        group = path.parent.name
        slot = group if group in ('base','server') else 'work'
        lh.check(slot not in grouped[path.stem])
        grouped[path.stem][slot] = body
    copies = {}
    for key,record in records.items():
        lh.check(str(UUID(key))==key and key in items)
        data = grouped[key]
        lh.check(set(data)=={'base','server','work'})
        lh.check(lh.sha(data['base'])==record['base']['sha256'] and lh.sha(data['work'])==record['work_hash'])
        copies[key] = (record['base'],data['base'],data['work'])
    def ensure(path,data):
        if not lh.exists(path):
            lh.put(path,data)
        lh.check(lh.file_bytes(path)==data)
    ensure(manifest,lh.encode(records))
    for key,(prior,base,local) in copies.items():
        rel = lh.work_path('reference',project,board,key,'md')
        baseline = path_for(root,rel.replace('/work/','/base/'))
        ensure(baseline,base)
        ensure(baseline.with_suffix('.json'),lh.encode(prior))
        ensure(path_for(root,rel),local)
    for name,digest in files.items():
        path = checked_path(folder,name)
        lh.check(lh.sha(lh.file_bytes(path))==digest)
        path.chmod(0o400)
    receipt.pop('bootstrap',None)
    receipt['complete'] = True
    lh.put(root/'references/legacy.json',lh.encode(receipt),raw)


def checked_path(folder,name):
    from reference_cache import valid_category
    if name!='current.json':
        generation,group,filename = name.split('/')
        lh.check(str(UUID(generation))==generation and (group in ('base','server') or valid_category(group)))
        lh.check(str(UUID(filename[:-3]))+'.md'==filename)
        lh.owned(folder/generation)
        lh.owned(folder/generation/group)
    return folder/name


def purge(root,project,board,revoked=None,*,binding=None,client=None):
    entry = receipt_for(root,project,board)
    if not entry:
        return
    receipt,raw,folder = entry
    remaining = set(receipt['records'])-revoked if revoked is not None else set()
    if remaining and not receipt['complete']:
        lh.check(client is not None and can_enroll(root,client))
    if remaining==set(receipt['records']):
        return
    verify_parents(root,receipt)
    verify_inventory(folder,receipt,partial=True)
    pending = []
    retained = {}
    for name,digest in receipt['files'].items():
        path = checked_path(folder,name)
        if path.stem in remaining:
            retained[name] = digest
            continue
        data = lh.file_bytes(path)
        if data is not None:
            lh.check(lh.sha(data)==digest)
            if binding is not None and not receipt['complete'] and path.stem in receipt['records']:
                lh.check(binding==receipt['binding'])
                prior=receipt['records'][path.stem]
                if digest==prior['work_hash']:
                    lh.preserve_withdrawn(root,binding,project,board,path.stem,prior['base'],data)
            pending.append((path,digest))
    for path,digest in pending:
        lh.check(lh.sha(lh.file_bytes(path))==digest)
        path.chmod(0o600)
        path.unlink()
        lh.sync_directory(path.parent)
    # Keep the empty sync.lock to prevent an old client recreating this generation.
    lh.check(lh.file_bytes(root/'references/legacy.json')==raw)
    if remaining:
        receipt['files'] = retained
        receipt['records'] = {k:receipt['records'][k] for k in remaining}
        if not receipt['complete']:
            receipt['bootstrap']=bootstrap_signature(client,receipt)
        lh.put(root/'references/legacy.json',lh.encode(receipt),raw)
    else:
        (root/'references/legacy.json').unlink()
    lh.sync_directory(root/'references')
