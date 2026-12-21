"""Send one authorized file to DoItQA. Signed storage URLs never leave this process."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Use the installed sibling, including under python -I. Never discover modules via cwd.
_spec = importlib.util.spec_from_file_location("doitqa_connection", Path(__file__).with_name("connect.py"))
connection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(connection)
MAX_BYTES = 20 * 1024 * 1024


class TransferError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def direct(plan, data=None):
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


def upload(path, mime):
    with path.open("rb") as src:
        data = src.read(MAX_BYTES + 1)
    if not 0 < len(data) <= MAX_BYTES:
        raise TransferError("0바이트보다 크고 20MiB 이하인 파일을 선택하세요.")
    plan = _rpc("reserve", size=len(data), mime=mime, sha256=hashlib.sha256(data).hexdigest())
    if plan.get("headers", {}).get("Content-Type") != mime:
        raise TransferError("파일 형식이 일치하지 않아 전송을 중단했습니다.")
    direct(plan, data)
    ready = _rpc("confirm", ticket=str(uuid.UUID(plan["ticket"])))
    if type(ready.get("size")) is not int or ready["size"] != len(data):
        raise TransferError("서버에서 확인한 파일 크기가 다릅니다.")
    return {"upload_id": str(uuid.UUID(ready["upload_id"])), "size": len(data)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--mime", required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps({"upload_id": upload(args.path, args.mime)["upload_id"]}))
        return 0
    except TransferError as error:
        print(error, file=sys.stderr)
    except Exception:
        print("파일 전송을 확인할 수 없습니다. 원본 파일과 연결 상태를 확인하세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
