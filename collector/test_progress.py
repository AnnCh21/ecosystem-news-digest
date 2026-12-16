import json
import unittest
from unittest.mock import Mock, patch
from contextlib import redirect_stdout
from io import StringIO

import edition as ed


class Progress(unittest.TestCase):
    day = "2026-12-16"

    def setUp(self):
        self.editor = Mock()
        self.editor.rules.version = "rules-1"
        self.editor.rules.event_types.return_value = ["Запуск"]
        self.editor.ask.side_effect = self.answer
        self.base = dict(country="Россия", companies="Банк", category="Платежи", source_type="СМИ",
                         relevant=False, priority=None, event_type="", is_original=False,
                         needs_check=False, check_analogs=False, relevance_reason="Старые условия")
        self.progress, self.final, self.deferred = {}, {}, {}
        self.calls = []
        self.count = 3
        self.fail_at = None
        self.mutate = lambda stage, r: None
        for name, fn in [("worker", self.worker), ("registry", self.registry), ("read_evidence", lambda url:"Текст"),
                         ("review_date", lambda day: day)]:
            mock = patch.object(ed, name, side_effect=fn)
            mock.start()
            self.addCleanup(mock.stop)
        self.output = StringIO()
        env = patch.dict(ed.os.environ, GITHUB_STEP_SUMMARY="")
        env.start()
        self.addCleanup(env.stop)

    def registry(self, queue, day):
        if queue != "pending":
            return []
        return [dict(news_id=k, title=k, source_url="https://example.org/"+k, summary="Исходное",
                     **self.progress.get(k, {})) for k in map(str, range(self.count)) if k not in self.final]

    def worker(self, action, **kw):
        if action == "checkpoint":
            for r in kw["rows"]:
                self.progress[r["news_id"]] = dict(fingerprint=r["fingerprint"], checked_summary=r["summary"],
                    decision_json=json.dumps(r["decision"]) if "decision" in r else None)
            return {"changed":len(kw["rows"])}
        if action == "decision":
            self.final[kw["row"]["news_id"]] = kw["row"]
        elif action == "recheck":
            self.deferred[kw["news_id"]] = kw["reason"]
        else:
            self.fail(action)
        return {"changed":1}

    def answer(self, stage, task, data, **opts):
        rows = data if isinstance(data, list) else data["requested"]
        ids = [r["news_id"] for r in rows]
        self.calls.append((stage, ids))
        if stage == "news-qualification" and self.fail_at in ids:
            raise SystemExit("API unavailable")
        output = []
        for key in ids:
            item = dict(news_id=key,summary="Проверено") if stage == "news-search" else dict(self.base, news_id=key)
            if opts.get("search"):
                item["summary"] = "Уточнено"
            self.mutate(stage, item)
            output.append(item)
        return {"rows":output}

    def run_review(self):
        with redirect_stdout(self.output):
            ed.review(self.editor, self.day)

    def test_malformed_candidate_does_not_stop_neighbors(self):
        for field in (*ed.DECISION_FIELDS, "summary", "news_id", "wrong_type"):
            with self.subTest(field=field):
                self.final.clear()
                self.progress.clear()
                self.deferred.clear()
                def malformed(stage, r):
                    if r["news_id"] == "n2":
                        if field == "wrong_type":
                            r["relevant"] = "false"
                        else:
                            r.pop(field, None)
                self.mutate = malformed
                self.run_review()
                self.assertEqual(set(self.final), {"0", "2"})
                self.assertEqual(set(self.deferred), {"1"})

    def test_retry_only_invalid_candidate(self):
        def omit_once(stage, r):
            if r["news_id"]=="n2" and "relevant" in r:
                del r["relevant"]
                self.mutate = lambda stage, r: None
        self.mutate = omit_once
        self.run_review()
        self.assertEqual(self.calls[-1],("news-qualification", ["n2"]))
        self.assertEqual(len(self.final),3)
        self.assertFalse(self.deferred)

    def test_incomplete_web_retry_is_quarantined(self):
        def uncertain(stage, r):
            if stage == "news-qualification" and r["news_id"] == "n2":
                r.update(needs_check=True,relevant=None)
        self.mutate = uncertain
        self.run_review()
        self.assertEqual(set(self.final), {"0","2"})
        self.assertIn("повторной",self.deferred["1"])
        self.assertEqual(len(self.calls),4)

    def test_resume_388_after_interruption_before_last_four(self):
        self.count = 388
        self.fail_at = "n385"
        with self.assertRaises(SystemExit):
            self.run_review()
        self.assertEqual(len(self.progress),388)
        self.assertEqual(sum(bool(p["decision_json"]) for p in self.progress.values()),384)
        self.assertFalse(self.final)
        self.calls.clear()
        self.fail_at = None
        self.run_review()
        self.assertEqual(self.calls,[("news-qualification", ["n385","n386","n387","n388"])])
        self.assertEqual(len(self.final),388)

    def test_changed_rules_invalidate_cache(self):
        self.fail_at = "n1"
        with self.assertRaises(SystemExit):
            self.run_review()
        self.editor.rules.version = "rules-2"
        self.fail_at = None
        self.calls.clear()
        self.run_review()
        self.assertEqual(self.calls[0][0],"news-search")
