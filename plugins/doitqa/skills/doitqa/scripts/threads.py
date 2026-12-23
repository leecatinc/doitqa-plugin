"""Read changes without marking messages as read. Only commit a processed sequence."""
import argparse
import json
import os
import uuid
import connect


def fetch(args):
    res = connect.call("threads", args, return_result=True)
    if res.get("isError") or "error" in res:
        raise SystemExit("스레드 접근 권한과 연결을 확인해 주세요.")
    return json.loads(res["content"][0]["text"])


def changes(project, thread, commit=None):
    args = dict(project_id=str(uuid.UUID(project)), thread_id=str(uuid.UUID(thread)), action="changes")
    scope = fetch(dict(args, after=0, limit=0))["cursor_scope"]
    if len(scope) != 64 or not all(x in "0123456789abcdef" for x in scope):
        raise ValueError("invalid scope")
    path = os.path.join(connect.HOME, f"thread-{connect.KEY}-{scope}.json")
    after = (connect._load(path) or {}).get("seq", 0)
    data = fetch(dict(args, after=after))
    if data["cursor_scope"] != scope:
        raise SystemExit("연결이 바뀌었습니다. 다시 확인해 주세요.")
    if commit is None:
        return data
    if commit not in [row["seq"] for row in data["events"]]:
        raise SystemExit("조회한 변경 순번을 지정해 주세요.")
    connect._save(path, {"seq": commit})
    return {"seq": commit}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("thread")
    parser.add_argument("--commit", type=int)
    opt = parser.parse_args()
    print(json.dumps(changes(opt.project, opt.thread, opt.commit), ensure_ascii=False))
