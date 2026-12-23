"""Read two enrolled draft blobs when the Git executable is unavailable.

Only the plugin's linear history of loose objects is supported. Do not resolve
refs, packs, replacement objects, alternates, remotes or user-provided paths.
"""
import hashlib
import os
import zlib

import local_history as lh


def ready(root, state, client):
    from execution_draft import verify_offline
    lh.check(root.resolve(strict=True)==root and state['head'])
    client.verify_workspace(root,existing_only=True)
    lh.check(verify_offline(root,client)==state)
    lh.check(not lh.exists(lh.pending_rotation(root,client.binding)))
    admin=root/'.git'
    lh.owned(admin/'objects')
    lh.owned(admin/'objects/info')
    for name in ('objects/info/alternates','objects/info/http-alternates','commondir',
                 'MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge','rebase-apply',
                 'sequencer','worktrees','config.worktree','info/grafts','shallow','doitqa.index'):
        lh.check(not lh.exists(admin/name))


def pair(root, state, path, basis, *, signed_target=None, adopted=None):
    """Caller holds the enrollment lock and checks current policy before and after."""
    head=state['head']
    lh.validate_oid(head)
    width=len(head)//2
    parts=path.encode('ascii').split(b'/')
    lh.check(len(parts)==6 and parts[:2]==[b'references',b'work'])
    anchor=basis['base_blob']
    lh.validate_oid(anchor)
    lh.check(len(anchor)==len(head))
    budget=96*1024*1024

    def read(oid,kind,limit):
        nonlocal budget
        lh.validate_oid(oid)
        lh.check(len(oid)==len(head))
        folder=root/'.git/objects'/oid[:2]
        file=folder/oid[2:]
        lh.owned(folder)
        lh.owned(file,False)
        ceiling=limit+65536
        lh.check(file.lstat().st_size<=ceiling)
        flags=os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_BINARY',0)|getattr(os,'O_NONBLOCK',0)
        with os.fdopen(os.open(file,flags),'rb') as stream:
            lh.check(os.path.samestat(file.lstat(),os.fstat(stream.fileno())))
            compressed=stream.read(ceiling+1)
        lh.check(len(compressed)<=ceiling)
        z=zlib.decompressobj()
        try:
            raw=z.decompress(compressed,limit+64)
        except zlib.error as error:
            raise lh.UnsafeWorkspace('Invalid checkpoint') from error
        budget-=len(raw)+len(compressed)
        lh.check(budget>=0 and z.eof and not z.unused_data and not z.unconsumed_tail)
        digest=hashlib.sha1 if width==20 else hashlib.sha256
        lh.check(digest(raw).hexdigest()==oid)
        header,separator,data=raw.partition(b'\0')
        lh.check(separator and len(data)<=limit and header==kind+b' '+str(len(data)).encode())
        return data

    def lookup(tree):
        for offset,part in enumerate(parts):
            data=read(tree,b'tree',4_000_000)
            pos=0
            found=None
            while pos<len(data):
                end=data.find(b'\0',pos)
                lh.check(end>=pos and end+1+width<=len(data))
                mode,space,name=data[pos:end].partition(b' ')
                lh.check(space and name and b'/' not in name)
                pos=end+1+width
                if name==part:
                    lh.check(found is None and mode==(b'100644' if offset==len(parts)-1 else b'40000'))
                    found=data[end+1:pos].hex()
            lh.check(found)
            tree=found
        return tree

    oid=head
    work=None
    for _ in range(8192):
        header=read(oid,b'commit',16384).partition(b'\n\n')[0].splitlines()
        lh.check(header and header[0].startswith(b'tree '))
        blob=lookup(header[0][5:].decode('ascii'))
        if work is None:
            work=read(blob,b'blob',8_000_000)
            lh.check(lh.sha(work) in (basis['work_sha256'],adopted) or
                     (signed_target is not None and lh.canonical_draft_hash(work)==signed_target))
        if blob==anchor:
            base=read(anchor,b'blob',8_000_000)
            lh.check(lh.sha(base)==basis['sha256'])
            return base,work
        parents=[line[7:] for line in header if line.startswith(b'parent ')]
        lh.check(len(parents)==1)
        oid=parents[0].decode('ascii')
    raise lh.UnsafeWorkspace('Use Git for long histories')


def validate(root,state,index,raw,path,client):
    from managed_purge import draft_records
    ready(root,state,client)
    for folder in reversed(index.relative_to(root).parents):
        lh.owned(root/folder)
    lh.check(lh.file_bytes(index)==raw and not lh.exists(root/path))
    key=path.split('/')[2]+'/'+path.rsplit('/',1)[1][:-5]
    basis=draft_records(raw)[key]
    lh.check(not basis.get('pending') and not lh.has_draft_intent(basis))
    submit=basis.get('submission')
    if submit:
        import hmac
        from execution_resolution import signature
        project,board=path.split('/')[3:5]
        lh.check(hmac.compare_digest(submit['seal'],signature(client,project,board,key,basis,submit)))
    _,work=pair(root,state,path,basis,signed_target=submit['target'] if submit else None)
    ready(root,state,client)
    lh.check(lh.file_bytes(index)==raw)
    return work


def decision_seal(client,path,basis,decision):
    import hmac
    snapshot={k:v for k,v in basis.items() if k!='deferred'}
    choice={k:v for k,v in decision.items() if k!='seal'}
    return hmac.digest(client.journal_key(),b'local-server-choice/1'+
                       lh.encode([client.binding,path,snapshot,choice]),'sha256').hex()


def defer(client,index,raw,records,key,path,row):
    # No server body in metadata. The next Git-enabled comparison will
    # re-authorize the exact revision before checkpointing the chosen bytes.
    basis=records[key]
    choice=dict(revision=row['version'],edit_revision=row['edit_revision'],sha256=row['sha256'])
    choice['seal']=decision_seal(client,path,basis,choice)
    basis['deferred']=choice
    lh.put(index,lh.encode(records),raw)


def matches(client,path,basis,row):
    import hmac
    choice=basis['deferred']
    lh.check(hmac.compare_digest(choice['seal'],decision_seal(client,path,basis,choice)))
    return (choice['revision'],choice['edit_revision'],choice['sha256'])==(
        row['version'],row['edit_revision'],row['sha256'])


def comparison_pair(root,state,path,basis,client,row):
    choice=basis.get('deferred')
    if choice:
        # Authenticate the saved choice before admitting any alternate digest.
        matches(client,path,basis,row)
    base,work=pair(root,state,path,basis,adopted=choice['sha256'] if choice else None)
    if choice and lh.sha(work)==choice['sha256']!=basis['work_sha256']:
        # The commit landed before Git became unavailable. Its object ID
        # is verified by pair, and the original base was found in this path.
        digest=hashlib.sha1 if len(state['head'])==40 else hashlib.sha256
        updated=dict(basis,revision=choice['revision'],sha256=choice['sha256'],work_sha256=choice['sha256'],
                     base_blob=digest(b'blob '+str(len(work)).encode()+b'\0'+work).hexdigest())
        if row['kind'] in lh.NUMBERED_KINDS:
            updated['edit_revision']=choice['edit_revision']
        del updated['deferred']
        return work,work,updated
    return base,work,basis
