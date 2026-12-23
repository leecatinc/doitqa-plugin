"""Local checkpoints for authenticated DoItQA workspaces. Never contact Git remotes."""
import contextlib
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from uuid import UUID, uuid4


class HistoryBusy(BlockingIOError):
    """The nonblocking history lock is owned by a different writer."""


BUSY_MESSAGE = 'DoItQA local history is in use. Keep your edits and retry when the other operation finishes.'


class UnsafeWorkspace(ValueError):
    """The caller must fall back to server-only access, never force an overwrite."""


def check(condition):
    if not condition:
        raise UnsafeWorkspace('Workspace changed or is not safe for automatic history')


def owned(path, directory=True):
    info = path.lstat()
    check(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
    check(not getattr(info, 'st_file_attributes', 0) & 1024)
    if hasattr(os, 'geteuid'):
        check(info.st_uid == os.geteuid() and not info.st_mode & 0o022)
    if not directory:
        check(info.st_nlink == 1)


def exists(path):
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return False
    return True


def file_bytes(path):
    if not exists(path):
        return None
    owned(path, False)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
                            | getattr(os, 'O_BINARY', 0)), 'rb') as stream:
        check(os.path.samestat(os.fstat(stream.fileno()), path.lstat()))
        return stream.read()


def sync_directory(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def put(path, data, before=None):
    owned(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if before is None:
            os.link(name, path)
        else:
            check(file_bytes(path) == before)
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    sync_directory(path.parent)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify_offline_refs(root):
    admin=root/'.git'
    for directory, allowed in (('refs',{'heads','tags'}), ('refs/heads',{'doitqa'}), ('refs/tags',set())):
        folder=admin/directory
        if directory=='refs/tags' and not exists(folder):
            continue
        owned(folder)
        check(all(entry.name in allowed for entry in folder.iterdir()))
    for name in ('packed-refs','packed-refs.lock','HEAD.lock','config.lock'):
        check(not exists(admin/name))


def git_program():
    # Do not trigger Apple's installer or search a Windows workspace for executables.
    if sys.platform == 'darwin':
        for prefix in ('/opt/homebrew/bin', '/usr/local/bin',
                       '/Library/Developer/CommandLineTools/usr/bin',
                       '/Applications/Xcode.app/Contents/Developer/usr/bin'):
            candidate = shutil.which('git', path=prefix)
            if candidate and Path(candidate).resolve() != Path('/usr/bin/git'):
                return candidate
        raise UnsafeWorkspace('Git tools unavailable')
    if os.name == 'nt':
        for key in ('ProgramW6432', 'ProgramFiles'):
            folder = os.environ.get(key)
            if folder and os.path.isabs(folder):
                candidate = Path(folder) / 'Git' / 'cmd' / 'git.exe'
                if candidate.is_file():
                    return str(candidate)
        raise UnsafeWorkspace('Git tools unavailable')
    return shutil.which('git', path=os.defpath)


def git(directory, *args, data=None, codes=(0,), index=None, archived=False, timestamp=None, pass_fds=(), with_status=False):
    exe = git_program()
    check(exe and os.path.isabs(exe))
    env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'TMP', 'TEMP') if key in os.environ}
    env.update(PATH=os.path.dirname(exe), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0',
               GIT_NO_REPLACE_OBJECTS='1', GIT_AUTHOR_NAME='DoItQA', GIT_COMMITTER_NAME='DoItQA',
               GIT_AUTHOR_EMAIL='local@doitqa.invalid', GIT_COMMITTER_EMAIL='local@doitqa.invalid',
               LC_ALL='C')
    if args[0] not in ('init', '--version'):
        env.update(GIT_DIR=str(directory / ('history.git' if archived else '.git')), GIT_WORK_TREE=str(directory),
                   GIT_CEILING_DIRECTORIES=str(directory.parent))
    if timestamp is not None:
        check(timestamp.isdecimal())
        env.update(GIT_AUTHOR_DATE='@'+timestamp+' +0000',GIT_COMMITTER_DATE='@'+timestamp+' +0000')
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    cmd = [exe, '--no-pager', '--literal-pathspecs', '-c', 'core.hooksPath='+os.devnull,
           '-c', 'core.fsmonitor=false', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false',
           '-c', 'commit.gpgSign=false', '-c', 'core.untrackedCache=false', *args]
    if args[0] == 'check-ignore':
        cmd.remove('--literal-pathspecs')
    result = subprocess.run(cmd, cwd=directory, env=env, input=data or b'', timeout=20,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pass_fds, umask=0o077 if os.name=='posix' else -1)
    check(result.returncode in codes)
    return (result.returncode, result.stdout) if with_status else result.stdout


def linked_parent(parent):
    """Recognize an owned Git worktree only by its reciprocal registration."""
    admin = parent/'.git'
    if admin.is_dir():
        owned(admin)
        return exists(admin/'worktrees')
    raw = file_bytes(admin)
    check(raw.startswith(b'gitdir: ') and len(raw.splitlines())==1)
    target = Path(os.fsdecode(raw[8:].rstrip(b'\r\n')))
    check(target.is_absolute() and target.resolve(strict=True)==target)
    check(target.parent.name=='worktrees' and target.parent.parent.name=='.git')
    for folder in (target.parent.parent,target.parent,target):
        owned(folder)
    back = file_bytes(target/'gitdir')
    check(back and os.fsdecode(back.rstrip(b'\r\n'))==str(admin))
    common = file_bytes(target/'commondir')
    check(common and common.strip()==b'../..')
    return True


def parent_guard(workspace, *, before_create=False):
    """Protect the directory itself, including after a later parent git init."""
    location = workspace / '.doitqa'
    parents = [p for p in (workspace, *workspace.parents) if exists(p / '.git')]
    for p in reversed(parents):
        relative = location.relative_to(p).as_posix()
        check(not relative.startswith(':') and not any(c in relative for c in '\r\n\\*?[]'))
        shared = linked_parent(p)
        check(Path(os.fsdecode(git(p, 'rev-parse', '--show-toplevel').rstrip(b'\n'))).resolve() == p)
        check(not git(p, 'ls-files', '-z', '--', relative))
        def ignored():
            result = git(p, 'check-ignore', '-z', '-v', '--stdin',
                         data=os.fsencode(relative + ("/" if before_create else ""))+bytes([0]), codes=(0,1))
            return bool(result) and not result.split(bytes([0]))[2].startswith(b'!')
        if ignored():
            continue
        check(not shared and len(parents) == 1)
        admin = p / '.git'
        owned(admin)
        check(not exists(admin / 'worktrees'))
        info = admin / 'info'
        owned(info)
        exclude = info / 'exclude'
        original = file_bytes(exclude)
        block = b'\n# DoItQA local history\n/' + os.fsencode(relative) + b'/\n'
        updated = (original or b'') + block
        lock = info / 'exclude.lock'
        with lock.open('xb') as dest:
            if hasattr(os, 'fchmod'):
                os.fchmod(dest.fileno(), 0o600)
            try:
                dest.write(updated)
                dest.flush()
                os.fsync(dest.fileno())
                check(file_bytes(exclude) == original)
                written = os.fstat(dest.fileno())
                dest.close()
                check(os.path.samestat(written, lock.lstat()))
                os.replace(lock, exclude)
            finally:
                if not dest.closed:
                    written = os.fstat(dest.fileno())
                    dest.close()
                if exists(lock) and os.path.samestat(written, lock.lstat()):
                    lock.unlink()
        try:
            check(ignored())
            yield_record = {'created': original is None, 'prior': sha(original or b''), 'after': sha(updated),
                            'rule': block.decode(), 'parent': str(p)}
            return yield_record
        except BaseException:
            if file_bytes(exclude) == updated:
                if original is None:
                    exclude.unlink()
                else:
                    put(exclude, original, updated)
            raise
    return None


MERGE_SCRATCH = '.doitqa-merge-'


@contextlib.contextmanager
def enrolled(root, client):
    # Never create a lock or enroll an unrecognized workspace without Git.
    owned(root.parent)
    check(exists(root) and root.resolve(strict=True) == root)
    owned(root)
    check(exists(root/'.history-lock'))
    with exclusive(root):
        client.verify_workspace(root,existing_only=True)
        yield


@contextlib.contextmanager
def exclusive(root, *, create=True):
    path = root / '.history-lock'
    if not create or exists(path):
        owned(path, False)
    fd = os.open(path, os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        check(os.path.samestat(os.fstat(fd), path.lstat()))
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK) or (
                os.name == 'nt' and error.errno == errno.EACCES
            ):
                raise HistoryBusy(BUSY_MESSAGE) from error
            raise
        # An interrupted named merge may have left unverified plaintext. No
        # automatic reuse or purge acknowledgement until it has been inspected.
        check(not any(p.name.startswith(MERGE_SCRATCH) for p in root.iterdir()))
        yield
    finally:
        os.close(fd)


def work_path(kind, project, board, item, codec):
    check(kind in ('reference','task','document','case','scenario','request','run','result'))
    check(codec in ('md','json') and (kind != 'reference' or codec == 'md'))
    ids = [str(UUID(str(value))) for value in (project, board, item)]
    folders = [] if kind == 'reference' else [kind]
    return '/'.join(['references','work', *folders, *ids]) + '.' + codec


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def validate_oid(value, empty=False):
    check(isinstance(value, str))
    check((empty and not value) or (len(value) in (40,64) and all(c in '0123456789abcdef' for c in value)))


def head(root):
    check(git(root, 'symbolic-ref', 'HEAD').strip() == b'refs/heads/doitqa')
    return git(root, 'rev-parse', '--verify', '--quiet', 'HEAD', codes=(0,1)).strip().decode()


def inspect_repo(root, binding):
    admin = root / '.git'
    owned(root)
    owned(admin)
    for folder in ('objects', 'refs', 'refs/heads'):
        owned(admin / folder)
    for unsafe in ('commondir', 'objects/info/alternates', 'objects/info/http-alternates',
                   'index.lock', 'MERGE_HEAD', 'CHERRY_PICK_HEAD','REVERT_HEAD','rebase-merge',
                   'rebase-apply','sequencer','worktrees','config.worktree','info/grafts'):
        check(not exists(admin / unsafe))
    marker = file_bytes(admin / 'doitqa.json')
    check(marker is not None)
    state = json.loads(marker)
    check(state['binding'] == binding and state['root'] == str(root))
    check(state['config'] == sha(file_bytes(admin/'config')))
    validate_oid(state['head'], empty=True)
    check(not git(root, 'remote'))
    refs = git(root, 'for-each-ref', '--format=%(refname)').splitlines()
    check(refs in ([], [b'refs/heads/doitqa']))
    check(file_bytes(root/'.gitignore') == b'/*\n')
    check(Path(os.fsdecode(git(root, 'rev-parse', '--show-toplevel').rstrip(b'\n'))).resolve() == root)
    return state


@contextlib.contextmanager
def index_lock(admin):
    """Honor Git's index writer protocol, even when our own lock is held."""
    path = admin / 'index.lock'
    fd = os.open(path,os.O_WRONLY | os.O_CREAT | os.O_EXCL,0o600)
    try:
        identity = os.fstat(fd)
        yield
    finally:
        os.close(fd)
        check(os.path.samestat(identity,path.lstat()) and file_bytes(path)==b'')
        path.unlink()


def recover(root, state, *, private_replacement=False):
    """Complete only our journaled CAS. A user edit to the index or refs stops recovery."""
    admin = root / '.git'
    journal = admin / 'doitqa.pending'
    pending = file_bytes(journal)
    def remember_unpublished():
        # Neither an absent HEAD nor a clean index proves that Git has no
        # orphaned objects. Preserve this bit through retries until rotation.
        if state.get('unpublished') is not True:
            marker=admin/'doitqa.json'
            state['unpublished']=True
            put(marker,encode(state),file_bytes(marker))
    current = head(root)
    if pending is not None:
        intent = json.loads(pending)
        validate_oid(intent['base'], empty=True)
        staging = admin / 'doitqa.index'
        if intent.get('private_index') is True:
            request = intent['request_id']
            check(str(UUID(request)) == request)
            staging = admin / ('doitqa.index.' + request)
            if intent['phase'] == 'building':
                check(current == state['head'] == intent['base'])
                remember_unpublished()
                check(sha(file_bytes(admin / 'index') or b'') == intent['prior'])
                for path in (staging, staging.with_suffix(staging.suffix + '.lock')):
                    if exists(path):
                        owned(path, False)
                        if private_replacement:
                            # Journal-bound scratch index inside the unpublished
                            # replacement only. The original repository is live.
                            path.unlink()
                            continue
                        # A partially written index has no trusted digest.
                        # Retain ambiguous bytes, never consume or erase them.
                        preserved=admin/('doitqa.incomplete.'+str(uuid4()))
                        check(not exists(preserved))
                        path.rename(preserved)
                sync_directory(admin)
                journal.unlink()
                sync_directory(admin)
                return recover(root, state)
        validate_oid(intent['commit'])
        staged = file_bytes(staging)
        if staged is not None:
            check(sha(staged) == intent['index'])
        if 'request_id' in intent:
            check(str(UUID(intent['request_id'])) == intent['request_id'])
            check(intent['phase'] in ('prepared', 'published'))
            check(git(root, 'rev-parse', intent['commit']+'^{tree}').strip().decode() == intent['tree'])
            check(git(root, 'rev-list', '--parents', '-n', '1', intent['commit']).decode().split()
                  == [item for item in (intent['commit'], intent['base']) if item])
            check(intent['phase'] != 'published' or current == intent['commit'])
        check(state['head'] in (intent['base'], intent['commit']))
        check(current in (intent['base'], intent['commit']))
        index = admin / 'index'
        old = file_bytes(index)
        digest = sha(old or b'')
        if current == intent['base']:
            check(digest == intent['prior'])
            remember_unpublished()
        else:
            if digest != intent['index']:
                check(digest == intent['prior'])
                check(staged is not None)
                with index_lock(admin):
                    check(file_bytes(index)==old and head(root)==current)
                    put(index, staged, old)
            state['head'] = current
            state['index_sha256'] = intent['index']
            marker = admin / 'doitqa.json'
            put(marker, encode(state), file_bytes(marker))
        if staged is not None:
            check(file_bytes(staging) == staged)
            staging.unlink()
            sync_directory(admin)
        journal.unlink()
        sync_directory(admin)
    validate_oid(current, empty=True)
    check(state['head'] == current)
    check(not git(root, 'diff', '--cached', '--no-ext-diff','--no-textconv','--name-only','-z'))
    return state


def private_marker(path, data):
    # The isolation journal already covers this unpublished directory. A
    # partial marker is discarded with it, without temporary links to recover.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def initialize(root, binding, rule, replacement_root=None):
    admin = root / '.git'
    git(root, 'init', '--template=', '--initial-branch=doitqa', '--quiet')
    marker = dict(binding=binding, root=str(replacement_root or root), config=sha(file_bytes(admin/'config')),
                  head='', exclude=rule)
    writer = private_marker if replacement_root is not None else put
    writer(admin/'doitqa.json', encode(marker))
    return marker


def directory_identity(path):
    owned(path)
    info=path.lstat()
    check(info.st_ino)
    return [info.st_dev,info.st_ino]


def quarantine_parent(root, local):
    # Only these two paths are recoverable. A journal never supplies a pathname.
    if not local:
        return Path.home() / '.doitqa-history-quarantine'
    # A sibling of the workspace stays outside account searches. The full
    # absolute path disambiguates workspaces that share a parent directory.
    return root.parent.parent / ('.doitqa-history-quarantine-' + sha(os.fsencode(root)))


def needs_local_quarantine(root):
    return root.stat().st_dev != Path.home().stat().st_dev


def checked_quarantine(root, local, *, create=False, scanning=False):
    parent = quarantine_parent(root, local)
    check(root.parent not in parent.parents and parent != root.parent)
    if local:
        owned(root)
        check(root.name == '.doitqa' and root.resolve(strict=True) == root)
        if not scanning:
            check(root.stat().st_dev == parent.parent.stat().st_dev)
        for ancestor in parent.parents:
            check(not exists(ancestor/'.git') and not exists(ancestor/'.doitqa'))
        if hasattr(os, 'geteuid'):
            info = parent.parent.stat()
            check(info.st_uid in (0, os.geteuid()))
            check(not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX)
    if create:
        parent.mkdir(mode=0o700, exist_ok=True)
    owned(parent)
    check(parent.resolve(strict=True) == parent)
    if hasattr(os,'geteuid'):
        check(not parent.stat().st_mode & 0o077)
    check(not exists(parent/".git") and not exists(parent/".doitqa"))
    if not scanning:
        check(root.stat().st_dev == parent.stat().st_dev)
    return parent


def finish_isolation(root):
    journal=root/'.doitqa-isolate.json'
    data=file_bytes(journal)
    if data is None:
        return False
    order=json.loads(data)
    local=order.get('local_quarantine', False)
    check(type(local) is bool)
    parent=checked_quarantine(root, local)
    folder=order['folder']
    check(str(UUID(folder))==folder and order['root']==str(root))
    dest=parent/folder
    check(directory_identity(dest)==order['dest'])
    def move(source,target,identity):
        try:
            target.lstat()
        except FileNotFoundError:
            check(directory_identity(source)==identity)
            source.rename(target)
            sync_directory(target.parent)
            sync_directory(source.parent)
        check(directory_identity(target)==identity)
    preparing = order.get('preparing') is True
    if preparing:
        # Interrupted preparation never became authoritative. Seal the partial
        # replacement for managed erasure and rotate again from the live source.
        check(directory_identity(root/'.git')==order['admin'] and not order['refs'])
        scope=json.loads(file_bytes(dest/'scope.json'))
        binding=scope['binding']
        check(scope['root']==str(root) and json.loads(file_bytes(root/'.git/doitqa.json'))['binding']==binding)
        marker=pending_rotation(root,binding)
        if not exists(marker):
            put(marker,binding.encode())
        if order['next'] is None:
            # First phase cannot contain checkpoints. Preserve the interrupted
            # init directory without treating it as a user repository.
            admin=dest/'.git'
            if exists(admin):
                owned(admin)
                check(not exists(dest/'unused-init'))
                check({p.name for p in admin.iterdir()} <= {'HEAD','config','objects','refs','doitqa.json','branches','config.lock','HEAD.lock'})
                for name in ('objects','refs','branches'):
                    folder=admin/name
                    if exists(folder):
                        owned(folder)
                        for child in folder.iterdir():
                            owned(child)
                            check(child.name in ('pack','info','heads','tags') and not any(child.iterdir()))
                for name in ('HEAD','config','doitqa.json','config.lock','HEAD.lock'):
                    if exists(admin/name):
                        owned(admin/name,False)
                admin.rename(dest/'unused-init')
                sync_directory(dest)
        elif exists(dest/'.git'):
            check(directory_identity(dest/'.git')==order['next'])
            stamp=dest/'.git/doitqa.json'
            old=file_bytes(stamp)
            state=json.loads(old)
            check(state['binding']==binding and state['root'] in (str(root),str(dest)))
            if state['root']==str(dest):
                # Only the journal-bound unpublished directory is disposable.
                # The live source and any non-empty user lock stay untouched.
                lock=dest/'.git/index.lock'
                if exists(lock):
                    check(file_bytes(lock)==b'')
                    lock.unlink()
                    sync_directory(lock.parent)
                state=recover(dest,inspect_repo(dest,binding),private_replacement=True)
                state['root']=str(root)
                put(stamp,encode(state),file_bytes(stamp))
        if order['next'] is not None:
            move(dest/'.git',dest/'history.git',order['next'])
    else:
        if order['refs']:
            move(root/'references',dest/'references',order['refs'])
            check(not exists(root/'references'))
        move(root/'.git',dest/'history.git',order['admin'])
        move(dest/'.git',root/'.git',order['next'])
        check(sha(file_bytes(root/'.git/doitqa.json'))==order['marker'])
    if order.get('prune'):
        import managed_purge
        change=order['prune']
        project,board=change['project'],change['board']
        check(str(UUID(project))==project and str(UUID(board))==board)
        folder=root
        for part in ('references','draft-index',project):
            folder/=part
            owned(folder)
        index=folder/(board+'.json')
        raw=file_bytes(index)
        if raw is not None and sha(raw)==change['prior']:
            records=managed_purge.draft_records(raw)
            kept={k:v for k,v in records.items() if k in change['keep']}
            if kept:
                after=encode(kept)
                check(sha(after)==change['after'])
                put(index,after,raw)
            else:
                check(change['after'] is None)
                index.unlink()
                sync_directory(folder)
        else:
            check((sha(raw) if raw is not None else None)==change['after'])
    check(file_bytes(journal)==data)
    journal.unlink()
    sync_directory(root)
    return not preparing


def pending_rotation(root, binding):
    # Keep this account-scoped signal outside the Git object store. A mandatory
    # board purge can replace that store before the next ordinary Git session.
    check(len(binding) == 64 and all(ch in '0123456789abcdef' for ch in binding))
    path = root / ('.rotate-' + binding)
    if exists(path):
        check(file_bytes(path) == binding.encode())
    return path



def has_draft_intent(basis):
    return 'editing' in basis or 'adopting' in basis or type(basis.get('prepared')) is int


def recover_draft_intent(root,head,path,basis):
    # Use only the enrolled branch's committed version of this exact path.
    digest=sha(git(root,'cat-file','blob',head+':'+path))
    if 'adopting' in basis:
        target=basis.pop('adopting')
        if digest==target['sha256']:
            check(git(root,'rev-parse',head+':'+path).strip().decode()==target['base_blob'])
            basis.clear()
            basis.update(target)
        else:
            check(digest==basis['work_sha256'])
    elif 'editing' in basis:
        check(digest in (basis['work_sha256'],basis.pop('editing')))
        basis['work_sha256']=digest
    else:
        prepared=basis['prepared']
        versions=git(root,'rev-list','--reverse',head,'--',path).splitlines()
        check(prepared<=len(versions)<=prepared+1)
        anchor=git(root,'cat-file','blob',versions[prepared-1].decode()+':'+path)
        check(sha(anchor)==basis['sha256'])
        if len(versions)==prepared+1:
            check(digest==basis['work_sha256'])
            basis.pop('pending')
            basis.pop('prepared')


def retained_references(saved, items):
    # A fresh allow can follow a revocation during an offline interval. Never
    # compare or reuse old work in a later permission epoch, even at equal SHA.
    changed = set()
    for key in saved.keys() & items.keys():
        record = saved[key]
        epoch = record['base'].get('policy_revision')
        check(isinstance(epoch, str) and epoch)
        if epoch != items[key][0]['policy_revision']:
            changed.add(key)
    return {key: pair for key, pair in items.items() if key not in changed}


def recheck_draft(client,project,board,kind,item,basis):
    from urllib.error import HTTPError
    args=(project,board,kind,item,basis['revision'])
    edit=basis.get('edit_revision')
    try:
        row,data=client.execution_draft(*args,edit_revision=edit)
        check(row['version']==basis['revision'] and sha(data)==basis['sha256'])
        check(row['edit_revision']==basis.get('edit_revision',basis['revision']))
    except HTTPError as error:
        if error.code!=409:
            raise
        # The read-only receipt lookup returns the authorized current projection.
        # A fresh ID must have no associated write. Never infer publication.
        row,data=client.execution_draft(*args,edit_revision=edit,operation_id=str(uuid4()))
        check(row['receipt_status']=='base_changed' and row['version']!=basis['revision'])
    check((row['binding'],row['project'],row['board'],row['kind'],row['id'])==
          (client.binding,project,board,kind,item))
    check(row['local_history_allowed'] is True and row['local_copy_allowed'] is True)
    check(sha(data)==row['sha256'] and sha(row['policy_revision'].encode())==basis['policy_sha256'])
    draft_payload(row,data)
    return row,data


def retained_drafts(root,state,client,excluded):
    """Before isolation, take only the two verified blobs of still-authorized drafts."""
    import managed_purge
    from http.client import HTTPException
    from urllib.error import HTTPError
    if not state.get('head'):
        return
    head=state['head']
    refs=root/'references'
    if not exists(refs):
        return
    owned(refs)
    indexes=refs/'draft-index'
    if not exists(indexes):
        return
    owned(indexes)
    for folder in indexes.iterdir():
        owned(folder)
        project=str(UUID(folder.name))
        check(project==folder.name)
        for index in folder.iterdir():
            board=str(UUID(index.stem))
            check(index.name==board+'.json')
            original=file_bytes(index)
            records=managed_purge.draft_records(original)
            for key,basis in records.items():
                if (project,board,key)==excluded:
                    continue
                if not basis.get('base_blob') or not basis.get('work_sha256'):
                    continue
                kind,item=key.split('/')
                path=work_path(kind,project,board,item,'json')
                if not git(root,'ls-tree',head,'--',path):
                    continue
                try:
                    client.authorize(root,project,board,False)
                    if has_draft_intent(basis):
                        resolved=dict(basis)
                        recover_draft_intent(root,head,path,resolved)
                        if resolved.get('pending'):
                            # The base alone is not a completed edit. Never turn
                            # an interrupted checkpoint into an unchanged draft.
                            continue
                        if resolved!=basis:
                            changed=dict(records)
                            changed[key]=resolved
                            updated=encode(changed)
                            put(index,updated,original)
                            original=updated
                            records[key]=basis=resolved
                    if basis.get('pending'):
                        continue
                    accepted=None
                    submit=basis.get('submission')
                    if submit:
                        import hmac
                        from execution_resolution import signature
                        check(kind in RESOLVABLE and hmac.compare_digest(
                            submit['seal'],signature(client,project,board,key,basis,submit)))
                        row,current=client.execution_draft(project,board,kind,item,submit['prior'],
                                                           operation_id=submit['id'],edit_revision=basis.get('edit_revision'))
                        check(row['receipt_status'] in ('current','superseded','base_changed','unconfirmed','rejected'))
                        check(sha(current)==row['sha256'])
                        if kind in NUMBERED_KINDS:
                            check_number(kind,row['edit_revision'])
                        else:
                            check(row['version']==row['edit_revision'])
                        fields=draft_payload(row,current)
                        if (row['receipt_status']=='current' and row['version']!=submit['prior']
                                and sha(encode(fields))==submit['target']):
                            accepted=sha(current)
                        # Restore the signed local ancestor, never the newer
                        # projection as a substitute for the merge base.
                        base=git(root,'cat-file','blob',basis['base_blob'])
                        row=dict(row,version=basis['revision'],edit_revision=basis.get('edit_revision',basis['revision']),sha256=sha(base))
                    else:
                        row,base=recheck_draft(client,project,board,kind,item,basis)
                        if row['version']!=basis['revision']:
                            # Retain the original authorized ancestor, not the new
                            # projection. It must belong to this exact Git path.
                            log=git(root,'log','--format=','--raw','--no-abbrev','--no-renames',head,'--',path)
                            check(any(line.endswith(b'\t'+path.encode()) and line.split()[3]==basis['base_blob'].encode()
                                      for line in log.splitlines() if line.startswith(b':')))
                            base=git(root,'cat-file','blob',basis['base_blob'])
                            row=dict(row,version=basis['revision'],edit_revision=basis.get('edit_revision',basis['revision']),
                                     sha256=sha(base))
                    check((row['binding'],row['project'],row['board'],row['kind'],row['id'],row['version'])==
                          (state['binding'],project,board,kind,item,basis['revision']))
                    check(row['edit_revision']==basis.get('edit_revision',basis['revision']))
                    check(row['local_copy_allowed'] is True and row['local_history_allowed'] is True)
                    check(sha(row['policy_revision'].encode())==basis['policy_sha256'])
                    check(sha(base)==row['sha256']==basis['sha256'])
                    check(git(root,'hash-object','--no-filters','--stdin',data=base).strip().decode()==basis['base_blob'])
                    work=git(root,'cat-file','blob',head+':'+path)
                    if sha(work) not in (basis['work_sha256'],accepted):
                        check(submit and row['receipt_status']=='superseded' and
                              sha(encode(draft_payload(row,work)))==submit['target'])
                    draft_payload(row,base)
                    draft_payload(row,work)
                    check(file_bytes(index)==original and not exists(root/path))
                except (HTTPError,HTTPException,UnsafeWorkspace,KeyError,ValueError,TypeError,AttributeError,OSError):
                    # A failed authorization never cancels the original withdrawal.
                    continue
                yield row,base,work


def withdrawn_edits(root,binding,project,board,*,create=False):
    # Uncommitted edits never enter Git after withdrawal. A deterministic
    # namespace lets a later mandatory purge find them even after a retry.
    parent=Path.home()/'.doitqa-withdrawn-edits'
    if not create and not exists(parent):
        return None
    check(root.parent not in parent.parents and parent!=root.parent)
    scope=sha(encode([str(root),binding,project,board]))
    for folder in (parent,parent/scope):
        if create:
            folder.mkdir(mode=0o700,exist_ok=True)
            sync_directory(folder.parent)
        if not exists(folder):
            return None
        owned(folder)
        check(folder.resolve(strict=True)==folder)
        if hasattr(os,'geteuid'):
            check(not folder.stat().st_mode & 0o077)
    return folder


def preserve_withdrawn(root,binding,project,board,item,base,data):
    policy=base.get('policy_revision')
    if not isinstance(policy,str) or not policy.endswith('/true/true') or sha(data)==base['sha256']:
        return
    revision=policy.split('/')[0]
    check(policy==revision+'/true/true' and (revision=='v1' or str(UUID(revision))==revision))
    check(str(UUID(item))==item)
    folder=withdrawn_edits(root,binding,project,board,create=True)
    target=folder/(item+'-'+sha(data)+'.md')
    if not exists(target):
        put(target,data)
    check(file_bytes(target)==data)


def isolate(root, state, binding, switch=False, *, client=None, excluded=None):
    """Separate the entire mixed object database. Never copy a user's git remote."""
    if exists(root/'revision-cache'):
        import revision_client
        if switch or client is None:
            revision_client.retire(root,state['binding'])
        else:
            check(state['binding']==binding==client.binding)
            revision_client.withdraw(root,client,*(excluded[:2] if excluded else ()))
    retained=[]
    if not switch and client is not None and state['binding']==binding:
        try:
            retained=list(retained_drafts(root,state,client,excluded))
        except (OSError,ValueError,KeyError,TypeError,UnsafeWorkspace):
            retained=[]
    # An archive must be outside the workspace, on the same volume, and
    # never inside an enclosing repository or another managed workspace.
    local = needs_local_quarantine(root)
    parent = checked_quarantine(root, local, create=True)
    dest=parent/str(uuid4())
    dest.mkdir(mode=0o700)
    put(dest/'scope.json',encode(dict(root=str(root),binding=state['binding'])))
    sync_directory(parent)
    order=dict(root=str(root),local_quarantine=local,folder=dest.name,dest=directory_identity(dest),
               admin=directory_identity(root/'.git'),next=None,
               refs=None)
    if excluded and not switch:
        import managed_purge
        project,board,_ = excluded
        folder=root
        for part in ('references','draft-index',project):
            folder/=part
            if not exists(folder):
                break
            owned(folder)
        else:
            raw=file_bytes(folder/(board+'.json'))
            if raw:
                records=managed_purge.draft_records(raw)
                keep={row['kind']+'/'+row['id'] for row,_,_ in retained
                      if (row['project'],row['board'])==(project,board)}
                kept={k:v for k,v in records.items() if k in keep}
                order['prune']=dict(project=project,board=board,prior=sha(raw),keep=sorted(keep),
                                    after=sha(encode(kept)) if kept else None)
    journal=root/'.doitqa-isolate.json'
    before=encode(dict(order,preparing=True))
    put(journal,before)
    replacement=initialize(dest,binding,state.get('exclude'),dest if retained else root)
    order['next']=directory_identity(dest/'.git')
    if switch and exists(root/'references'):
        order['refs']=directory_identity(root/'references')
    sync_directory(parent)
    if retained:
        put(dest/'.gitignore',b'/*\n')
        ready=encode(dict(order,preparing=True))
        put(journal,ready,before)
        before=ready
        for row,base,work in retained:
            checkpoint(dest,replacement,row,base,'base')
            checkpoint(dest,replacement,row,work,'edit')
        replacement['root']=str(root)
        marker=dest/'.git/doitqa.json'
        put(marker,encode(replacement),file_bytes(marker))
    order['marker']=sha(encode(replacement))
    put(journal,encode(order),before)
    finish_isolation(root)
    state.clear()
    state.update(replacement)
    return {(row['project'],row['board'],row['kind']+'/'+row['id']) for row,_,_ in retained}


def reject_existing_history(root):
    # Distinguish an active first writer from an unsafe or stale workspace.
    # Never create a lock in, or adopt, an unmarked directory.
    owned(root)
    check(exists(root/'.history-lock'))
    with exclusive(root, create=False):
        raise UnsafeWorkspace('Workspace changed or is not safe for automatic history')


@contextlib.contextmanager
def history(workspace, binding, *, switch=False, require_absent=False, client=None):
    """Bind only after fresh server authentication in a trusted workspace."""
    check(binding and len(binding) == 64 and all(c in '0123456789abcdef' for c in binding))
    workspace = Path(workspace).absolute()
    check(workspace.resolve(strict=True) == workspace)
    owned(workspace)
    git(workspace, "--version")
    root = workspace / '.doitqa'
    new = not exists(root)
    # A recovered isolation can also report new=True later. For an in-flight
    # first download only our own successful exclusive mkdir establishes ownership.
    # A directory-only ignore rule can be checked even before mkdir. Refuse
    # an unsafe parent before a watcher can observe an unprotected directory.
    rule = None
    if new:
        rule = parent_guard(workspace, before_create=True)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            # Another initializer won the race. This caller must start over
            # even if that writer finishes before the lock probe.
            new = False
            require_absent = True
    if not new:
        owned(root)
        if require_absent or not (exists(root/'.doitqa-isolate.json') or
                                  (exists(root/'.git'/'doitqa.json') and not (root/'.git').is_symlink())):
            reject_existing_history(root)
    try:
        after = parent_guard(workspace)
        if after is not None:
            rule = after
    except BaseException:
        if new:
            root.rmdir()
        raise
    with exclusive(root):
        for residue in ('.doitqa-prior.git','.doitqa-next','.doitqa-rebuild.json'):
            check(not exists(root/residue))
        admin = root / '.git'
        if new:
            check(set(root.iterdir()) == {root/'.history-lock'})
            put(root/'.gitignore', b'/*\n')
            initialize(root,binding,rule)
        if finish_isolation(root):
            new=True
        previous = json.loads(file_bytes(admin/'doitqa.json'))['binding']
        check(previous == binding or switch)
        state = recover(root, inspect_repo(root, previous))
        if previous != binding:
            isolate(root,state,binding,switch=True)
            new = True
        marker=pending_rotation(root,binding)
        if exists(marker):
            # A completed account switch already installed a fresh store.
            if not new:
                isolate(root,state,binding,client=client)
            marker.unlink()
            sync_directory(root)
            new = True
        if rule and not new:
            state['exclude'] = rule
            put(admin/'doitqa.json', encode(state), file_bytes(admin/'doitqa.json'))
        check(parent_guard(workspace) is None)
        yield root, state, new


def draft_manifest(row, *, temporary=False):
    """Match version_local_policy's text token, including both permission bits."""
    check(row.get('local_copy_allowed') is True)
    history=row.get('local_history_allowed')
    check(history is True or (temporary and history is False))
    suffix='/true/true' if history else '/true/false'
    if not history:
        ttl=row.get('temp_copy_ttl')
        check(type(ttl) is int and 0 < ttl <= 3600)
    binding = row.get('binding')
    check(isinstance(binding, str) and len(binding) == 64 and
          all(ch in '0123456789abcdef' for ch in binding))
    token = row.get('policy_revision')
    check(isinstance(token, str) and token.endswith(suffix))
    revision = token.split('/', 1)[0]
    check(token == revision + suffix)
    try:
        check(revision == 'v1' or str(UUID(revision)) == revision)
        for field in ('project', 'board', 'id'):
            value = str(row.get(field))
            check(str(UUID(value)) == value)
    except ValueError as exc:
        raise UnsafeWorkspace('Invalid execution scope') from exc
    digest = row.get('sha256')
    check(isinstance(digest, str) and len(digest) == 64 and
          all(ch in '0123456789abcdef' for ch in digest))


def execution_draft(row, content, *, temporary=False):
    """Validate a server-authorized draft projection, never an execution snapshot.

    The caller supplies the fresh manifest separately from the edited bytes.
    Neither policy nor the execution identity is part of the editable JSON.
    """
    draft_manifest(row,temporary=temporary)
    kind = row.get('kind')
    check(kind in ('run', 'result') and row.get('codec') == 'json')
    expected = 'run_memo' if kind == 'run' else 'result_correction'
    check(row.get('work_scope') == expected and row.get('editable') is True)
    check(row.get('ordinary_shared') is True)
    # Published execution entries have UUID heads, not sequential ordinals.
    # Both version predicates must identify that exact head together.
    version = row.get('version')
    if isinstance(version, str):
        try:
            check(str(UUID(version)) == version == row.get('edit_revision'))
        except ValueError as exc:
            raise UnsafeWorkspace('Invalid execution head') from exc
    else:
        check(all(type(row.get(k)) is int and row[k] > 0 for k in ('version','edit_revision')))

    def unique(pairs):
        obj = dict(pairs)
        check(len(obj) == len(pairs))
        return obj

    try:
        payload = json.loads(content.decode('utf-8'), object_pairs_hook=unique)
        check(type(payload) is dict)
        if kind == 'run':
            check(set(payload) == {'memo'})
            text = payload['memo']
        else:
            check(bool(payload) and set(payload) <= {'verdict', 'note'})
            if 'verdict' in payload:
                check(payload['verdict'] in ('pass', 'fail', 'hold'))
            text = payload.get('note')
        # The API folds blank strings to null. Refuse a lossy round trip.
        if text is not None:
            # Rust trim uses Unicode White_Space. Python additionally strips
            # the four ASCII information separators, which the API preserves.
            check(isinstance(text, str) and '\x00' not in text)
            check(any(not ch.isspace() or '\x1c' <= ch <= '\x1f' for ch in text))
            text.encode('utf-8')
    except (ValueError, RecursionError) as exc:
        raise UnsafeWorkspace('Invalid execution draft') from exc
    return payload


SCENARIO_KINDS=('scenario','case','request')
EDITOR_KINDS=('task','document',*SCENARIO_KINDS)
DRAFT_KINDS=('run','result',*EDITOR_KINDS)
RESOLVABLE=DRAFT_KINDS
NUMBERED_KINDS=('task','document','case','request')


def check_number(kind,number):
    if kind in NUMBERED_KINDS:
        check(type(number) is int and number >= (0 if kind=='case' else 1))
    else:
        check(number is None)


def validate_marks(node):
    import re
    from urllib.parse import urlsplit
    marks=node.get('marks',[])
    check(isinstance(marks,list) and len(marks)<=12)
    seen=set()
    for mark in marks:
        check(isinstance(mark,dict))
        kind=mark.get('type')
        check(isinstance(kind,str) and kind not in seen)
        seen.add(kind)
        if kind in ('bold','italic','underline','strike','superscript','subscript','code'):
            check(set(mark)=={'type'})
            continue
        attrs=mark.get('attrs')
        check(set(mark)=={'type','attrs'} and isinstance(attrs,dict))
        if kind=='link':
            href=attrs.get('href')
            check(set(attrs)=={'href'} and isinstance(href,str)
                  and len(href.encode('utf-16-le'))<=4096 and not re.search(r'[\x00-\x1f\x7f]',href))
            url=urlsplit(href)
            if url.scheme!='mailto':
                from urllib.parse import unquote
                check(url.scheme in ('http','https') and url.hostname and '\\' not in url.netloc)
                host=unquote(url.hostname,errors='strict')
                check(not re.search(r'[\s\x00-\x1f\x7f#%/<>?@\[\]\\^|]',host))
                hostport=url.netloc.rsplit('@',1)[-1]
                if ':' in host or '[' in hostport or ']' in hostport:
                    from ipaddress import IPv6Address
                    check(re.fullmatch(r'\[[^\]%]+\](?::[0-9]*)?',hostport))
                    IPv6Address(host)
                check(url.port is None or 0<=url.port<=65535)
        elif kind in ('highlight','textColor'):
            check(set(attrs)=={'color'} and re.fullmatch(r'#[0-9a-fA-F]{6}',attrs['color']))
        elif kind=='fontSize':
            check(set(attrs)=={'px'} and type(attrs['px']) is int and 8<=attrs['px']<=96)
        elif kind=='fontFamily':
            check(set(attrs)=={'family'} and re.fullmatch(r"[a-zA-Z0-9 ,.'가-힣-]{1,80}",attrs['family']))
        else:
            raise UnsafeWorkspace('Unknown mark')


def markdown_pins(text,pins):
    """Inspect destinations, not prose. Never rewrite the submitted source."""
    from _commonmark.blocks import Parser
    import re
    from _commonmark.node import Node

    class CaseParser(Parser):
        # The API enables GFM tables. Code spans cannot hide links in adjacent cells.
        def process_inlines(self,block):
            self.inline_parser.refmap=self.refmap
            for paragraph,entering in block.walker():
                if not entering or paragraph.t!='paragraph':
                    continue
                lines=paragraph.string_content.split('\n')
                def cells(line):
                    line=line.strip(' \t')
                    parts=[]
                    start=slashes=0
                    for pos,ch in enumerate(line):
                        if ch=='|' and slashes%2==0:
                            parts.append(line[start:pos])
                            start=pos+1
                        slashes=slashes+1 if ch=='\\' else 0
                    parts.append(line[start:])
                    return parts[int(not parts[0]):len(parts)-int(not parts[-1])]
                for row in range(len(lines)-1):
                    if '|' not in lines[row]:
                        continue
                    header,separator=cells(lines[row]),cells(lines[row+1])
                    if header and len(header)==len(separator) and all(
                            re.fullmatch(r'[ \t]*:?-+:?[ \t]*',cell) for cell in separator):
                        break
                else:
                    continue
                for line in [lines[row],*lines[row+2:]]:
                    for cell in cells(line)[:len(header)]:
                        part=Node('paragraph',paragraph.sourcepos)
                        part.string_content=cell.replace(r'\|','|')
                        paragraph.append_child(part)
                paragraph.string_content='\n'.join(lines[:row])
            super().process_inlines(block)

    destinations={}
    for node,entering in CaseParser().parse(text).walker():
        if not entering or node.t not in ('link','image'):
            continue
        url=node.destination
        check(not url.lower().startswith('file:'))
        asset=url[6:] if url.lower().startswith('asset:') else (
            url[11:] if url.startswith('/api/files/') else None)
        if asset is not None:
            key=str(UUID(asset))
            check(key in pins)
            destinations[key]=destinations.get(key,False) or node.t=='image'
    return destinations


def canonical_draft_hash(content):
    """Match a signed receipt after a checkpoint crash. Never return old fields."""
    def unique(pairs):
        data=dict(pairs)
        check(len(data)==len(pairs))
        return data
    try:
        data=json.loads(content.decode('utf-8'),object_pairs_hook=unique)
        check(isinstance(data,dict))
        json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        return sha(encode(data))
    except (ValueError,RecursionError,OverflowError) as exc:
        raise UnsafeWorkspace() from exc


def draft_payload(row,content,*,temporary=False):
    """Keep original bytes in Git. Only validate the editable projection here."""
    if row.get('kind') not in EDITOR_KINDS:
        return execution_draft(row,content,temporary=temporary)
    draft_manifest(row,temporary=temporary)
    kind=row['kind']
    scope=row.get('work_scope')
    allowed={'scenario':('scenario_structure',),'case':('case_body','case_markdown'),
             'request':('request_body',)}.get(kind,('editor_body',))
    check(scope in allowed and row.get('editable') is True
          and row.get('ordinary_shared') is True and row.get('codec')=='json')
    if kind=='scenario':
        check(row.get('edit_revision')==row.get('version'))
    else:
        check_number(kind,row.get('edit_revision'))
    check(isinstance(row.get('version'),str))
    pins={}
    def unique(pairs):
        data=dict(pairs)
        check(len(pairs)==len(data))
        return data

    blocks={'paragraph','heading','blockquote','bulletList','orderedList','taskList',
            'table','codeBlock','horizontalRule','image'}
    inline={'text','hardBreak','image','attachment','mention'}
    children_by_type={key:blocks for key in ('doc','blockquote','listItem','taskItem','tableCell','tableHeader')}
    children_by_type.update({key:inline for key in ('paragraph','heading','codeBlock')})
    children_by_type.update(bulletList={'listItem'},orderedList={'listItem'},taskList={'taskItem'},
                            table={'tableRow'},tableRow={'tableCell','tableHeader'})

    def visit(node,depth):
        check(depth<=32 and isinstance(node,dict))
        name=node.get('type')
        check(isinstance(name,str) and bool(name) and (name=='doc')==(depth==0))
        check(set(node)<=set(('type','text','attrs','marks','content')))
        attrs=node.get('attrs',{})
        check(isinstance(attrs,dict))
        if name in ('image','attachment'):
            asset=attrs.get('assetId')
            check(isinstance(asset,str) and asset.lower()==str(UUID(asset)) and asset.lower() in pins)
        else:
            check('assetId' not in attrs)
        if name=='text':
            text=node.get('text')
            check(isinstance(text,str) and text and '\x00' not in text and len(text.encode('utf-16-le'))<=200000)
            check('attrs' not in node and 'content' not in node)
            validate_marks(node)
        else:
            check('text' not in node and 'marks' not in node)
        if name=='mention':
            check(set(attrs)=={'id','label'})
            key,label=attrs['id'],attrs['label']
            check(isinstance(key,str) and isinstance(label,str) and label.strip()
                  and len(label.encode('utf-16-le'))<=200 and '\x00' not in label)
            check((key=='all' and label=='all') or (key!='all' and str(UUID(key))==key.lower()))
        children=node.get('content',[])
        check(isinstance(children,list))
        if name not in children_by_type:
            check('content' not in node)
        for child in children:
            check(isinstance(child,dict) and child.get('type') in children_by_type[name])
            visit(child,depth+1)

    try:
        check(str(UUID(row['version']))==row['version'])
        check(isinstance(row.get('attachment_refs'),list))
        for ref in row['attachment_refs']:
            check(isinstance(ref,dict) and set(ref)=={'id','sha256'})
            key,digest=ref['id'],ref['sha256']
            check(isinstance(key,str) and str(UUID(key))==key and key not in pins)
            check(isinstance(digest,str) and len(digest)==64 and all(c in '0123456789abcdef' for c in digest))
            pins[key]=digest
        payload=json.loads(content.decode('utf-8'),object_pairs_hook=unique)
        key={'scenario_structure':'case_ids','case_markdown':'body_markdown'}.get(scope,'body')
        check(isinstance(payload,dict) and set(payload)=={'title',key})
        check(isinstance(payload['title'],str) and '\x00' not in payload['title'])
        # Reject non-finite numbers, invalid UTF-8 and escaped lone surrogates.
        json.dumps(payload,ensure_ascii=False,allow_nan=False).encode('utf-8')
        if key=='case_ids':
            ids=payload[key]
            check(isinstance(ids,list) and len(ids)==len(set(ids)))
            check(all(isinstance(i,str) and str(UUID(i))==i for i in ids))
        elif key=='body_markdown':
            text=payload[key]
            check(isinstance(text,str) and '\x00' not in text)
            markdown_pins(text,pins)
        elif payload['body'] is not None:
            visit(payload['body'],0)
        return payload
    except (ValueError,TypeError,RecursionError) as exc:
        raise UnsafeWorkspace('Invalid editor draft') from exc


def checkpoint(root, state, row, content, action):
    """Caller holds history() and has revalidated the complete active account manifest."""
    check(action in ('base', 'edit', 'sync', 'resolve'))
    check(row.get('local_copy_allowed') is True and row.get('local_history_allowed') is True)
    check(row.get('policy_revision') and row.get('binding') == state['binding'])
    check(all(key in row for key in ('kind','project','board','id','codec')))
    if row['kind'] in DRAFT_KINDS:
        draft_payload(row, content)
    path = work_path(row['kind'], row['project'], row['board'], row['id'], row['codec'])
    content.decode('utf-8')
    if row['codec'] == 'json' and row['kind'] not in DRAFT_KINDS:
        json.loads(content)
    if action in ('base','sync'):
        check(sha(content) == row['sha256'])
    check(inspect_repo(root, state['binding']) == state)
    recover(root, state)
    base = state['head']
    admin = root / '.git'
    index = admin / 'index'
    with index_lock(admin):
        original = file_bytes(index)
        check(head(root)==base)
        check(not git(root, 'diff', '--cached', '--no-ext-diff','--no-textconv','--name-only','-z'))
        if base and git(root,'ls-tree',base,'--',path):
            if git(root,'cat-file','blob',base+':'+path)==content:
                return base
    check(not exists(admin / 'doitqa.index'))
    request = str(uuid4())
    staged = admin / ('doitqa.index.' + request)
    check(not exists(staged) and not exists(str(staged) + '.lock'))
    started = dict(request_id=request, private_index=True, phase='building', base=base,
                   prior=sha(original or b''))
    put(admin/'doitqa.pending', encode(started))
    git(root, 'read-tree', base or '--empty', index=staged)
    blob = git(root, 'hash-object','-w','--no-filters','--stdin',data=content).strip().decode()
    git(root,'update-index','--add','--cacheinfo','100644',blob,path,index=staged)
    tree = git(root,'write-tree',index=staged).strip().decode()
    check(not base or tree != git(root,'rev-parse',base+'^{tree}').strip().decode())
    parents = ['-p',base] if base else []
    commit = git(root,'commit-tree',tree,*parents,'-m','DoItQA '+action+' (1)').strip().decode()
    check(file_bytes(index) == original and head(root) == base)
    intent = dict(started, phase='prepared', tree=tree, commit=commit, index=sha(file_bytes(staged)))
    put(admin/'doitqa.pending', encode(intent), encode(started))
    with index_lock(admin):
        check(file_bytes(index)==original and head(root)==base)
        git(root,'update-ref','refs/heads/doitqa',commit,base or '0'*len(commit))
    put(admin/'doitqa.pending', encode(dict(intent,phase='published')), encode(intent))
    recover(root,state)
    return commit
