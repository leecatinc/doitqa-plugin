"""Build one private, local Git bundle from explicitly selected current references."""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from uuid import UUID

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_history as lh
import reference_cache as cache


def confirm(summary):
    from reference_resolution import terminal_json
    lh.check(sys.stdin.isatty() and sys.stderr.isatty())
    nonce = secrets.token_hex(4)
    print(terminal_json(summary), file=sys.stderr)
    print('선택한 서버 문서의 최신 본문만 별도 Git 파일로 저장합니다. 이 사본은 권한 회수 후에도 남습니다.',
          '저장하려면 ' + nonce + ' 입력, 취소하려면 Enter', sep='\n', file=sys.stderr)
    return sys.stdin.readline().strip() == nonce


def windows_location(path):
    from pathlib import PureWindowsPath
    win = PureWindowsPath(path)
    lh.check(len(win.drive) == 2 and win.drive[0].isascii() and win.drive[0].isalpha()
             and win.drive[1] == ':' and win.root and all(':' not in part for part in win.parts[1:]))


def windows_drive_type(root):
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))


def local_drive(path):
    from pathlib import PureWindowsPath
    windows_location(path)
    lh.check(windows_drive_type(PureWindowsPath(path).anchor) == 3)  # DRIVE_FIXED


def private_rules(report):
    lh.check(report.isascii())
    lines = report.decode('ascii').splitlines()
    lh.check(len(lines) >= 3)
    user, owner = lines[:2]
    lh.check(user.startswith('S-1-') and owner == user)
    inherited = False
    for line in lines[2:]:
        lh.check(line.count("|") == 2)
        identity, flags, propagation = line.split('|')
        lh.check(identity in (user, 'S-1-5-18', 'S-1-5-32-544'))
        # ContainerInherit | ObjectInherit with no propagation limits.
        if identity == user and flags == '3' and propagation == '0':
            inherited = True
    lh.check(inherited)


def windows_private(folder):
    """Require a local fixed disk and a private, inheritable destination ACL."""
    import ctypes
    import subprocess
    buf = ctypes.create_unicode_buffer(32768)
    lh.check(0 < ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf)) < len(buf))
    system = Path(buf.value)
    program = system/'WindowsPowerShell'/'v1.0'/'powershell.exe'
    script = """
$ErrorActionPreference = 'Stop'
$path = [Console]::In.ReadToEnd()
$drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($path))
if ($drive.DriveType -ne [IO.DriveType]::Fixed) { exit 1 }
$user = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$sid = [Security.Principal.SecurityIdentifier]
$acl = [IO.Directory]::GetAccessControl($path)
if ($acl.GetOwner($sid).Value -ne $user) { exit 1 }
[Console]::WriteLine($user)
[Console]::WriteLine($acl.GetOwner($sid).Value)
foreach ($ace in $acl.GetAccessRules($true, $true, $sid)) {
    if ($ace.AccessControlType -eq 'Allow') {
        [Console]::WriteLine(('{0}|{1}|{2}' -f $ace.IdentityReference.Value,
            [int]$ace.InheritanceFlags, [int]$ace.PropagationFlags))
    }
}
"""
    # A path is data, never part of a script. Use a clean system working directory.
    result = subprocess.run([str(program), '-NoProfile', '-NonInteractive', '-Command',
                             '[Console]::InputEncoding=[Text.Encoding]::UTF8;'+script],
                            cwd=system, input=str(folder).encode('utf-8'), timeout=10,
                            env={'SystemRoot': str(system.parent), 'PATH': str(system)},
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lh.check(result.returncode == 0)
    private_rules(result.stdout)


def destination(workspace, path):
    # Never publish into an existing work tree, managed history or a shared directory.
    if os.name == 'nt':
        local_drive(path)
    folder = path.parent
    lh.check(path.is_absolute() and path.suffix == '.bundle' and not lh.exists(path))
    lh.check(folder.resolve(strict=True) == folder and workspace not in path.parents)
    identity = lh.directory_identity(folder)
    for parent in path.parents:
        lh.check(parent.name.casefold() not in ('.git', '.doitqa', '.doitqa-history-quarantine'))
        lh.check(not parent.name.casefold().startswith('.doitqa-history-quarantine-'))
        lh.check(not lh.exists(parent/'.git') and not lh.exists(parent/'.doitqa'))
        lh.check(not (lh.exists(parent/'HEAD') and lh.exists(parent/'objects') and lh.exists(parent/'refs')))
        lh.check(not getattr(parent.lstat(), 'st_file_attributes', 0) & 1024)
    if os.name == 'nt':
        windows_private(folder)
    else:
        lh.check(os.name == 'posix')
        lh.check(not folder.stat().st_mode & 0o077)
    lh.check(identity == lh.directory_identity(folder))
    return identity


def pack(folder, selected):
    # Start with an empty object database. Neither a checkout nor an existing
    # index, alternate, user-supplied remote or commit is an input.
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        stage = Path(temp)
        lh.git(stage, 'init', '--quiet', '--template=', '--initial-branch=doitqa')
        rows = []
        for key, (_, body) in selected.items():
            blob = lh.git(stage, 'hash-object', '-w', '--no-filters', '--stdin', data=body).strip()
            rows.append(b'100644 blob '+blob+b'\t'+key.encode('ascii')+b'.md\0')
        tree = lh.git(stage, 'mktree', '-z', data=b''.join(rows)).strip().decode('ascii')
        commit = lh.git(stage, 'commit-tree', tree, '-m', 'Selected DoItQA references').strip().decode('ascii')
        lh.git(stage, 'update-ref', 'refs/heads/doitqa', commit)
        data = lh.git(stage, 'bundle', 'create', '-', 'refs/heads/doitqa')
        lh.check(data.startswith(b'# v') and not lh.git(stage, 'remote'))
        return data


def export(workspace, client, project, board, scope, documents, output, approve=confirm):
    root = workspace/'.doitqa'
    lh.check(workspace.resolve(strict=True) == workspace and scope and documents)
    keys = sorted(set(documents))
    lh.check(len(keys) == len(documents))
    for key in [client.account, project, board, *keys]:
        lh.check(str(UUID(key)) == key)
    identity = destination(workspace, output)

    def fetch():
        client.authorize(root, project, board, False)
        with client.bundle(client.reference_link(project, board), {}) as stream:
            items, _ = cache.validate(client.account, project, board, stream, client.id)
        lh.check(all(k in items and cache.in_scope(items[k][0], scope) for k in keys))
        client.authorize(root, project, board, False)
        return {k: items[k] for k in keys}

    with lh.enrolled(root, client):
        selected = fetch()
        summary = dict(account=client.account, project=project, board=board, scope=scope,
                       destination=str(output), documents=[
                           {name: doc.get(name) for name in ('id','title','version','edit_revision','sha256','size_bytes')}
                           for doc, _ in selected.values()])
        # Validate bytes against these signed-in manifest entries again after the
        # human decision. Do not block device withdrawal or keep the bodies while idle.
        approved = lh.sha(lh.encode([doc for doc, _ in selected.values()]))
        del selected
    if not approve(summary):
        return dict(status='held')
    with lh.enrolled(root, client):
        selected = fetch()
        lh.check(lh.sha(lh.encode([doc for doc, _ in selected.values()])) == approved)
        lh.check(destination(workspace, output) == identity)
        data = pack(output.parent, selected)
        lh.check(fetch() == selected and destination(workspace, output) == identity)
        lh.put(output, data)
        return dict(status='exported', count=len(keys), sha256=lh.sha(data))


def main():
    import managed_device
    import managed_purge
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('account','project','board','scope'):
        parser.add_argument('--'+key, required=True)
    parser.add_argument('--document', action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    workspace = Path.cwd()
    client = managed_device.Device(workspace, args.account)
    rows = managed_purge.apply(workspace, client, client.register())
    lh.check(all(row['action']=='purged' for row in rows))
    print(json.dumps(export(workspace, client, args.project, args.board, args.scope, args.document, args.output)))


if __name__ == '__main__':
    try:
        main()
    except lh.HistoryBusy:
        sys.exit(lh.BUSY_MESSAGE)
    except Exception:
        sys.exit('문서를 내보내지 못했습니다. 권한과 판본, Git 설치, 개인 폴더와 새 파일 이름을 확인하세요.')
