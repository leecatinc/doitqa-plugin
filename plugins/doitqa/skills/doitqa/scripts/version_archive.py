"""Collect an authorized MCP version archive. Never emit a partial page set."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from urllib.request import build_opener
from uuid import UUID

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import connect
from managed_device import NoRedirect, origin

KINDS = ('reference', 'task', 'document', 'scenario', 'case', 'request', 'run', 'result')


# Serialized history::Entry. Reject extensions until their visibility is reviewed.
VERSION_FIELDS = frozenset('''
    kind item_id revision alias ordinal saved_at actor actor_name previous_revision
    restored_from reason local_resolution codec available digest bytes current
    protected actions protection_reasons
'''.split())


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()


def require(ok):
    if not ok:
        raise ValueError('inconsistent archive')


def collect(account, kind, item):
    require(connect.MCP == origin() + '/mcp')
    token = connect.access_token()
    require(token)
    connection = hashlib.sha256(token.encode()).hexdigest()
    opener = build_opener(NoRedirect())
    args = dict(kind=kind, item_id=item)
    revisions = {}
    output = bytearray(b'{"versions":[')
    while True:
        page = connect.call('export_versions', args.copy(), result_only=True,
                            transport=opener, verified_connection=connection)
        snapshot = page['snapshot']
        require(isinstance(snapshot, str) and len(snapshot) == 64)
        entry = page['entry']
        # Internal archive reads never include a comparison base or file details.
        require(set(entry) == {'version', 'body'})
        version = entry['version']
        require(set(version) == VERSION_FIELDS)
        for field in ('actor', 'previous_revision', 'restored_from'):
            value = version[field]
            require(value is None or str(UUID(value)) == value)
        for field in ('saved_at', 'actor_name', 'reason'):
            require(version[field] is None or isinstance(version[field], str))
        require(isinstance(version['alias'], str))
        require(version['ordinal'] is None or type(version['ordinal']) is int)
        require(type(version['current']) is bool and type(version['protected']) is bool)
        for field in ('actions', 'protection_reasons'):
            require(isinstance(version[field], list) and all(isinstance(v, str) for v in version[field]))
        require(version['local_resolution'] is None or version['actor'] == account)
        require(version['kind'] == kind and version['item_id'] == item)
        revision = version['revision']
        require(str(UUID(revision)) == revision and revision not in revisions)
        if revisions:
            require(snapshot == args['snapshot'] and revision == args['cursor'])
            output.extend(b',')
        actions = version['actions']
        # Reference management has its own UI. MCP checks the manager role on every page.
        require(kind == 'reference' or 'archive' in actions)
        if version['available'] is True:
            require(version['codec'] in ('json', 'markdown', 'empty', 'editor', 'request', 'snapshot'))
            require('download' in actions and isinstance(entry['body'], str))
            raw = entry['body'].encode()
            require(type(version['bytes']) is int and version['bytes'] == len(raw))
            require(version['digest'] == hashlib.sha256(raw).hexdigest())
        else:
            require(version['available'] is False and version['codec'] == 'expired' and entry['body'] is None)
            require(all(version[k] is None for k in ('local_resolution', 'digest', 'bytes')))
            require(set(actions) <= {'pin', 'archive'})
        output.extend(encode(entry))
        revisions[revision] = None
        cursor = page['next_cursor']
        if cursor is None:
            # Match apps/api/src/versioning/archive.rs snapshot, including the authenticated user.
            manifest = encode([kind, item, account, list(revisions)])
            require(hashlib.sha256(manifest).hexdigest() == snapshot)
            require(connect.access_token() == token)
            output.extend(b']}\n')
            return output
        require(str(UUID(cursor)) == cursor and cursor not in revisions)
        args.update(snapshot=snapshot, cursor=cursor)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account', required=True, type=UUID)
    parser.add_argument('--kind', required=True, choices=KINDS)
    parser.add_argument('--item', required=True, type=UUID)
    args = parser.parse_args(argv)
    try:
        data = collect(str(args.account), args.kind, str(args.item))
        if sys.stdout.buffer.write(data) != len(data):
            raise OSError()
        sys.stdout.buffer.flush()
    except Exception:
        # RPC failures may contain document bodies or sensitive connection details.
        print('전체 이력을 내보내지 못했습니다. 출력은 폐기하고 계정과 권한, 이력 변경 여부를 확인한 뒤 처음부터 다시 시도하세요.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
