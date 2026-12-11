import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import collect
import edition
from project_rules import ProjectRules, STAGES


class RulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = ProjectRules()

    def test_each_model_request_gets_current_prompt_skill_and_linked_references(self):
        reply = {"status":"completed","output":[{"content":[{"type":"output_text","text":"{}"}]}]}
        with patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true",OPENAI_API_KEY="test",NEWS_AI_MODEL="test"), \
                patch.object(edition, "post_json", return_value=reply) as api:
            for stage in STAGES:
                edition.Editor(self.rules).ask(stage, "Задание", {"news_id":"123"})
                req = api.call_args.args[2]
                self.assertIn("output/agents.md", req["instructions"])
                self.assertIn(self.rules.documents[self.rules.skills[stage]], req["instructions"])
                for ref in self.rules.references[stage]:
                    self.assertIn(ref.name, req["instructions"])
                self.assertEqual(json.loads(req["input"]), {"news_id":"123"})

    def test_no_credit_configuration_makes_no_model_requests(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(edition, "post_json") as api:
            with self.assertRaises(SystemExit):
                edition.Editor(self.rules).ask("news-search","",{})
            api.assert_not_called()

    def test_search_uses_knowledge_catalogues_and_preserves_archive_routes(self):
        cfg = self.rules.search_config(json.loads(collect.CONFIG.read_text(encoding="utf-8")))
        self.assertIn("Сбер",cfg["companies"])
        self.assertTrue(any(s.get("press_api") for s in cfg["sources"]))
        self.assertTrue(any(s.get("publisher_reference") for s in cfg["sources"]))
        self.assertTrue(any("смарт-часы + оплата" in terms for terms in cfg["topics"].values()))
        cfg["topics"] = {"test":["(NFC или BLE) + оплата"]}
        patterns = collect.matchers(cfg)
        self.assertEqual(collect.classify("Банк запустил оплату через BLE","",patterns)[0],["test"])
        self.assertEqual(collect.classify("Банк запустил оплату","",patterns)[0],[])
        source = dict(name="Тест", group="ru", url="https://example.org/", required_sections=[])
        with TemporaryDirectory() as directory, patch.object(collect, "scan",return_value=([],"проверен","",collect.Coverage())), \
                patch.object(ProjectRules, "search_config",return_value=dict(cfg,sources=[source])):
            path = Path(directory)/"candidates.json"
            collect.collect(collect.date(2020,1,1),None,path,None)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["rules_sha256"], self.rules.version)

    def test_empty_final_edition_skips_telegram_summary(self):
        day = "2026-12-12"
        with patch.object(edition, "worker", side_effect=[{}, {"posts": None}, {"rows": []}]) as worker:
            edition.finalize(None, day)
        self.assertEqual(worker.call_args_list, [
            call("close", day=day), call("plan", day=day),
            call("queue", queue="final", day=day, after=""),
        ])

    def test_rating_routes_and_reference_weights(self):
        editor = edition.Editor(self.rules)
        stages = []
        def generate(stage, task, payload, **options):
            stages.append(stage)
            rows = payload["sources"] if isinstance(payload,dict) else payload
            ids = [r["news_id"] for r in rows]
            return {"posts":[{"sections":[{"topic":"Телеком-операторы и MVNO","stories":[
                {"news_id":key,"headline":"Заголовок","body":"Описание","priority":4,"attachments":[]} for key in ids]}]}]}
        data = [dict(news_id=str(i),rating=rating,short_url="https://clck.ru/example",materials=[])
                for i,rating in enumerate(["Интересно","Очень интересно","Неинтересно"])]
        with patch.object(editor,"ask",side_effect=generate):
            posts = edition.prepare_publications(editor,data)
        self.assertEqual(stages,["news-feature-post"]*2+["news-digest"]*2)
        self.assertEqual([(p["ids"],p["weight"]) for p in posts],[(["1"],1),(["0"],1)])
