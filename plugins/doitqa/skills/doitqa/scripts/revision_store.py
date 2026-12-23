"""Untracked revision bodies. Call only under the managed workspace lock."""
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from uuid import UUID

import local_history as lh
from legacy_cache import unique

LIMIT = 64 * 1024 * 1024
HEX = re.compile(r'[0-9a-f]{64}')
KINDS = {'task', 'document', 'reference', 'scenario', 'case', 'request'}


def valid_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def private(path, directory=True):
    lh.owned(path, directory)
    if hasattr(os, 'geteuid'):
        lh.check(stat.S_IMODE(path.lstat().st_mode) == (0o700 if directory else 0o600))


def unexpired(timestamp):
    return datetime.fromisoformat(timestamp.replace('Z', '+00:00')) > datetime.now(timezone.utc)


def identity(client, project, board, kind, item, revision):
    lh.check(kind in KINDS and all(valid_id(v) for v in
             (client.id, client.account, project, board, item, revision)))
    return lh.sha(lh.encode([client.origin, client.account, client.id, project, board, kind, item, revision]))


def folder(client, project, board, *, create=False):
    lh.check(all(valid_id(v) for v in (project, board, client.id)))
    lh.check(client.root.resolve(strict=True) == client.root)
    lh.owned(client.root)
    path = client.root
    lh.check(HEX.fullmatch(client.binding))
    binding = client.binding
    if lh.exists(path/'.revision-retire-{}'.format(binding)):
        lh.check(not create)
        binding = '.retired-'+binding
    for part in ('revision-cache', binding, project, board):
        lh.check(part in ('revision-cache',binding) or valid_id(part))
        path = path / part
        if not lh.exists(path):
            if not create:
                return None
            path.mkdir(mode=0o700)
            os.chmod(path, 0o700, follow_symlinks=False)
            lh.sync_directory(path.parent)
        private(path)
    return path


def inventory(root):
    """Every file, including interrupted installs, counts towards the cap."""
    base = root / 'revision-cache'
    if not lh.exists(base):
        return
    private(base)
    for binding in base.iterdir():
        lh.check(re.fullmatch(r'(?:[.]retired-)?[0-9a-f]{64}',binding.name))
        private(binding)
        for project in binding.iterdir():
            lh.check(valid_id(project.name))
            private(project)
            for board in project.iterdir():
                lh.check(valid_id(board.name))
                private(board)
                for file in board.iterdir():
                    lh.check(HEX.fullmatch(file.name) or re.fullmatch(r'[.]writing-[a-z0-9_-]+', file.name))
                    private(file, False)
                    yield file


def remove(path):
    private(path, False)
    path.unlink()
    lh.sync_directory(path.parent)


def discard(client, project, board):
    """A caller must refresh preservation instructions before each discard."""
    directory = folder(client, project, board)
    if directory is None:
        return
    files = list(directory.iterdir())
    for file in files:
        lh.check(HEX.fullmatch(file.name) or re.fullmatch(r'[.]writing-[a-z0-9_-]+', file.name))
        private(file, False)
    for file in files:
        remove(file)
    lh.check(not any(directory.iterdir()))
    directory.rmdir()
    lh.sync_directory(directory.parent)


def candidate(client, project, board, kind, item, revision):
    directory = folder(client, project, board)
    if directory is None:
        return None
    name = identity(client, project, board, kind, item, revision)
    path = directory / name
    if not lh.exists(path):
        return None
    private(path, False)
    if path.stat().st_size > LIMIT:
        return None
    data = lh.file_bytes(path)
    line, separator, raw = data.partition(b'\n')
    try:
        if not separator or len(line) > 4096:
            return None
        row = json.loads(line, object_pairs_hook=unique)
        if not (row['key'] == name and row['revision'] == revision and valid_id(row['proof_id'])
                and row['policy_revision'] and unexpired(row['expires_at'])
                and type(row['bytes']) is int and row['bytes'] == len(raw) and row['digest'] == lh.sha(raw)):
            return None
        offer = {key: row[key] for key in ('revision', 'proof_id', 'digest', 'bytes')}
        return offer, raw.decode('utf-8')
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def mark_used(client, project, board, kind, item, revision):
    """Refresh eviction order only after confirmation. The signed-off expiry stays in the record."""
    if os.name != 'posix' or os.utime not in os.supports_fd:
        return
    directory = folder(client, project, board)
    if directory is None:
        return
    path = directory / identity(client, project, board, kind, item, revision)
    private(path, False)
    before = path.lstat()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)
        lh.check(os.path.samestat(before, opened) and stat.S_ISREG(opened.st_mode)
                 and opened.st_nlink == 1 and opened.st_uid == os.geteuid()
                 and stat.S_IMODE(opened.st_mode) == 0o600)
        os.utime(fd)
    finally:
        os.close(fd)


def install(client, project, board, kind, item, side, body, allowed):
    """Install one confirmed side. Only evict this account's approved files."""
    if os.name != 'posix':
        return False
    name = identity(client, project, board, kind, item, side['revision'])
    raw = body.encode('utf-8')
    lh.check(len(raw) == side['bytes'] and lh.sha(raw) == side['digest'])
    header = dict(key=name, **{k: side[k] for k in (
        'revision', 'proof_id', 'digest', 'bytes', 'policy_revision', 'expires_at')})
    record = lh.encode(header) + b'\n' + raw
    if len(record) > LIMIT or not unexpired(side['expires_at']):
        return False
    if not allowed(project,board):
        return False
    victims = []
    files = list(inventory(client.root))
    total = sum(path.stat().st_size for path in files)
    for old in sorted(files, key=lambda path: path.stat().st_mtime_ns):
        if total + len(record) <= LIMIT:
            break
        if old.parents[2].name != client.binding or not allowed(old.parents[1].name, old.parent.name):
            continue
        victims.append(old)
        total -= old.stat().st_size
    if total + len(record) > LIMIT:
        return False
    for old in victims:
        if not allowed(project,board) or not allowed(old.parents[1].name,old.parent.name):
            return False
        remove(old)
    if victims and not allowed(project, board):
        return False
    directory = folder(client, project, board, create=True)
    target = directory / name
    fd, scratch = tempfile.mkstemp(dir=directory, prefix='.writing-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        if lh.exists(target):
            private(target, False)
        os.replace(scratch, target)
        lh.sync_directory(directory)
    finally:
        if os.path.lexists(scratch):
            os.unlink(scratch)
    return True


def stale(client, project, board, prefix):
    """Only inspect this binding and non-held board, including interrupted writes."""
    directory = folder(client, project, board)
    if directory is None:
        return
    for path in directory.iterdir():
        private(path, False)
        if re.fullmatch(r'[.]writing-[a-z0-9_-]+', path.name):
            yield path
            continue
        lh.check(HEX.fullmatch(path.name))
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
                lh.check(os.path.samestat(os.fstat(stream.fileno()), path.lstat()))
                line = stream.readline(4097)
            header = json.loads(line, object_pairs_hook=unique)
            if (prefix and line.endswith(b'\n') and header['key'] == path.name
                    and header['policy_revision'].startswith(prefix) and unexpired(header['expires_at'])):
                continue
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            pass
        yield path
