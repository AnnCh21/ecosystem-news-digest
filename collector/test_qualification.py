import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import collect
import edition
import primary_review
from project_rules import ProjectRules, ROOT


class Qualification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = ProjectRules()

    def test_migrate_preserves_delivery_and_nulls(self):
        schema = (ROOT / "telegram/schema.sql").read_text("utf8")
        legacy = "\n".join(s for s in schema.splitlines() if not s.strip().startswith(("priority ", "relevance_reason ")))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(legacy.split("CREATE VIEW",1)[0])
        db.executescript("""
            INSERT INTO news(news_id,search_date,source_url,title,summary,rating)
              VALUES ('a','14.12.26','https://example.org/a','title','summary','Интересно'),
                     ('b','14.12.26','https://example.org/b','title','summary',NULL);
            INSERT INTO delivery_log VALUES ('a',77,99);
        """)
        db.executescript((ROOT / "telegram/migrations/001_qualification.sql").read_text("utf8"))
        db.executescript((ROOT / "collector/primary_review.sql").read_text("utf8"))
        self.assertEqual(db.execute("SELECT rating,priority,relevance_reason,review_message_id,final_message_id "
                                    "FROM news JOIN delivery_log USING(news_id)").fetchone(),
                         ("Интересно", None, None, 77, 99))
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE news SET priority=1.5")
        row = dict(news_id="b", source_url="https://example.org/b", country="Россия", companies="Банк",
                   category="Карта", event_type=self.rules.event_types()[0], source_type="СМИ",
                   relevance_check="Требуется проверка", relevance_reason="Нужен источник")
        for status in ("Требуется проверка", "🔴"):
            self.assertEqual(db.execute("SELECT news_id FROM qualification_queue").fetchall(), [("b",)])
            row["relevance_check"] = status
            update, verify = primary_review.render("14.12.26", [row])
            db.execute(update)
            self.assertEqual(db.execute(verify).fetchone(), ("b", "verified"))
        self.assertEqual(db.execute("SELECT * FROM qualification_queue").fetchall(), [])

    def test_stop_word_is_not_a_veto(self):
        patterns = collect.matchers(dict(topics={"Лояльность":["реферальная программа"]},companies=[]))
        self.assertTrue(collect.classify("Банк запустил реферальную программу", "Промокод даёт бонус обоим", patterns)[0])

    def test_examples_reach_qualification(self):
        cfg = self.rules.search_config(json.loads(collect.CONFIG.read_text("utf-8-sig")))
        self.assertIn("ВТБ", cfg["largest_companies"])
        self.assertIn("Amazon", cfg["companies"])
        self.assertNotIn("Amazon", cfg["largest_companies"])
        for stage in ("news-search", "news-qualification"):
            self.assertIn("Ограничения и стоп-слова мониторинга.md", self.rules.instructions(stage))
        patterns = collect.matchers(cfg)
        for title in ("GhostID представил технологию проверки наличия автомобиля у дилера со смартфона за две минуты",
                      "GhostID проверяет наличие автомобиля у дилера со смартфона",
                      "В ChatGPT тестируют телефонные звонки – Dots звонит в компании от имени пользователя",
                      "ЦБ прогнозирует структурный дефицит ликвидности банковского сектора",
                      "ВТБ запустил дополнительный кешбэк на выходные",
                      "Банк представил карту с новым дизайном",
                      "Банк запустил кобрендовую карту с новым партнёром"):
            with self.subTest(title=title):
                self.assertTrue(collect.classify(title, "", patterns)[0])

    def test_analogs_and_retry(self):
        editor = edition.Editor(self.rules)
        facts = [dict(news_id="n1",source_url="https://example.org",source_text="Тест Dots")]
        item = dict(news_id="n1",relevance_reason="Проверить исходящие звонки",is_original=False,
                    relevant=None,check_analogs=True,needs_check=False,country="США",source_type="СМИ",
                    companies="OpenAI", category="ИИ", priority=None, event_type="")
        url = "https://example.org/test"
        result = dict(item, check_analogs=False, relevant=True, priority=2, evidence_url=url,
                      event_type=self.rules.event_types()[6], summary="Тест звонков Dots")
        for visited, expected in [({url},True),(set(),False)]:
            editor.ask = Mock(side_effect=[{"rows":[item]}, {"rows":[dict(result)],"visited":visited}])
            with patch.object(edition,"worker",return_value={"changed":1}) as worker, \
                    patch.object(edition,"evidence",return_value="Текст"):
                saved = edition.qualify(editor,facts,{"n1":"original"},{"n1":{}}, "2026-12-14")["n1"]
                self.assertEqual(worker.call_args.kwargs["news_id"],"original")
                self.assertTrue(editor.ask.call_args.kwargs["search"])
                self.assertEqual(saved["relevant"], expected)
                if expected:
                    self.assertIn(url,saved["relevance_reason"])

    def prepare(self, priorities, feature=False, body="Условия"):
        editor = edition.Editor(self.rules)
        names = ["Новые фичи и запуски","Анонсы и итоги конкурентов","Обзоры и исследования",
                 "Коллаборации и партнерства","Новости регулятора","ИИ-новости"]
        rows = [dict(news_id=str(i), priority=p, short_url="https://clck.ru/test"+str(i), materials=[],
                     rating="Очень интересно" if feature else "Интересно") for i,p in enumerate(priorities)]
        def generate(stage, task, data, **kwargs):
            selected = data["sources"] if isinstance(data,dict) else data
            return {"posts":[{"sections":[{"topic":names[int(r["news_id"])],"stories":[
                dict(news_id=r["news_id"], headline="Тест", body=body, people=[], priority=4, attachments=[])]}
                for r in reversed(selected)]}]}
        editor.ask = generate
        return edition.prepare_publications(editor, list(reversed(rows)))

    def test_saved_priority_and_stable_feature_order(self):
        posts = self.prepare([2,1,1],True)
        self.assertEqual([p["ids"] for p in posts],[["1"],["2"],["0"]])
        with self.assertRaises(ValueError):
            self.prepare([None])

    def test_digest_tie_and_balance(self):
        posts = self.prepare([2,2,4,1,3,4])
        self.assertEqual([p["weight"] for p in posts],[7,7])
        self.assertEqual([p["ids"] for p in posts],[["3","4","5"],["0","1","2"]])
        self.assertEqual(sorted(len(p["ids"]) for p in self.prepare([3]*5)),[2,3])
        self.assertEqual(self.prepare([4])[0]["weight"],1)
        with self.assertRaises(ValueError):
            self.prepare([1],body="😀"*2050)
