import unittest
from uuid import uuid4
from reference_impact import Review, Incomplete


def uid():
    return str(uuid4())


class ImpactTest(unittest.TestCase):
    def setUp(self):
        user = uid()
        self.review = Review(user, {"connected_user_id": user}, uid(), uid())
        self.target = {"kind": "case", "id": uid()}
        self.op, self.doc = uid(), uid()

    def part(self, i, name, text, start=0, last=True):
        return dict(field_index=i, metadata=dict(field=name, version=i+1, sources=["direct"]),
                    target=self.target, text=text, byte_start=start,
                    byte_end=start+len(text.encode()), last_fragment=last)

    def page(self, n, parts, last=False):
        return dict(page=n, operation_id=self.op, document_id=self.doc, parts=parts,
                    next_cursor=None if last else uid(), receipt=uid() if last else None)

    def test_multibyte_and_completion(self):
        r = self.review
        self.assertEqual(r.accept(self.page(1,[self.part(0,"pinned","이",last=False)]))["action"],"page")
        with self.assertRaises(Incomplete):
            r.finish()
        r.accept(self.page(2,[self.part(0,"pinned","전",3),self.part(1,"latest","현재"),
                              self.part(2,"target","기대 결과")],True))
        self.assertEqual(next(iter(r.items.values()))[0]["text"],"이전")
        self.assertEqual(r.finish(True)["result"],"decision_needed")
        self.assertFalse(r.confirmed)
        r.confirm({"operation_id":self.op,"state":"decision_needed"})
        self.assertTrue(r.confirmed)

    def test_explicit_scope_requires_every_target_and_correct_document(self):
        for fault in ("missing", "extra", "document", "none"):
            user = uid()
            r = Review(user, {"connected_user_id":user}, uid(), uid())
            other = {"kind":"case","id":uid()}
            targets = [self.target, other] if fault == "missing" else [other] if fault == "extra" else [self.target]
            r.start(document=uid() if fault == "document" else self.doc, targets=targets)
            page = self.page(1, [self.part(0,"pinned","A"), self.part(1,"latest","B"),
                                 self.part(2,"target","C")], True)
            if fault == "none":
                r.accept(page)
                self.assertEqual(r.finish()["action"], "finish")
            else:
                with self.assertRaises(Incomplete):
                    r.accept(page)
                self.assertTrue(r.stopped)
                self.assertFalse(r.items)
                self.assertIsNone(r.receipt)

    def test_gap_discards_partial_review(self):
        r = self.review
        r.accept(self.page(1,[self.part(0,"pinned","이",last=False)]))
        with self.assertRaises(Incomplete):
            r.accept(self.page(2,[self.part(0,"pinned","전",4)]))
        self.assertEqual(r.items,{})

    def test_cancel_wins_late_response(self):
        self.review.cancel()
        with self.assertRaises(Incomplete):
            self.review.accept(self.page(1,[self.part(0,"pinned","A")]))
        self.assertFalse(self.review.confirmed)

    def test_wrong_account_and_missing_page(self):
        with self.assertRaises(Incomplete):
            Review(uid(),{"connected_user_id":uid()},uid(),uid())
        with self.assertRaises(Incomplete):
            self.review.accept(self.page(2,[self.part(0,"pinned","A")]))

    def test_rejected_confirmation_discards_proposal(self):
        r = self.review
        r.accept(self.page(1, [self.part(0,"pinned","가"),self.part(1,"latest","나"),
                               self.part(2,"target","다")], True))
        r.finish()
        with self.assertRaises(Incomplete):
            r.confirm({"operation_id":uid(),"state":"success"})
        self.assertFalse(r.confirmed)
        self.assertFalse(r.items)
        self.assertIsNone(r.receipt)

    def test_deadlines_and_scope(self):
        now = [0]
        user = uid()
        r = Review(user, {"connected_user_id":user}, uid(), uid(), clock=lambda:now[0])
        for args in [dict(code="DEMO-test"), dict(document=uid()), dict(code="0"*64,document=uid()),
                     dict(document=uid(), targets=[self.target]*2)]:
            with self.assertRaises(Incomplete):
                r.start(**args)
        start = r.start(document=self.doc,targets=[self.target])
        r.limited()
        now[0] = 59
        self.assertFalse(r.ready())
        now[0] = 60
        self.assertEqual(start,r.start(document=self.doc,targets=[self.target]))
        now[0] = 600
        with self.assertRaises(Incomplete):
            r.start(document=self.doc,targets=[self.target])

    def test_index_interval_and_concurrent_join(self):
        from reference_impact import IndexChecks
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        now = [0]
        checks = IndexChecks(lambda:now[0])
        key = (uid(),uid(),uid(),"scope")
        self.assertEqual(checks.check(*key,lambda:1),1)
        now[0] = 3599
        self.assertIsNone(checks.check(*key,self.fail))
        self.assertEqual(checks.check(*key,lambda:2, explicit=True),2)
        now[0] += 3600
        started, joined = Event(), Event()
        def fetch():
            started.set()
            self.assertTrue(joined.wait(5))
            return 3
        with ThreadPoolExecutor(2) as workers:
            pending = workers.submit(checks.check,*key,fetch)
            self.assertTrue(started.wait(5))
            future = checks.pending[key]
            original = future.result
            def joining():
                joined.set()
                return original()
            future.result = joining
            self.assertEqual(checks.check(*key,self.fail,explicit=True),3)
            self.assertEqual(pending.result(),3)
        self.assertEqual(checks.check(*key[:3],"other",lambda:4),4)

    def test_rate_limit_shared_with_explicit_lookup(self):
        from reference_impact import ConnectionLimit, IndexChecks
        now = [0]
        clock = lambda: now[0]
        limit = ConnectionLimit(clock)
        checks = IndexChecks(clock, limit=limit)
        user, project = uid(), uid()
        key = user, project, uid(), "scope"
        review = Review(user, {"connected_user_id":user}, project, uid(), clock=clock, limit=limit)
        review.limited()
        now[0] = 59
        with self.assertRaisesRegex(Incomplete, "rate_limited"):
            checks.check(*key, self.fail, explicit=True)
        now[0] = 60
        class Busy(Exception):
            status = 429
        def fail():
            raise Busy()
        with self.assertRaises(Busy):
            checks.check(*key, fail, explicit=True)
        self.assertFalse(review.ready())
        now[0] = 120
        self.assertTrue(review.ready())
        self.assertEqual(checks.check(*key, lambda: 7, explicit=True), 7)

    def test_inflight_response_survives_limit(self):
        r = self.review
        r.limited()
        r.accept(self.page(1,[self.part(0,"pinned","이전"), self.part(1,"latest","최신"),
                              self.part(2,"target","변경")],True))
        self.assertFalse(r.ready())
        self.assertIsNotNone(r.receipt)
        self.assertFalse(r.stopped)
