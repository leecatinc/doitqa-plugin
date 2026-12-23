"""Read-only comparison of three authorized Markdown versions."""
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import subprocess
import tempfile

import local_history as lh


def descriptor_dir():
    if os.name == 'posix':
        for path in (Path('/proc/self/fd'), Path('/dev/fd')):
            if path.is_dir():
                return path
    return None


def compare(root, paths, expected):
    """Caller holds the history lock. Never publish or replace any of the three inputs."""
    names = ('work', 'base', 'server')
    contents = {key: lh.file_bytes(paths[key]) for key in names}
    for key, data in contents.items():
        lh.check(data is not None and len(data) <= 204800 and lh.sha(data) == expected[key])
    result = {key: data.decode('utf-8') for key, data in contents.items()}
    result.update(hashes=expected, status='manual', candidate=None)
    if any(b'\0' in data for data in contents.values()):
        return result
    with ExitStack() as stack:
        descriptors = []
        inputs = []
        # Give Git only private temporary snapshots, never live paths.
        directory = None
        fd_dir = descriptor_dir()
        for key in names:
            if fd_dir is not None:
                stream = stack.enter_context(tempfile.TemporaryFile(dir=root))
                stream.write(contents[key])
                stream.seek(0)
                descriptors.append(stream.fileno())
                inputs.append(str(fd_dir / str(stream.fileno())))
            else:
                if directory is None:
                    directory = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root,prefix=lh.MERGE_SCRATCH)))
                    lh.owned(directory)
                snapshot = directory / key
                lh.put(snapshot, contents[key])
                inputs.append(str(snapshot))
        try:
            code, candidate = lh.git(
                root, 'merge-file', '-p', '--diff3', '-L', 'work', '-L', 'base', '-L', 'server',
                '--', *inputs, codes=range(128), pass_fds=tuple(descriptors), with_status=True)
            # A clean textual merge is still only a proposal.
            if len(candidate) <= 204800:
                result['candidate'] = candidate.decode('utf-8')
                result['status'] = 'conflict' if code else 'clean'
        except (OSError, subprocess.TimeoutExpired, lh.UnsafeWorkspace, UnicodeDecodeError):
            # Git could not produce a text proposal. Temporary file errors,
            # ownership failures and cleanup failures must still abort sync.
            pass
    lh.check(directory is None or not lh.exists(directory))
    for key, data in contents.items():
        lh.check(lh.file_bytes(paths[key]) == data)
    return result

def manual(root, binding, client, project, board, item, items, in_scope, remove_denied, *, locked=False):
    """No Git executable: compare a known, already enrolled edit without updating authorized content."""
    import json
    with (nullcontext() if locked else lh.enrolled(root,client)):
        def read(relative):
            path = root / relative
            for parent in reversed(path.relative_to(root).parents):
                lh.owned(root / parent)
            return lh.file_bytes(path)

        def verify():
            client.verify_workspace(root,existing_only=True)
            client.authorize(root,project,board,False)
            for name in ('.doitqa-isolate.json','.doitqa-prior.git','.doitqa-next',
                         '.doitqa-rebuild.json','.git/doitqa.pending','.git/index.lock'):
                lh.check(not lh.exists(root/name))
            state=json.loads(read('.git/doitqa.json'))
            lh.check(state['binding']==binding and state['root']==str(root))
            lh.check(state['config']==lh.sha(read('.git/config')))
            lh.check(read('.gitignore')==b'/*\n')
            lh.check(read('.git/HEAD')==b'ref: refs/heads/doitqa\n')
            lh.verify_offline_refs(root)
            ref=read('.git/refs/heads/doitqa')
            index=read('.git/index')
            if state['head']:
                lh.check(ref==(state['head']+'\n').encode() and index is not None)
                lh.check(lh.sha(index)==state.get('index_sha256'))
            else:
                lh.check(ref is None and index is None)
        verify()
        index = 'references/index/'+project+'/'+board+'.json'
        old = read(index)
        saved = json.loads(old) if old else {}
        retained = lh.retained_references(saved,items)
        revoked = set(saved)-set(retained)
        if revoked:
            import revision_client
            revision_client.withdraw(root,client,project,board)
            # Rotate the previous Git history before any Git-enabled reuse.
            marker = lh.pending_rotation(root,binding)
            if not lh.exists(marker):
                lh.put(marker,binding.encode())
            lh.check(lh.file_bytes(marker)==binding.encode())
            remove_denied(root,project,board,saved,retained,binding=binding,client=client)
            saved = {key:value for key,value in saved.items() if key not in revoked}
            value=lh.encode(saved)
            lh.put(root/index,value,old)
            old=value
        lh.check(item in items and item in saved)
        doc,remote = items[item]
        lh.check(in_scope(doc))
        record = saved[item]
        lh.check(record.get('state') in ('current','local','conflict'))
        work = lh.work_path('reference',project,board,item,'md')
        base = work.replace('/work/','/base/')
        marker = str(Path(base).with_suffix('.json'))
        if record.get('resolution'):
            from reference_resolution import validate_log, restore_detached
            validate_log(client,record,project,board,item)
            read(work)  # validate every parent before considering recovery
            from reference_resolution import resume_baseline
            server=work.replace('/work/','/server/')
            read(base)
            read(server)
            repaired=resume_baseline(client,record,root/work,root/base,root/server,remote)
            if outcome := restore_detached(root/work,record):
                from reference_resolution import finish_recovery
                finish_recovery(client,record,outcome)
                repaired=True
            if repaired:
                lh.put(root/index,lh.encode(saved),old)
        prior=json.loads(read(marker))
        lh.check(record['base']==prior)
        before, local = read(base), read(work)
        lh.check(local is not None and len(local)<=204800 and lh.sha(before)==prior['sha256'])
        lh.check(lh.sha(remote)==doc['sha256'])
        bodies = dict(base=before,work=local,server=remote)
        result = dict(status='manual',candidate=None,hashes={k:lh.sha(v) for k,v in bodies.items()},
                      **{k:v.decode('utf-8') for k,v in bodies.items()})
        verify()
        lh.check(read(work)==local and read(base)==before and json.loads(read(marker))==prior)
        return result
