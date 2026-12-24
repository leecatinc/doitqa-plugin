"""Send one authorized file to DoItQA. Signed storage URLs never leave this process."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Use the installed sibling, including under python -I. Never discover modules via cwd.
_spec = importlib.util.spec_from_file_location("doitqa_connection", Path(__file__).with_name("connect.py"))
connection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(connection)
MAX_BYTES = 20 * 1024 * 1024  # Also imported by screenmap.py for its image limit.
CHUNK = 1024 * 1024
MEDIA = {
    ".mp4": ("video/mp4", 500_000_000),
    ".mov": ("video/quicktime", 500_000_000),
    ".webm": ("video/webm", 500_000_000),
    ".mp3": ("audio/mpeg", 100_000_000),
    ".wav": ("audio/wav", 100_000_000),
    ".html": ("text/html", 50_000_000),
    ".htm": ("text/html", 50_000_000),
}
CHECKER = Path(__file__).resolve().parents[1] / "html" / "check.cjs"


class TransferError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def direct(plan, data=None, *, size=None):
    url = urllib.parse.urlsplit(plan["url"])
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.port not in (None, 443) or not url.hostname.endswith(".r2.cloudflarestorage.com")):
        raise TransferError("허용되지 않은 저장소 주소입니다.")
    headers = plan.get("headers", {})
    for name, value in headers.items():
        if name.lower() not in {"content-type", "if-none-match"} or data is None:
            raise TransferError("허용되지 않은 전송 헤더입니다.")
    if data is not None and (set(headers) != {"Content-Type","If-None-Match"} or headers["If-None-Match"] != "*"):
        raise TransferError("파일 덮어쓰기 방지 설정을 확인하세요.")
    req = urllib.request.Request(plan["url"], data=data, method="PUT" if data is not None else "GET",
                                 headers=headers)
    if size is not None:
        # urllib would otherwise send an iterable with chunked transfer encoding.
        req.add_header("Content-Length", str(size))
    try:
        response = urllib.request.build_opener(NoRedirect()).open(req, timeout=90)
    except urllib.error.HTTPError as error:
        error.close()
        # A prior PUT may have succeeded despite a lost response. The verifier
        # must still confirm the exact digest and length before attaching it.
        if data is None:
            raise
        if error.code == 412:
            return
        if 300 <= error.code < 400:
            raise TransferError("저장소가 다른 주소로 연결을 요청해 업로드를 차단했습니다.") from None
        if error.code == 403:
            raise TransferError("저장소가 업로드를 거절했습니다. 권한과 업로드 주소의 만료 여부를 확인하세요.") from None
        if 400 <= error.code < 500:
            raise TransferError(f"저장소가 업로드 요청을 거절했습니다(HTTP {error.code}).") from None
        raise TransferError("저장소 오류로 업로드 결과를 확인하지 못했습니다. 저장 여부를 먼저 확인하세요.") from None
    with response:
        if response.status not in (200, 201, 204):
            raise TransferError("저장소 응답을 확인할 수 없습니다.")
        if data is None:
            return response.read(MAX_BYTES + 1)


def _rpc(action, **params):
    reply = connection.call("attachment_upload", dict(action=action, **params), return_result=True)
    if not isinstance(reply, dict) or reply.get("isError") or not reply.get("content"):
        # Only show allowlisted codes. Transport diagnostics can include signed links.
        parts = reply.get("content") if isinstance(reply, dict) and reply.get("isError") is True else None
        part = parts[0] if isinstance(parts, list) and len(parts) == 1 else None
        text = part.get("text") if isinstance(part, dict) else None
        reason = text.partition(":")[0].split(" ", 1)[0] if isinstance(text, str) else ""
        for code, message in (
            ("direct_upload_unavailable", "직접 전송을 사용할 수 없습니다."),
            ("upload_limit", "임시 파일 한도에 도달했습니다. 만료 후 다시 시도하세요."),
            ("invalid_upload", "첨부의 유효 시간과 형식, 내용을 확인하세요."),
        ):
            if code == reason:
                raise TransferError(f"{code} {message}")
        raise TransferError("첨부를 확인하지 못했습니다. 연결 상태를 확인하세요.")
    parts = reply["content"]
    if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict)
            or parts[0].get("type") != "text" or not isinstance(parts[0].get("text"), str)
            or "error" in reply or reply.get("isError", False) is not False):
        raise TransferError("첨부 결과를 확인하지 못했습니다.")
    try:
        data = json.loads(parts[0]["text"])
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise TransferError("첨부 결과를 확인하지 못했습니다.")
    return data


def _limit(path, mime):
    token = r"[A-Za-z0-9!#$&^_.+-]+"
    if len(mime) > 150 or not re.fullmatch(f"{token}/{token}", mime):
        raise TransferError("MIME 형식을 확인하세요.")
    media = MEDIA.get(path.suffix.lower())
    if media or any(mime.lower() == kind for kind, _ in MEDIA.values()):
        if not media or mime != media[0]:
            raise TransferError("파일 확장자와 MIME 형식이 일치하지 않습니다.")
        return media[1]
    return MAX_BYTES


def _preflight(path, size, digest, steps):
    command = ["node", str(CHECKER), str(path.absolute())]
    if steps:
        command.extend(["--steps", *steps])
    # Never forward connection credentials, Node preload options or checker diagnostics.
    allowed = ("PATH", "HOME", "USERPROFILE", "SystemRoot", "LOCALAPPDATA", "TEMP", "TMP",
               "TMPDIR", "XDG_CACHE_HOME", "PLAYWRIGHT_BROWSERS_PATH", "DOITQA_CHROMIUM",
               "DOITQA_HTML_HOME", "DOITQA_HTML_RUNNER")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env, timeout=180)
        report = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise TransferError("HTML 검사를 완료하지 못했습니다. Node.js와 html/check.cjs 설치를 확인하세요.") from None
    issues = report.get("issues") if isinstance(report, dict) else None
    if (isinstance(issues, list) and any(isinstance(issue, dict) and issue.get("code") == "runner-hash"
                                         for issue in issues)):
        raise TransferError("DoItQA 실행기의 SHA-256이 다릅니다. 호환성을 확인하고 플러그인을 업데이트한 뒤 다시 검사하세요.")
    if (result.returncode != 0 or not isinstance(report, dict) or report.get("ready") is not True
            or report.get("runner") != "passed" or report.get("static") != "passed"
            or issues != []):
        raise TransferError("HTML 미리보기 검사를 통과하지 못했습니다. html/check.cjs에서 실패한 항목을 확인하고 사본을 수정하세요.")
    if (type(report.get("fileBytes")) is not int or report["fileBytes"] != size
            or report.get("fileSha256") != digest):
        raise TransferError("HTML 검사 결과와 원본의 크기 또는 SHA-256이 다릅니다. 같은 파일을 다시 검사하세요.")
    checks = report.get("checks")
    if (not isinstance(checks, list) or len(checks) != 3
            or any(not isinstance(row, dict) or row.get("width") != width
                   or type(row.get("clicks")) is not int or row["clicks"] < 0
                   or (steps and row["clicks"] != len(steps))
                   for row, width in zip(checks, (390, 768, 1280)))):
        raise TransferError("390·768·1280px에서 첫 화면과 클릭 순서를 모두 검사하세요.")


def _chunks(src, size):
    while size:
        count = min(CHUNK, size)
        block = src.read(count)
        if len(block) != count:
            raise TransferError("전송 중 파일 크기가 달라졌습니다.")
        size -= count
        yield block
    if src.read(1):
        raise TransferError("전송 중 파일 크기가 달라졌습니다.")


def _verified(src, size, hashes):
    # Never give urllib a block that differs from the one hashed for reserve.
    src.seek(0)
    for index, block in enumerate(_chunks(src, size)):
        if hashlib.sha256(block).digest() != hashes[index]:
            raise TransferError("검사 후 파일이 바뀌어 전송을 중단했습니다.")
        yield block


def _unchanged(path, original):
    current = path.stat()
    if (not os.path.samestat(original, current) or original.st_size != current.st_size
            or original.st_mtime_ns != current.st_mtime_ns or original.st_ctime_ns != current.st_ctime_ns):
        raise TransferError("검사 후 파일이 바뀌었습니다. 다시 확인하세요.")


def upload(path, mime, *, download_only=False, steps=None):
    limit = _limit(path, mime)
    if ((download_only or steps) and mime != "text/html") or (download_only and steps):
        raise TransferError("HTML 미리보기 검사와 다운로드 전용 옵션을 확인하세요.")
    if not path.is_file():
        raise TransferError("업로드할 일반 파일을 선택하세요.")
    with path.open("rb") as src:
        original = os.fstat(src.fileno())
        size = original.st_size
        if not stat.S_ISREG(original.st_mode) or not 0 < size <= limit:
            raise TransferError(f"1~{limit:,}바이트인 일반 파일을 선택하세요. 현재 크기는 {size:,}바이트입니다.")
        if size <= CHUNK:
            data, = _chunks(src, size)
            digest = hashlib.sha256(data)
        else:
            digest = hashlib.sha256()
            hashes = []
            for block in _chunks(src, size):
                digest.update(block)
                hashes.append(hashlib.sha256(block).digest())
            data = _verified(src, size, hashes)
        if mime == "text/html" and not download_only:
            _preflight(path, size, digest.hexdigest(), steps)
        _unchanged(path, original)
        plan = _rpc("reserve", size=size, mime=mime, sha256=digest.hexdigest())
        if plan.get("headers", {}).get("Content-Type") != mime:
            raise TransferError("파일 형식이 일치하지 않아 전송을 중단했습니다.")
        _unchanged(path, original)
        if size <= CHUNK:
            direct(plan, data)
        else:
            direct(plan, data, size=size)
        _unchanged(path, original)
    ready = _rpc("confirm", ticket=str(uuid.UUID(plan["ticket"])))
    if type(ready.get("size")) is not int or ready["size"] != size:
        raise TransferError("서버에서 확인한 파일 크기가 다릅니다.")
    return {"upload_id": str(uuid.UUID(ready["upload_id"])), "size": size}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("path", type=Path)
    parser.add_argument("--mime", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--steps", nargs="+", help="HTML 미리보기에서 순서대로 클릭할 선택자")
    mode.add_argument("--download-only", action="store_true", help="사용자가 HTML 원본 다운로드만 요청한 경우에만 검사 생략")
    args = parser.parse_args(argv)
    try:
        result = upload(args.path, args.mime, download_only=args.download_only, steps=args.steps)
        print(json.dumps({"upload_id": result["upload_id"]}))
        return 0
    except TransferError as error:
        print(error, file=sys.stderr)
    except Exception:
        print("파일 전송을 확인할 수 없습니다. 원본 파일과 연결 상태를 확인하세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
