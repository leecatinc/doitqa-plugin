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


def call(tool, args):
    token = access_token()
    if not token:
        print("RECONNECT_REQUIRED: DoItQA 연결이 필요합니다. 연결을 다시 시작하세요.")
        return 2
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def rpc(method, params, sid=None, notify=False):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            body["id"] = 1
        h = dict(hdr, **({"Mcp-Session-Id": sid} if sid else {}))
        with urllib.request.urlopen(urllib.request.Request(MCP, data=json.dumps(body).encode(), headers=h), timeout=60) as r:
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
    result = res.get("result", res)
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
