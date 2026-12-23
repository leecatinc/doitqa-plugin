"""Validate the in-memory review_reference_impact stream. No disk or network I/O."""
from uuid import UUID
import re
from time import monotonic
from concurrent.futures import Future
from threading import Lock


class Incomplete(ValueError):
    """Do not release a proposal built from this stream."""


def require(valid):
    if not valid:
        raise Incomplete("incomplete_reference_impact")


def identifier(value):
    try:
        require(str(UUID(str(value))) == value)
    except (ValueError, TypeError, AttributeError):
        raise Incomplete("invalid_impact_id") from None
    return value


class ConnectionLimit:
    """One instance per connected MCP session, shared by all its callers."""
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.after = 0
        self.lock = Lock()

    def limited(self):
        with self.lock:
            self.after = max(self.after, self.clock()+60)

    def ready(self):
        with self.lock:
            return self.clock() >= self.after


class IndexChecks:
    """Coordinate list requests only. Never reuse an access decision or a body."""
    def __init__(self, clock=monotonic, *, limit=None):
        self.clock = clock
        self.limit = limit or ConnectionLimit(clock)
        self.last = {}
        self.pending = {}
        self.lock = Lock()

    def check(self, user, project, board, scope, fetch, *, explicit=False):
        key = identifier(user), identifier(project), identifier(board), scope
        with self.lock:
            active = self.pending.get(key)
            if active is None:
                if not explicit and self.clock() - self.last.get(key, float("-inf")) < 3600:
                    return None
                if not self.limit.ready():
                    raise Incomplete("impact_rate_limited")
                future = self.pending[key] = Future()
        if active is not None:
            return active.result()
        try:
            result = fetch()
            with self.lock:
                self.last[key] = self.clock()
            future.set_result(result)
            return result
        except BaseException as error:
            if getattr(error, "status", None) == 429 or getattr(error, "code", None) == 429:
                self.limit.limited()
            future.set_exception(error)
            raise
        finally:
            with self.lock:
                del self.pending[key]


class Review:
    def __init__(self, configured_user, identity, project, request, *, clock=monotonic, limit=None):
        require(identifier(configured_user) == identity.get("connected_user_id"))
        self.clock = clock
        self.deadline = clock() + 600
        self.limit = limit or ConnectionLimit(clock)
        self.user = configured_user
        self.project = identifier(project)
        self.request = identifier(request)
        self.operation = self.document = self.cursor = self.receipt = None
        self.page = 0
        self.items = {}
        self.expected_targets = self.expected_document = None
        self.stopped = False
        self.confirmed = False

    def active(self):
        if self.clock() >= self.deadline:
            self.cancel()
            raise Incomplete("impact_expired")
        return not self.stopped

    def ready(self):
        return self.active() and self.limit.ready()

    def limited(self):
        self.limit.limited()

    def start(self, *, code=None, document=None, all_items=False, targets=None):
        require(self.ready() and self.operation is None and type(all_items) is bool)
        args = dict(action="start", project_id=self.project, expected_user_id=self.user,
                    request_id=self.request)
        if code is not None:
            require(document is None and not all_items and targets is None)
            require(isinstance(code, str) and re.fullmatch("[0-9a-fA-F]{64}", code))
            self.expected_targets = self.expected_document = None
            return dict(args, selection_code=code)
        args["document_id"] = identifier(document)
        if all_items:
            require(targets is None)
            self.expected_targets, self.expected_document = None, args["document_id"]
            return dict(args, all=True)
        require(isinstance(targets, list) and 1 <= len(targets) <= 100)
        unique = set()
        for item in targets:
            require(isinstance(item, dict) and set(item) == {"kind", "id"})
            require(item["kind"] in ("issue", "backlog", "case", "scenario"))
            unique.add((item["kind"], identifier(item["id"])))
        require(len(unique) == len(targets))
        self.expected_targets, self.expected_document = unique, args["document_id"]
        return dict(args, targets=[dict(kind=k,id=i) for k,i in sorted(unique)])

    def cancel(self):
        self.stopped = True
        self.confirmed = False
        self.items.clear()
        self.operation = self.document = self.cursor = self.receipt = None
        return {"action": "cancel", "request_id": self.request}

    def accept(self, page):
        try:
            return self._accept(page)
        except (KeyError, ValueError, AttributeError, IndexError, TypeError):
            self.cancel()
            raise Incomplete("incomplete_reference_impact") from None

    def _accept(self, page):
        require(self.active() and not self.receipt and page["page"] == self.page + 1 <= 200)
        op, doc = identifier(page["operation_id"]), identifier(page["document_id"])
        require(self.expected_document is None or self.expected_document == doc)
        if self.operation is None:
            self.operation, self.document = op, doc
        require((op, doc) == (self.operation, self.document))
        require(bool(page["next_cursor"]) != bool(page["receipt"]))
        require(isinstance(page["parts"], list) and page["parts"])
        touched = set()
        for part in page["parts"]:
            target = part["target"]
            key = target["kind"], identifier(target["id"])
            require(key[0] in ("issue", "backlog", "scenario", "case"))
            require(self.expected_targets is None or key in self.expected_targets)
            touched.add(key)
            require(len(touched) <= 10)
            meta = part["metadata"]
            if key not in self.items:
                if self.items:
                    self._complete_item()
                self.items[key] = []
            require(next(reversed(self.items)) == key and len(self.items) <= 1000)
            fields = self.items[key]
            if len(fields) == part["field_index"]:
                require(not fields or fields[-1]["last"])
                fields.append({"metadata": meta, "text": "", "last": False})
            require(part["field_index"] == len(fields) - 1)
            field = fields[-1]
            require(not field["last"] and field["metadata"] == meta)
            require(part["byte_start"] == len(field["text"].encode("utf-8")))
            field["text"] += part["text"]
            require(part["byte_end"] == len(field["text"].encode("utf-8")))
            require(type(part["last_fragment"]) is bool)
            field["last"] = part["last_fragment"]
        self.page += 1
        if page["next_cursor"]:
            require(self.page < 200 and self.cursor != page["next_cursor"])
            self.cursor = identifier(page["next_cursor"])
            return {"action": "page", "operation_id": op, "cursor": self.cursor}
        self._complete_item()
        require(self.expected_targets is None or self.expected_targets == set(self.items))
        self.receipt = identifier(page["receipt"])
        return None

    def _complete_item(self):
        key = next(reversed(self.items))
        fields = self.items[key]
        require(fields and fields[-1]["last"])
        names = [f["metadata"]["field"] for f in fields]
        require(len(names) >= 3 and all(n == "pinned" for n in names[:-2]))
        require(names[-2:] == ["latest", "scenario" if key[0] == "scenario" else "target"])
        versions = [f["metadata"]["version"] for f in fields[:-1]]
        require(versions == sorted(versions) and versions[0] < versions[-1])
        require(all(f["metadata"]["sources"] for f in fields[:-2]))

    def finish(self, decision_needed=False):
        require(self.ready() and self.receipt)
        self.result = "decision_needed" if decision_needed else "success"
        return {"action": "finish", "operation_id": self.operation,
                "receipt": self.receipt, "result": self.result}

    def confirm(self, response):
        if not (self.active() and self.receipt and hasattr(self, "result")
                and response == {"operation_id": self.operation, "state": self.result}):
            self.cancel()
            raise Incomplete("impact_unconfirmed")
        self.confirmed = True
        return self.result
