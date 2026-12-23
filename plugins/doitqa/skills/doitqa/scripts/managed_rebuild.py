"""Rebuild managed checkpoints from retained paths in a new, independent object store.

Only the erasure coordinator may promote this staging repository. An interrupted
or rejected rebuild leaves the source intact and never constitutes a purge.
"""
import json
import os
from pathlib import Path
from uuid import UUID

import local_history as lh


def canonical(path):
    parts = path.split('/')
    lh.check(len(parts) in (5, 6) and parts[:2] == ['references', 'work'])
    kind = 'reference' if len(parts) == 5 else parts[2]
    project, board, name = parts[-3:]
    item, codec = name.rsplit('.', 1)
    lh.check(path == lh.work_path(kind, project, board, item, codec))
    return project, board


def _single_branch(root, state, git):
    refs = git('for-each-ref', '--format=%(refname) %(objectname)').splitlines()
    head = state['head']
    lh.check(refs == ([('refs/heads/doitqa ' + head).encode()] if head else []))
    lh.check(git('symbolic-ref', 'HEAD').strip() == b'refs/heads/doitqa')
    lh.check(not git('diff', '--cached', '--no-ext-diff', '--no-textconv', '--name-only', '-z'))
    lh.check(not git('remote'))
    if not head:
        return []
    commits = git('rev-list', '--reverse', '--parents', head).decode('ascii').splitlines()
    sequence = []
    for line in commits:
        commit, *parents = line.split()
        lh.check(parents == sequence[-1:])
        msg = git('show', '--no-patch', '--format=%an%n%ae%n%B', commit).strip().splitlines()
        lh.check(len(msg) == 3 and msg[:2] == [b'DoItQA', b'local@doitqa.invalid'])
        lh.check(msg[2] in (b'DoItQA base (1)', b'DoItQA edit (1)', b'DoItQA sync (1)', b'DoItQA resolve (1)'))
        sequence.append(commit)
    lh.check(sequence and sequence[-1] == head)
    return sequence


def _tree(git, commit, excluded):
    keep = {}
    for row in git('ls-tree', '-rz', commit).split(b'\0'):
        if not row:
            continue
        header, raw = row.split(b'\t', 1)
        mode, kind, oid = header.split()
        lh.check(mode == b'100644' and kind == b'blob')
        path = raw.decode('ascii')
        if canonical(path) not in excluded:
            keep[path] = oid.decode('ascii')
    return keep


def stage(source, binding, destination, boards, *, archived=False, prepared=None, observe=None):
    """Call with the workspace lock held. boards is the server-confirmed removal set."""
    excluded = {(str(UUID(str(p))), str(UUID(str(b)))) for p, b in boards}
    lh.check(excluded)
    source, destination = Path(source), Path(destination)
    lh.owned(source)
    lh.owned(destination.parent)
    lh.check(source.resolve(strict=True) == source and destination.parent.resolve(strict=True) == destination.parent)
    admin = source / ('history.git' if archived else '.git')
    lh.owned(admin)
    state = json.loads(lh.file_bytes(admin / 'doitqa.json'))
    lh.check(state['binding'] == binding and state['config'] == lh.sha(lh.file_bytes(admin / 'config')))
    if not archived:
        lh.check(lh.inspect_repo(source, binding) == state)
    for denied in ('commondir', 'objects/info/alternates', 'objects/info/http-alternates',
                   'index.lock', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge',
                   'rebase-apply', 'sequencer', 'worktrees', 'config.worktree', 'info/grafts',
                   'doitqa.pending', 'doitqa.index', 'shallow', 'refs/replace'):
        lh.check(not lh.exists(admin / denied))
    for parent, dirs, files in os.walk(admin, onerror=lambda e: lh.check(False)):
        for name in dirs:
            lh.owned(Path(parent) / name)
        for name in files:
            lh.owned(Path(parent) / name, False)
    def read(*args):
        return lh.git(source, *args, archived=archived)
    commits = _single_branch(source, state, read)
    destination.mkdir(mode=0o700)
    lh.put(destination / '.gitignore', b'/*\n')
    result = lh.initialize(destination, binding, state.get('exclude'))
    previous = {}
    for commit in commits:
        keep = _tree(read, commit, excluded)
        if keep == previous:
            continue
        # Every checkpoint is one addition or replacement. Never silently
        # flatten an unexpected merge, rename or removal of retained files.
        changed = [path for path in keep if previous.get(path) != keep[path]]
        lh.check(len(changed) == 1 and previous.keys() <= keep.keys())
        path = changed[0]
        data = read('cat-file', 'blob', keep[path])
        timestamp=read('show','--format=%ct','--no-patch',commit).strip().decode('ascii')
        def write(*args,**kwargs):
            output=lh.git(destination,*args,timestamp=timestamp,**kwargs)
            if observe:
                observe()
            return output
        blob = write('hash-object', '-w', '--no-filters', '--stdin', data=data).strip().decode()
        lh.check(blob == keep[path])
        write('update-index', '--add', '--cacheinfo', '100644', blob, path)
        tree = write('write-tree').strip().decode()
        parent = ['-p', result['head']] if result['head'] else []
        message = read('show', '--format=%s', '--no-patch', commit).strip().decode()
        new = write('commit-tree', tree, *parent, '-m', message).strip().decode()
        write('update-ref', 'refs/heads/doitqa', new, result['head'] or '0' * len(new))
        result['head'] = new
        previous = keep
    lh.check(json.loads(lh.file_bytes(admin / 'doitqa.json')) == state)
    lh.check(commits == _single_branch(source, state, read))
    marker = destination / '.git' / 'doitqa.json'
    result['root'] = state['root']
    if result['head']:
        result['index_sha256'] = lh.sha(lh.file_bytes(destination / '.git' / 'index'))
    lh.put(marker, lh.encode(result), lh.file_bytes(marker))
    lh.git(destination, 'fsck', '--full', '--strict')
    if prepared is not None:
        prepared()
    return result
