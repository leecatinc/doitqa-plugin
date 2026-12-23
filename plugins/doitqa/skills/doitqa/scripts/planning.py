"""Check planning evidence or submit reviewed changes via the installed MCP connection."""
import argparse
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import uuid

_spec = importlib.util.spec_from_file_location("doitqa_connection", Path(__file__).with_name("connect.py"))
connection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(connection)


class Blocked(Exception):
    """Only fixed error codes can be printed. Never expose upstream text or bodies."""


def require(condition, code="invalid_input"):
    if not condition:
        raise Blocked(code)


def call(tool, **params):
    with contextlib.redirect_stdout(io.StringIO()):
        result = connection.call(tool, params, return_result=True)
    require(isinstance(result, dict) and not result.get("isError") and "error" not in result,
            "mcp_error")
    part, = result["content"]
    return json.loads(part["text"])


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_field")
    return obj


def project(root, selected):
    config = root / ".doitqa.json"
    scope = None
    if config.is_symlink():
        raise Blocked("check_workspace")
    if config.exists():
        saved = json.loads(config.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        require(isinstance(saved, dict) and saved.get("project_id"), "check_workspace")
        require(not selected or saved["project_id"] == selected, "project_conflict")
        selected = saved["project_id"]
        scope = saved.get("scope")
        require(scope is None or (isinstance(scope, str) and scope.strip()), "check_workspace")
    require(selected, "project_required")
    project_id = str(uuid.UUID(selected))
    require(sum(p["id"] == project_id for p in call("list_projects")) == 1, "check_project")
    return project_id, scope


def same_analysis(current, analysis):
    return bool(current and current["commit"] == analysis["commit"]
                and sorted(current["sources"]) == analysis["sources"])


def plan_changes(item, current):
    changes = item["changes"]
    require(isinstance(changes, list))
    if not changes:
        return {}
    raw = call("read_ai_reference", document_id=item["document_id"])
    require(raw["id"] == item["document_id"], "wrong_document")
    body = raw["body"]
    ranges = []
    pending = [change for proposal in current["proposals"] if not proposal["stale"]
               for change in proposal["changes"]]
    new = []
    for change in changes:
        require(set(change) == {"before", "after", "reason", "source"}
                and all(isinstance(v, str) for v in change.values())
                and change["reason"].strip() and change["source"].strip())
        before = change["before"]
        require(before != change["after"])
        pos = body.find(before) if before else len(body)
        require(pos >= 0 and (not before or body.find(before, pos + 1) < 0), "ambiguous_text")
        end = pos + len(before)
        require(all(pos != start and (pos >= stop or end <= start) for start, stop in ranges),
                "overlap")
        ranges.append((pos, end))
        if change not in pending:
            new.append(change)
    return {"changes": new} if new else {}


FEATURE_FIELDS = {"id", "name", "condition", "action", "expected", "implementation", "source",
                  "status", "document_id", "section", "edit_revision", "case_ids", "issue_ids",
                  "thread_id", "manual"}


def merge_features(features, patches):
    require(isinstance(patches, list))
    merged = {f["id"]: {k: v for k, v in f.items() if k in FEATURE_FIELDS} for f in features}
    require(len(merged) == len(features), "duplicate_feature")
    seen = set()
    for patch in patches:
        key = patch["id"]
        require(isinstance(key, str) and key.strip() and key not in seen, "duplicate_feature")
        seen.add(key)
        old = merged.get(key, {})
        require(not old.get("manual") and "manual" not in patch, "manual_feature")
        require(patch.keys() <= FEATURE_FIELDS)
        feature = {**old, **patch}
        require(FEATURE_FIELDS - {"manual", "document_id", "section", "edit_revision", "thread_id"}
                <= feature.keys())
        require(feature["status"] in ("match", "mismatch", "plan_only", "code_only", "unknown"))
        for field in ("case_ids", "issue_ids"):
            ids = feature[field]
            require(isinstance(ids, list) and len(ids) == len(set(ids)))
        merged[key] = feature
    return list(merged.values())


def process(item, target, apply):
    doc = "document_id" in item
    field, patch = ("document_id", "changes") if doc else ("screen_id", "features")
    allowed = {field, "revision", "analysis", patch, "edit_revision" if doc else "board_id"}
    require(item.keys() <= allowed)
    current = call("planning", action="plan_get" if doc else "screen_get", **{field: target})
    require(current[field] == target, "wrong_target")
    guards = ("revision", "edit_revision") if doc else ("revision",)
    for key in guards:
        require(type(item[key]) is int and item[key] == current[key], "conflict")
    if doc:
        require(current["status"] != "retired", "retired")
    analysis = item["analysis"]
    require(set(analysis) == {"commit", "sources"} and isinstance(analysis["commit"], str)
            and analysis["commit"].strip() and isinstance(analysis["sources"], list)
            and analysis["sources"] and all(isinstance(s, str) and s.strip() for s in analysis["sources"]))
    sources = set(analysis["sources"])
    if doc:
        sources.add(f"document:{target}@{item['edit_revision']}")
    analysis = dict(analysis, sources=sorted(sources))
    changed = not same_analysis(current.get("analysis"), analysis)
    if patch not in item:
        stale = any(row.get("stale") for row in current["proposals" if doc else "features"])
        return "review" if changed or stale else "unchanged"
    require(current["can_propose" if doc else "can_edit"] is True, "forbidden")
    payload = {field: target, "analysis": analysis, **{k: item[k] for k in guards}}
    if doc:
        delta = plan_changes(item, current)
        if not delta and not changed:
            return "unchanged"
        action = "plan_propose" if delta else "plan_analyze"
        payload.update(delta)
    else:
        original = current["features"]
        merged = merge_features(original, item[patch])
        if merged == merge_features(original, []) and not changed:
            return "unchanged"
        action = "screen_save"
        payload["features"] = merged
    if not apply:
        return "preview_" + action
    saved = call("planning", action=action, **payload)
    require(saved[field] == target and saved["revision"] >= item["revision"], "verify_save")
    if doc:
        require(saved["edit_revision"] == item["edit_revision"] and saved["status"] == current["status"],
                "verify_save")
        if delta and saved["proposals"] == current["proposals"]:
            return "no_new_proposal"
    else:
        by_id = {f["id"]: f for f in saved["features"]}
        require(all(f["id"] in by_id and all(by_id[f["id"]].get(k) == v for k, v in f.items())
                    for f in item[patch]), "verify_save")
    return action


def batch(root, selected, data, apply=False):
    project_id, scope = project(root, selected)
    require(data["project_id"] == project_id, "project_conflict")
    items = data["items"]
    require(isinstance(items, list) and items)
    documents = boards = None
    screens = {}
    seen = set()
    results = []
    for index, item in enumerate(items):
        try:
            require(isinstance(item, dict))
            doc = "document_id" in item
            target = str(uuid.UUID(item["document_id" if doc else "screen_id"]))
            require((doc, target) not in seen, "duplicate_target")
            seen.add((doc, target))
            if doc:
                if documents is None:
                    filters = {"scope": scope} if scope else {}
                    listing = call("list_ai_reference", project_id=project_id, **filters)
                    missing = set(listing.get("missing_scope_boards", []))
                    documents = {d["id"] for d in listing["documents"]
                                 if (d["category"] == "plan" or d.get("plan_status") in ("draft", "confirmed"))
                                 and d.get("plan_status") != "retired" and d["board_id"] not in missing}
                require(target in documents, "check_document")
            else:
                if boards is None:
                    boards = {b["id"] for b in call("list_boards", project_id=project_id)
                              if b["kind"] == "screenmap"}
                board = item["board_id"]
                require(board in boards, "check_board")
                if board not in screens:
                    rows = call("screenmap", action="list", board_id=board)["screens"]
                    screens[board] = {s["id"] for s in rows}
                require(target in screens[board], "check_screen")
            results.append(dict(index=index, status=process(item, target, apply)))
        except Blocked as exc:
            results.append(dict(index=index, error=str(exc)))
        except Exception:
            results.append(dict(index=index, error="check_input_and_server"))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--project-id", help="User-confirmed project when .doitqa.json is missing")
    parser.add_argument("--apply", action="store_true", help="Save reviewed items (default is dry run)")
    args = parser.parse_args()
    try:
        require(args.workspace.is_dir(), "check_workspace")
        data = json.load(sys.stdin, object_pairs_hook=unique_fields)
        results = batch(args.workspace, args.project_id, data, args.apply)
    except Blocked as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except Exception:
        print('{"error":"check_input_and_server"}')
        return 2
    print(json.dumps({"results": results}))
    return int(any("error" in row for row in results))


if __name__ == "__main__":
    sys.exit(main())
