#!/usr/bin/env python3
"""DoItQA link connection for LLM tools (REQ-012 "링크로 연결").

  connect [--wait SECONDS] [--renew ID]
                             make a connection link, print it, and wait until the user allows it
                             (--renew: only if the attempt ID printed by RENEW_REQUIRED is still kept)
  finish [NUMBER]            finish the latest attempt (with the number shown in the browser, or
                             without one to retry the kept attempt after a lost answer)
  headers                    print the MCP Authorization header (refreshes the token when needed)
  status                     print whether this computer is connected
  call <TOOL> [JSON-ARGS]    call one DoItQA MCP tool directly (for the session that just connected)
  disconnect                 forget the local connection (revoke it in DoItQA 내 설정 > LLM 연결)

Only Python's standard library is used. State lives in ~/.config/doitqa (or $DOITQA_HOME):
the token pair, the registered client and the single latest attempt (older attempts are forgotten).
Set DOITQA_URL to use another DoItQA server (default https://doitqa.com).
"""

import base64
import hashlib
import json
import os
import re
import uuid
from datetime import datetime
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("DOITQA_URL", "https://doitqa.com").rstrip("/")
if os.environ.get("DOITQA_MCP_URL"):
    BASE = os.environ["DOITQA_MCP_URL"].rstrip("/").removesuffix("/mcp")
MCP = BASE + "/mcp"
HOME = os.environ.get("DOITQA_HOME") or os.path.join(os.path.expanduser("~"), ".config", "doitqa")
KEY = hashlib.sha256(BASE.encode()).hexdigest()[:12]  # one state per server
TOKEN = os.path.join(HOME, f"token-{KEY}.json")
CLIENT = os.path.join(HOME, f"client-{KEY}.json")
ATTEMPT = os.path.join(HOME, f"attempt-{KEY}.json")
CLIENT_NAME = "Claude Code (DoItQA plugin)"


class ApiError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def _save(path, data):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _post(path, body, form=False):
    data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
    ctype = "application/x-www-form-urlencoded" if form else "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": ctype, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            code = json.load(e).get("error", str(e.code))
        except ValueError:
            code = str(e.code)
        raise ApiError(e.code, code) from None


import urllib.parse  # noqa: E402  (after urllib.request so the module is complete)


def _client():
    found = _load(CLIENT)
    if found and found.get("client_id"):
        return found["client_id"]
    # The link flow never redirects; a loopback URI only satisfies registration rules.
    reg = _post("/api/oauth/register", {"client_name": CLIENT_NAME, "redirect_uris": ["http://127.0.0.1:53682/callback"],
                                        "grant_types": ["authorization_code", "refresh_token"],
                                        "response_types": ["code"], "token_endpoint_auth_method": "none"})
    _save(CLIENT, {"client_id": reg["client_id"]})
    return reg["client_id"]


def _store_tokens(tokens, client_id):
    _save(TOKEN, {"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"],
                  "expires_at": int(time.time()) + int(tokens.get("expires_in", 3600)) - 60, "client_id": client_id})


def _complete(attempt):
    """One completion request for the kept attempt; returns tokens or raises ApiError."""
    return _post(f"/api/oauth/link/{attempt['attempt_id']}/complete", {"code_verifier": attempt["verifier"]})


class _Lock:
    """One process at a time may start, finish or forget an attempt (and save its tokens)."""

    def __enter__(self):
        import fcntl
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        self.file = open(os.path.join(HOME, f"state-{KEY}.lock"), "w")
        fcntl.flock(self.file, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.file.close()


def _finish_with(attempt):
    """Completes the kept attempt. The attempt stays kept for its 10 minutes, so a lost answer can
    be fetched again (REQ-012 AC-012-17); only the answer for the kept attempt is accepted."""
    tokens = _complete(attempt)
    with _Lock():
        current = _load(ATTEMPT)
        if not current or current.get("attempt_id") != attempt["attempt_id"]:
            return False  # a newer attempt replaced this one: ignore the late answer
        _store_tokens(tokens, attempt["client_id"])
        return True


def connect(wait, renew=None):
    """Shows a link and waits. If the attempt expires before anything usable arrived, or the connection
    was ended meanwhile, makes one new link by itself (REQ-012 AC-012-18); a denied attempt is not renewed."""
    status = _connect_once(wait, after=renew)
    if status in ("expired", "revoked"):
        mine = _connect_once.last_started
        with _Lock():
            kept = _load(ATTEMPT)
        if kept and kept.get("started", 0) != mine:
            # A newer connect replaced this attempt: its expiry must not start another link.
            print("SUPERSEDED: 더 새로운 연결 시도가 있어 새 링크를 만들지 않았습니다.", flush=True)
            return 3
        usable = _usable_token()
        if usable:
            print("CONNECTED: 이미 쓸 수 있는 연결이 있어 새 링크를 만들지 않았습니다.", flush=True)
            return 0
        if usable is None:
            print("UNKNOWN: DoItQA에 연결할 수 없어 새 링크를 만들지 않았습니다. 잠시 뒤 다시 연결을 시작하세요.", flush=True)
            return 1
        print(("EXPIRED: 시간이 지나 연결하지 못했습니다." if status == "expired" else "REVOKED: 연결이 끊겼습니다.")
              + " 새 연결 링크를 만듭니다.", flush=True)
        # Renew only while this connect's attempt is still the kept one (checked and replaced under
        # one lock), so a newer connect started meanwhile is never overwritten.
        status = _connect_once(wait, after=mine)
        if status in ("expired", "revoked"):
            print("EXPIRED: 시간이 지나 연결하지 못했습니다. 다시 연결을 시작하세요.", flush=True)
    return {"connected": 0, "superseded": 3, "denied": 2, "expired": 2, "revoked": 2, "waiting": 1}[status]


def _usable_token():
    """True if the saved pair works against the server now, False if it is missing, expired or
    revoked, None if the server could not be reached (then nothing is renewed)."""
    try:
        token = access_token()
    except (ApiError, urllib.error.URLError, OSError):
        return None
    if not token:
        return False
    try:
        req = urllib.request.Request(MCP, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "doitqa-connect", "version": "1"}}}).encode(),
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                              "Accept": "application/json, text/event-stream"})
        with urllib.request.urlopen(req, timeout=20):
            return True
    except urllib.error.HTTPError as e:
        if e.code == 401:
            with _Lock():
                saved = _load(TOKEN)
                # Forget only the pair that was probed: a newer attempt may have saved a working pair
                # while this (late) answer was on its way.
                if saved and saved.get("access_token") == token:
                    os.remove(TOKEN)
                    return False
                return bool(saved)
        return None
        return None
    except (urllib.error.URLError, OSError):
        return None


def _connect_once(wait, after=None):
    started = time.time()
    _connect_once.last_started = started
    # From now on this connect is the newest: forget the older attempt at once, so a late answer to
    # the older attempt can no longer be saved while this attempt is being created. A renewal
    # (`after`) goes ahead only if the kept attempt is still the one it renews.
    with _Lock():
        if after is not None:
            current = _load(ATTEMPT)
            if not current or after not in (current.get("started"), current.get("attempt_id")):
                print("SUPERSEDED: 더 새로운 연결 시도가 있어 새 링크를 만들지 않았습니다.", flush=True)
                return "superseded"
        _save(ATTEMPT, {"attempt_id": None, "started": started})
    client_id = _client()
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    try:
        made = _post("/api/oauth/link", {"client_id": client_id, "code_challenge": challenge, "code_challenge_method": "S256"})
    except ApiError as e:
        if e.code == "invalid_client":  # the server forgot the client: register again once
            os.remove(CLIENT)
            client_id = _client()
            made = _post("/api/oauth/link", {"client_id": client_id, "code_challenge": challenge, "code_challenge_method": "S256"})
        else:
            raise
    attempt = {"attempt_id": made["attempt_id"], "verifier": verifier, "number": made["number"],
               "client_id": client_id, "created_at": int(time.time())}
    with _Lock():
        current = _load(ATTEMPT)
        if current and current.get("started", 0) > started:
            # A connect started after this one already keeps its attempt: this late answer loses.
            print("SUPERSEDED: 더 새로운 연결 시도가 있어 이 링크는 쓰지 않습니다.", flush=True)
            return "superseded"
        attempt["started"] = started
        _save(ATTEMPT, attempt)  # replaces (forgets) any older attempt
    print("DoItQA 연결 링크 (10분 동안 쓸 수 있습니다):", flush=True)
    print(made["link"], flush=True)
    print("브라우저에서 열어 로그인하고 '연결 허용'을 누르세요. 자동으로 끝나지 않으면 브라우저의 인증번호를 붙여 넣으세요.", flush=True)
    deadline = time.time() + min(wait, int(made.get("expires_in", 600)))
    interval = int(made.get("interval", 3))
    while time.time() < deadline:
        time.sleep(interval)
        try:
            if _finish_with(attempt):
                print("CONNECTED: DoItQA에 연결되었습니다.", flush=True)
                return "connected"
            print("SUPERSEDED: 더 새로운 연결 시도가 있어 이 시도는 마치지 않았습니다.", flush=True)
            return "superseded"
        except ApiError as e:
            if e.code == "authorization_pending":
                continue
            if e.code == "access_denied":
                print("DENIED: 연결하지 않았습니다. 다시 연결하려면 연결을 다시 시작하세요.", flush=True)
                return "denied"
            if e.code in ("expired_token", "invalid_grant"):
                return "expired"
            if e.code == "connection_revoked":
                return "revoked"
            continue  # transient server answer: keep waiting
        except (urllib.error.URLError, OSError):
            continue  # lost answer or network blip: the kept attempt can be completed again
    if time.time() >= attempt["created_at"] + int(made.get("expires_in", 600)):
        return "expired"
    print("WAITING_STOPPED: 자동으로 연결을 마치지 못했습니다. 브라우저의 인증번호를 붙여 넣어 주세요.", flush=True)
    return "waiting"


def finish(number=None):
    attempt = _load(ATTEMPT)
    norm = lambda s: "".join(ch for ch in s.upper() if ch.isalnum())  # noqa: E731
    if not attempt or not attempt.get("number") or (number is not None and norm(attempt["number"]) != norm(number)):
        print("NO_ATTEMPT: 이 컴퓨터에 그 번호의 연결 시도가 없습니다. 다시 연결을 시작하세요.")
        return 2
    for _ in range(10):
        try:
            if _finish_with(attempt):
                print("CONNECTED: DoItQA에 연결되었습니다.")
                return 0
            return 3
        except ApiError as e:
            if e.code == "authorization_pending":
                time.sleep(3)
                continue
            if e.code in ("expired_token", "invalid_grant", "connection_revoked"):
                return _after_finish_failed(attempt, e.code)
            if e.code == "access_denied":
                print("DENIED: 연결하지 않았습니다. 다시 연결하려면 연결을 다시 시작하세요.")
                return 2
            print(f"FAILED ({e.code}): 연결하지 못했습니다. 다시 연결을 시작하세요.")
            return 2
        except (urllib.error.URLError, OSError):
            time.sleep(3)
    print("PENDING: 아직 허용되지 않았습니다. 브라우저에서 '연결 허용'을 눌렀는지 확인하세요.")
    return 1


def _after_finish_failed(attempt, code):
    """The kept attempt expired or its connection ended while finishing by hand (REQ-012 AC-012-18):
    a new link is needed only when nothing usable is saved and this attempt is still the kept one."""
    with _Lock():
        kept = _load(ATTEMPT)
    if not kept or kept.get("attempt_id") != attempt.get("attempt_id"):
        print("SUPERSEDED: 더 새로운 연결 시도가 있어 이 시도는 마치지 않았습니다.")
        return 3
    usable = _usable_token()
    if usable:
        print("CONNECTED: 이미 쓸 수 있는 연결이 있습니다.")
        return 0
    if usable is None:
        print("UNKNOWN: DoItQA에 연결할 수 없습니다. 잠시 뒤 다시 시도하세요.")
        return 1
    what = "시간이 지나 연결하지 못했습니다" if code != "connection_revoked" else "연결이 끊겼습니다"
    print(f"RENEW_REQUIRED: {what}. 새 연결 링크가 필요합니다. (connect --renew {attempt['attempt_id']})")
    return 4


def access_token():
    """A valid access token, refreshed when needed; None when the user must connect again."""
    # The same lock as attempt completion, so a refresh and a completion never overwrite each other
    # (and a refresh token is never used twice, which would end the connection).
    with _Lock():
        t = _load(TOKEN)
        if not t:
            return None
        if time.time() < t.get("expires_at", 0):
            return t["access_token"]
        try:
            n = _post("/api/oauth/token", {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                           "client_id": t["client_id"], "resource": MCP}, form=True)
        except ApiError as e:
            if e.status in (400, 401):  # refresh expired or connection ended: connect again
                os.remove(TOKEN)
                return None
            raise
        _store_tokens(n, t["client_id"])
        return n["access_token"]


def headers():
    try:
        token = access_token()
    except (ApiError, urllib.error.URLError, OSError) as e:
        sys.stderr.write(f"doitqa: token refresh failed ({e}); try again\n")
        return 1
    if not token:
        sys.stderr.write("doitqa: not connected; ask the assistant to connect DoItQA\n")
        return 1
    print(json.dumps({"Authorization": f"Bearer {token}"}))
    return 0


def _direct_write(tool, args):
    if tool == "threads":
        return args.get("action") in ("attach", "replace_file")
    action = args.get("action")
    if tool == "attachment_upload":
        return True
    if tool == "screenmap":
        return action == "confirm_image"
    if tool == "private_notes":
        return action == "upload_file" or (action == "upload_image" and "upload_id" in args)
    if tool == "agenda":
        return (action == "file_add" and "upload_id" in args) or (
            action == "batch" and isinstance(args.get("ops"), list) and any(isinstance(op, dict) and op.get("action") == "file_add"
                                      and "upload_id" in op for op in args.get("ops") or []))
    fields = []
    if tool in ("create_task", "edit_task", "create_document", "edit_document",
                "add_comment", "create_scenario_case", "edit_scenario_case"):
        fields.append("files")
    if tool in ("create_task", "edit_task", "record_case_result", "edit_case_result"):
        fields.append("attachments")
    return any(isinstance(item, dict) and "upload_id" in item
               for field in fields if isinstance(args.get(field), list) for item in args[field])


def _metadata(value):
    """Keep mutation receipts without echoing bodies, credentials or signed locations."""
    if isinstance(value, list):
        return [_metadata(item) for item in value]
    if not isinstance(value, dict):
        return {}
    result = {}
    for k, v in value.items():
        if k in ("case", "task", "document", "result", "comment", "uploaded_files",
                 "attachments", "added_attachments", "evidence", "files", "image", "data"):
            result[k] = _metadata(v)
        elif k in ("size", "size_bytes", "expires_in", "content_version", "revision",
                   "version", "ok", "created"):
            if type(v) is not (bool if k in ("ok", "created") else int):
                raise ValueError
            result[k] = v
        elif k in ("created_at", "updated_at", "expires_at") and isinstance(v, str):
            try:
                datetime.fromisoformat(v.replace("Z", "+00:00"))
                result[k] = v
            except ValueError:
                pass
        elif k in ("image_ids", "file_ids", "attachment_ids") and isinstance(v, list):
            result[k] = [item for item in v if _identifier(item)]
        elif k in ("id", "task_id", "document_id", "case_id", "result_id", "comment_id",
                   "image_id", "file_id", "upload_id", "attachment_id") and _identifier(v):
            result[k] = v
    return result


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(
        r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}", value)


def _receipt(data, tool):
    safe = _metadata(data)
    resource = {
        "private_notes": "image", "screenmap": "image", "agenda": "file",
        "add_comment": "comment", "create_task": "task", "edit_task": "task",
        "create_document": "document", "edit_document": "document",
        "create_scenario_case": "case", "edit_scenario_case": "case",
        "record_case_result": "result", "edit_case_result": "result",
    }[tool]
    if not isinstance(safe, dict) or not (
        safe.get("id") or safe.get(resource + "_id") or
        (isinstance(safe.get(resource), dict) and safe[resource].get("id"))
    ):
        raise ValueError
    return safe


def _safe_agenda_value(v):
    if isinstance(v, dict):
        if v.get("type") in ("image", "audio", "file", "resource"):
            return "[숨김]"
        return {k: _safe_agenda_value(val) for k, val in v.items()
                if k not in ("base64", "data_base64", "headers", "blob", "bytes")}
    if isinstance(v, list):
        return [_safe_agenda_value(item) for item in v]
    if isinstance(v, str) and re.search(r"(?i)(?:[?&](?:x-amz-|sig(?:nature)?=)|data:[^,]*;base64,)", v):
        return "[숨김]"
    return v


def _local_preview(ops, terminal):
    if not terminal.isatty():
        return
    # Render the retained operations here only. The server cannot supply these fields.
    for i, op in enumerate(ops):
        details = _safe_agenda_value(op)
        if op.get("action") == "file_add":
            details.pop("content", None)
        print(f"{i + 1}. {json.dumps(details, ensure_ascii=False)}", file=terminal)


def _agenda_output(data, args):
    if args.get("preview"):
        if type(data.get("removes")) is not bool:
            raise ValueError
        token = data["confirm_token"]
        if not re.fullmatch(r"[0-9]+\.[A-Za-z0-9_-]{43}", token):
            raise ValueError
        expiry = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        if int(expiry.timestamp()) != int(token.split(".")[0]):
            raise ValueError
        targets = []
        if len(data["targets"]) != len(args["ops"]):
            raise ValueError
        for i, target in enumerate(data["targets"]):
            op = args["ops"][i]
            if type(target["index"]) is not int or target["index"] != i or target["action"] != op["action"]:
                raise ValueError
            row = {"index": i, "action": op["action"]}
            for key in ("id", "board_id", "project_id", "author_id", "comment_id",
                        "file_id", "space_id", "calendar_id", "journal_id", "upload_id"):
                if (op.get(key) is not None) != (key in target):
                    raise ValueError
                if key in target:
                    local = op[key]
                    if key not in ("space_id", "calendar_id", "journal_id") or local not in ("calendar", "journal"):
                        local = str(uuid.UUID(local))
                    if local != target[key]:
                        raise ValueError
                    row[key] = local
            if op["action"] == "file_add":
                if type(target.get("size")) is not int or not 0 < target["size"] <= 5 * 1024 * 1024:
                    raise ValueError
                row["size"] = target["size"]
            for key in ("revision", "target_revision"):
                if op.get(key) is not None or key in target:
                    if type(target.get(key)) is not int or target[key] != op.get(key):
                        raise ValueError
                    row[key] = target[key]
            targets.append(row)
        _local_preview(args["ops"], sys.stderr)
        return dict(confirm_token=token, expires_at=expiry.isoformat(),
                    removes=data["removes"], targets=targets)
    if type(data.get("interrupted", False)) is not bool:
        raise ValueError
    results = []
    if not isinstance(data["results"], list) or len(data["results"]) != len(args["ops"]):
        raise ValueError
    for i, item in enumerate(data["results"]):
        if type(item["index"]) is not int or item["index"] != i or type(item["ok"]) is not bool:
            raise ValueError
        row = {"index": i, "ok": item["ok"] is True}
        if row["ok"]:
            value = item.get("data")
            # Keep revisions and IDs for mixed operations without echoing file bodies.
            row["data"] = _receipt(value, "agenda") if args["ops"][i]["action"] == "file_add" else _metadata(value)
        else:
            code = item.get("error", "")
            row["error"] = code if code in _UPLOAD_HINTS or code in {
                "not_executed", "invalid_agenda", "not_found", "revision_conflict", "file_too_large",
                "confirm_required", "too_many_requests", "internal", "bad_request", "unauthorized",
            } else "unknown"
        results.append(row)
    return dict(results=results, interrupted=data.get("interrupted", False))


def call(tool, args, *, return_result=False, transport=None, result_only=False, verified_connection=None, managed_publish=None):
    options = dict(transport=transport, result_only=result_only,
                   verified_connection=verified_connection, managed_publish=managed_publish)
    if result_only or return_result or not _direct_write(tool, args):
        return _call(tool, args, return_result=return_result, **options)
    try:
        return _call(tool, args, return_result=False, **options)
    except Exception:
        print("첨부 결과를 확인하지 못했습니다. 다시 시도하기 전에 저장 여부를 확인하세요.")
        return 1


_UPLOAD_HINTS = {
    "comment_images_only": "이 댓글이 지원하는 이미지나 미디어 형식을 확인하세요.",
    "attachments_log_only": "첨부 유형을 로그로 지정하세요.",
    "file_type_not_allowed": "지원하지 않는 파일 형식입니다.",
    "file_too_large": "파일별 크기 한도를 확인하세요. 대용량 미디어는 직접 전송하세요.",
    "files_too_large": "일반 첨부와 Base64 파일의 합계는 요청당 36MiB까지입니다.",
    "edit_conflict": "글이 변경됐습니다. 최신 내용을 확인한 뒤 다시 수정하세요.",
    "duplicate_file_name": "본문 파일 이름이 중복됩니다. 서로 다른 이름을 사용하세요.",
    "unreferenced_file": "본문에서 첨부 파일을 참조하도록 Markdown 링크를 확인하세요.",
    "request_in_progress": "이전 요청의 저장 여부를 확인하세요. 새 요청으로 다시 보내지 마세요.",
    "request_conflict": "같은 요청 ID의 기존 입력과 현재 입력이 다릅니다. 저장 내역을 확인하세요.",
    "confirm_token_mismatch": "확인 기한이 지났거나 작업이 변경됐습니다. 다시 미리 보고 승인받으세요.",
    "invalid_upload": "파일 소유자와 형식, 만료 여부를 확인하세요.",
    "direct_upload_unavailable": "직접 전송을 사용할 수 없습니다.",
    "upload_limit": "임시 파일 한도에 도달했습니다.",
    "forbidden": "대상에 쓸 권한을 확인하세요.",
    "storage_full": "저장 공간이 부족합니다.",
    "owner_storage_full": "프로젝트 소유자의 저장 공간이 부족합니다.",
    "personal_storage_full": "내 저장 공간이 부족합니다.",
}


def _upload_error(result):
    for part in result.get("content") or []:
        code = part.get("text", "").partition(":")[0]
        if code in _UPLOAD_HINTS:
            return f"{code} {_UPLOAD_HINTS[code]}"
    return "첨부 요청이 실패했습니다. 저장 여부와 권한을 확인하세요."


def _call(tool, args, *, return_result, transport, result_only, verified_connection, managed_publish):
    if not return_result and (
        (tool == "attachment_upload" and args.get("action") == "reserve")
        or (tool == "screenmap" and args.get("action") == "reserve_image")
    ):
        print("서명 주소를 보호하려면 attachment.py 또는 screenmap.py를 사용하세요.")
        return 2
    token = access_token()
    if not token:
        if result_only:
            raise ValueError("connection unavailable")
        print("RECONNECT_REQUIRED: DoItQA 연결이 필요합니다. 연결을 다시 시작하세요.")
        return 2
    # Check the same credential used for the whole RPC, including initialization.
    if verified_connection is not None and not secrets.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), verified_connection):
        raise ValueError("connection changed; verify the account again")
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def rpc(method, params, sid=None, notify=False):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            body["id"] = 1
        h = dict(hdr, **({"Mcp-Session-Id": sid} if sid else {}))
        if method == 'tools/call' and managed_publish is not None:
            if not (verified_connection and result_only and transport is not None and
                    tool in ('edit_ai_reference','edit_scenario_run','edit_case_result')):
                raise ValueError('invalid managed publication')
            h['X-DoItQA-Device'] = managed_publish()
            h['X-DoItQA-Revision-Cache'] = '2'
        send = transport.open if transport is not None else urllib.request.urlopen
        with send(urllib.request.Request(MCP, data=json.dumps(body).encode(), headers=h), timeout=60) as r:
            raw = r.read().decode()
            sid = r.headers.get("Mcp-Session-Id") or sid
        if raw.lstrip().startswith(("event:", "data:")):
            raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
        return sid, (json.loads(raw) if raw.strip() else None)

    sid, _ = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "doitqa-connect", "version": "1"}})
    try:
        rpc("notifications/initialized", {}, sid, notify=True)
    except urllib.error.URLError:
        pass
    if tool == "--list":
        _, res = rpc("tools/list", {}, sid)
        print(json.dumps([t["name"] for t in res["result"]["tools"]], ensure_ascii=False))
        return 0
    _, res = rpc("tools/call", {"name": tool, "arguments": args}, sid)
    if result_only:
        result = res["result"]
        if result.get("isError") or len(result["content"]) != 1:
            raise ValueError("tool call failed")
        return json.loads(result["content"][0]["text"])
    result = res.get("result", res)
    if return_result:
        return result
    if _direct_write(tool, args):
        # Raw terminal diagnostics must never echo an upstream response.
        if result.get("isError") or "error" in result or not result.get("content"):
            print(_upload_error(result))
            return 1
        part, = result["content"]
        data = json.loads(part["text"])
        if not isinstance(data, dict):
            raise ValueError
        if tool == "agenda" and args.get("action") == "batch":
            safe = _agenda_output(data, args)
        elif tool == "attachment_upload":
            size = data["size"]
            if type(size) is not int or not 1 <= size <= 500_000_000 or data["expires_in"] != 1800:
                raise ValueError
            safe = dict(upload_id=str(uuid.UUID(data["upload_id"])), size=size, expires_in=1800)
        elif tool == "threads":
            safe = {k: str(uuid.UUID(data[k])) for k in ("thread_id", "file_id", "message_id")}
            safe["version"] = int(data["version"])
        elif tool == "private_notes" and args.get("action") == "upload_file":
            if type(data["size"]) is not int or not 1 <= data["size"] <= 500_000_000:
                raise ValueError
            safe = dict(id=str(uuid.UUID(data["id"])), size=data["size"])
        else:
            safe = _receipt(data, tool)
        print(json.dumps(safe, ensure_ascii=False))
        return 0
    for part in result.get("content", []):
        print(part.get("text", json.dumps(part, ensure_ascii=False)[:2000]))
    return 1 if result.get("isError") else 0


def check_for_update():
    # Script fallback for sessions where the plugin's MCP tools aren't loaded yet.
    if os.environ.get("DOITQA_AUTO_UPDATE") == "0":
        return
    updater = os.path.join(os.path.dirname(os.path.abspath(__file__)), "update.py")
    try:
        subprocess.Popen([sys.executable, "-I", updater, "--daily"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "connect" or (cmd == "finish" and len(argv) in (1, 2)) or (cmd == "call" and len(argv) >= 2):
        check_for_update()
    if cmd == "connect":
        wait = int(argv[argv.index("--wait") + 1]) if "--wait" in argv else 600
        renew = argv[argv.index("--renew") + 1] if "--renew" in argv else None
        return connect(wait, renew)
    if cmd == "finish" and len(argv) in (1, 2):
        return finish(argv[1] if len(argv) == 2 else None)
    if cmd == "headers":
        return headers()
    if cmd == "status":
        print("CONNECTED" if _load(TOKEN) else "NOT_CONNECTED")
        return 0
    if cmd == "call" and len(argv) >= 2:
        return call(argv[1], json.loads(argv[2]) if len(argv) > 2 else {})
    if cmd == "disconnect":
        for path in (TOKEN, ATTEMPT):
            if os.path.exists(path):
                os.remove(path)
        print("이 컴퓨터의 DoItQA 연결 정보를 지웠습니다. 연결 자체는 DoItQA 내 설정 > LLM 연결에서 끊을 수 있습니다.")
        return 0
    print(__doc__)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
