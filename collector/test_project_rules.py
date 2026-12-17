from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import collect
import edition
from project_rules import ProjectRules, STAGES


class RulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = ProjectRules()

    def test_review_batch_retries_then_checks_each_candidate_with_same_context(self):
        rows = [{"news_id": "n1"}, {"news_id": "n2"}]
        for answers, sizes in [
            ([{"rows": rows[::-1]}], [2]),
            ([{"rows": [rows[0]]}, {"rows": rows}], [2, 1]),
            ([{"rows": [rows[0], rows[0]]}, {"rows": [{"news_id": "unknown"}]},
              {"rows": rows[:1]}, {"rows": rows[1:]}], [2, 2, 1, 1]),
        ]:
            editor = Mock()
            editor.ask.side_effect = answers
            result = edition.review_batch(editor, "news-qualification", "сверка", "Проверь.", rows,
                                          field="requested", window=rows)
            self.assertEqual(result, {row["news_id"]: row for row in rows})
            payloads = [c.args[2] for c in editor.ask.call_args_list]
            self.assertEqual([len(p["requested"]) for p in payloads], sizes)
            self.assertTrue(all(p["window"] == rows for p in payloads))

    def test_review_batch_blocks_permanently_invalid_response(self):
        editor = Mock()
        editor.ask.return_value = {"rows": [{"news_id": "n9"}]}
        with self.assertRaisesRegex(ValueError, "n1"):
            edition.review_batch(editor, "news-search", "описания", "", [{"news_id":"n1"}, {"news_id":"n2"}])
        self.assertEqual(editor.ask.call_count, 3)

    def test_card_retries_only_after_explicit_rejection_or_saved_message(self):
        for body, delay in [("Telegram отклонил отправку: sendMessage: Too Many Requests: retry after 9", 10),
                            ("Карточка n1 записана в журнал. Проверьте сообщение 10 и повторите запуск для установки кнопок.", 20),
                            ("Telegram не подтвердил результат для n1.", None)]:
            failure = HTTPError("https://example.org", 502, "", {}, BytesIO(body.encode()))
            with patch.object(edition, "worker", side_effect=[failure, {}]) as worker, patch.object(edition.time, "sleep") as sleep:
                if delay is None:
                    with self.assertRaises(HTTPError):
                        edition.send_review_card("2026-12-14", "n1", "Тема")
                    worker.assert_called_once()
                    sleep.assert_not_called()
                else:
                    edition.send_review_card("2026-12-14", "n1", "Тема")
                    self.assertEqual(worker.call_args_list, [call("card", day="2026-12-14", news_id="n1", headline="Тема")] * 2)
                    sleep.assert_called_once_with(delay)

    def test_resume_qualification_resolves_model_ids_before_d1_writes(self):
        rows = [dict(news_id="original-" + str(i), source_url="url", title="T", companies="C") for i in range(2)]
        def answers(stage, prompt, data, **kwargs):
            if isinstance(data, list):
                return {"rows": [dict(news_id=r["news_id"], summary=r["news_id"]) for r in data]}
            if "focus" in data:
                return {"rows": [dict(news_id=r["news_id"], basis="other_focus", reason="Планы развития сервиса")
                                 for r in data["focus"]]}
            if "pairs" in data:
                return {"rows": [dict(news_id=r["news_id"], result="different", reason="Разные события")
                                 for r in data["pairs"]]}
            if "requested" in data:
                return {"rows": [dict(news_id=r["news_id"], companies="C", source_type="СМИ", relevant=True,
                                      category="банк", is_original=False, priority=2, country="Россия", needs_check=False, check_analogs=False,
                                      event_type="Стратегия, планы и анонсы", relevance_reason="Планы развития сервиса")
                                 for r in data["requested"]]}
            if "mentions" in data:
                return {"singles": [], "groups": [{"main": "n2", "others": ["n1"], "reason": "Первоисточник"}]}
            self.assertEqual(data["candidates"][0]["other_titles"], ["T"])
            return {"rows": [dict(news_id="n2", archive_id=data["archive"][0]["news_id"])]}
        with patch.object(sys, "argv", ["edition", "qualify", "--pending-date", "2026-12-14"]), \
                patch.object(edition.Editor, "ask", side_effect=answers), \
                patch.object(edition, "registry", side_effect=[rows, [{"news_id":"archive-id"}], []]) as registry, \
                patch.object(edition, "evidence", return_value="text"), \
                patch.object(edition, "review_date", return_value="2026-12-14"), patch.object(edition, "worker") as worker:
            worker.side_effect = lambda action, **kw: {"changed": len(kw.get("rows", [1]))}
            edition.main()
        self.assertEqual(registry.call_args_list[0], call("pending", "2026-12-14"))
        written = [c.kwargs["row"] for c in worker.call_args_list if c.args == ("decision",)]
        self.assertEqual([(r["news_id"], r["main_id"], r["summary"]) for r in written],
                         [("original-0", "archive-id", "n1"), ("original-1", "archive-id", "n2")])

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
                self.assertEqual(req["text"]["format"]["type"], "json_object")
                self.assertEqual(req["input"][0]["role"], "user")
                instruction, payload = req["input"][0]["content"]
                self.assertIn("JSON", instruction["text"])
                self.assertEqual(json.loads(payload["text"]), {"news_id":"123"})

    def test_web_search_omits_json_mode_and_reads_visited_sources(self):
        url = "https://example.org/news"
        reply = {"status": "completed", "output": [
            {"type": "web_search_call", "status": "completed", "action": {"sources": [{"url": url}]}},
            {"type": "message", "content": [{"type": "output_text", "text": '{"publications":[]}'}]},
        ]}
        with patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY="test", NEWS_AI_MODEL="test"), \
                patch.object(edition, "post_json", return_value=reply) as api:
            result = edition.Editor(self.rules).ask("news-search", "", {}, search=True)
        request = api.call_args.args[2]
        self.assertNotIn("text", request)
        self.assertIn("JSON", request["input"][0]["content"][0]["text"])
        self.assertEqual(request["tools"], [{"type": "web_search"}])
        self.assertEqual(request["tool_choice"], "required")
        self.assertIn("web_search_call.action.sources", request["include"])
        self.assertEqual(result, {"publications": [], "visited": {url}})

    def test_editorial_request_keeps_json_instruction_with_media(self):
        image = {"type": "input_image", "image_url": "https://example.org/image.png"}
        reply = {"status": "completed", "output": [{"content": [{"type": "output_text", "text": "{}"}]}]}
        with patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY="test", NEWS_AI_MODEL="test"), \
                patch.object(edition, "post_json", return_value=reply) as api:
            edition.Editor(self.rules).ask("news-qualification", "", {"title":"Новость"}, media=[image])
        request = api.call_args.args[2]
        instruction, payload, attachment = request["input"][0]["content"]
        self.assertIn("JSON", instruction["text"])
        self.assertEqual(json.loads(payload["text"]), {"title":"Новость"})
        self.assertEqual(attachment, image)
        self.assertEqual(request["text"]["format"]["type"], "json_object")

    def test_no_credit_configuration_makes_no_model_requests(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(edition, "post_json") as api:
            with self.assertRaises(SystemExit):
                edition.Editor(self.rules).ask("news-search","",{})
            api.assert_not_called()

    def test_openai_http_error_logs_reason_and_preserves_search_fallback(self):
        key = "fixture-private-key"
        payload = {"error": {"code": "invalid_value", "param": "tools[0].type",
                             "message": "Unsupported tool\n" + key, "type": "invalid_request_error"},
                   "input": "private request data"}
        failure = HTTPError("https://api.openai.com", 400, "Bad Request", {"x-request-id": "req-example"},
                            BytesIO(json.dumps(payload).encode()))
        output = StringIO()
        with patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY=key, NEWS_AI_MODEL="test"), \
                patch.object(edition, "post_json", side_effect=failure), redirect_stdout(output):
            with self.assertRaises(edition.SearchExpansionError):
                edition.Editor(self.rules).ask("news-search", "", {}, search=True)
        record = json.loads(output.getvalue().removeprefix("OpenAI API: "))
        self.assertEqual(record, {"stage":"news-search", "operation":"дополнительный веб-поиск перед квалификацией",
                                  "status":400, "request_id":"req-example", "code":"invalid_value",
                                  "type":"invalid_request_error", "param":"tools[0].type",
                                  "message":"Unsupported tool [redacted]"})

    def test_failed_response_and_non_json_error_preserve_fatal_result(self):
        errors = [
            ({"status":"failed", "error":{"code":"server_error", "message":"Temporary overload"}},
             {"status":"failed", "code":"server_error", "message":"Temporary overload"}),
            (HTTPError("https://api.openai.com", 502, "Bad Gateway", {}, BytesIO(b"<html>private</html>")),
             {"status":502}),
        ]
        for response, expected in errors:
            output = StringIO()
            with self.subTest(expected=expected), redirect_stdout(output), \
                    patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY="fixture", NEWS_AI_MODEL="test"), \
                    patch.object(edition, "post_json", side_effect=[response]):
                with self.assertRaises(SystemExit):
                    edition.Editor(self.rules).ask("news-qualification", "", {}, operation="сверка с архивом")
            record = json.loads(output.getvalue().removeprefix("OpenAI API: "))
            self.assertEqual(record, dict(expected, stage="news-qualification", operation="сверка с архивом"))

    def run_review_stages(self, directory, stages):
        snapshot = Path(directory) / "candidates.json"
        snapshot.write_text(json.dumps(dict(window_end="2026-12-12T09:42:00+00:00", items=[],
                                            rules_sha256=self.rules.version)), encoding="utf-8")
        for stage in stages:
            args = ["edition", stage, "--anchor", "2026-12-12T12:00:00+00:00", "--file", str(snapshot)]
            with patch.object(sys, "argv", args):
                edition.main()

    def test_search_request_failure_still_reads_d1_for_qualification(self):
        for stages in (["expand", "qualify"], ["review"]):
            for failure in (HTTPError("https://api.openai.com", 400, "Bad request", {}, None),
                            {"status":"completed","output":[]},
                            {"status":"incomplete"}):
                with self.subTest(stages=stages, failure=failure), TemporaryDirectory() as directory:
                    summary = Path(directory) / "summary"
                    with patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY="test",
                                    NEWS_AI_MODEL="test", GITHUB_STEP_SUMMARY=str(summary)), \
                            patch.object(edition, "post_json", side_effect=[failure]), \
                            patch.object(edition, "worker", return_value={"rows":[], "progress_version":1}) as worker:
                        self.run_review_stages(directory, stages)
                    self.assertIn(call("queue", queue="pending", day="2026-12-12", after=""), worker.call_args_list)
                    self.assertIn("Дополнительный веб-поиск за 2026-12-12 не завершён",
                                  summary.read_text(encoding="utf-8"))

    def test_openai_outage_stops_before_qualification(self):
        for failure in (HTTPError("https://api.openai.com", 429, "Rate limit", {}, None),
                        HTTPError("https://api.openai.com", 503, "Unavailable", {}, None), TimeoutError()):
            with self.subTest(failure=failure), TemporaryDirectory() as directory, \
                    patch.dict(os.environ, NEWS_AI_CREDITS_ONLY="true", OPENAI_API_KEY="test", NEWS_AI_MODEL="test"), \
                    patch.object(edition, "post_json", side_effect=failure), patch.object(edition, "worker") as worker:
                with self.assertRaisesRegex(SystemExit, "OpenAI"):
                    self.run_review_stages(directory, ["review"])
                worker.assert_not_called()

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

    def test_search_window_changes_at_1242_moscow(self):
        cutoff = collect.datetime(2020, 1, 10, 9, 42, tzinfo=collect.UTC)
        day = collect.timedelta(days=1)
        self.assertEqual(collect.window(anchor=cutoff - collect.timedelta(seconds=1)),
                         (cutoff - 2 * day, cutoff - day))
        self.assertEqual(collect.window(anchor=cutoff), (cutoff - day, cutoff))
        self.assertEqual(collect.window(cutoff.date(), cutoff + day), (cutoff - day, cutoff))

    def test_final_schedule_for_prepared_and_replayed_editions(self):
        day = "2020-01-10"
        post = {"ids": ["n1"]}
        for stamp, wait, cached in [("16:30:00", 540, False), ("16:38:59", 1, True),
                                    ("16:39:00", 0, False), ("17:00:00", 0, True)]:
            now = edition.datetime.fromisoformat(day + "T" + stamp + "+03:00")
            with self.subTest(stamp=stamp), patch.object(edition, "datetime", wraps=edition.datetime) as clock, \
                    patch.object(edition, "prepare_plan", return_value=[post]) as prepare, \
                    patch.object(edition, "worker", side_effect=[
                        {}, {"posts": [post] if cached else None}, {"message_id": 77}, {"rows": []}
                    ]) as worker, \
                    patch.object(edition.time, "sleep") as sleep:
                clock.now.return_value = now
                edition.finalize(None, day)
                self.assertEqual(prepare.call_count, int(not cached))
                self.assertEqual(sleep.call_args_list, [call(wait)] if wait else [])
                self.assertEqual(worker.call_args_list, [call("close", day=day), call("plan", day=day),
                                                        call("publish", day=day, **post),
                                                        call("queue", queue="final", day=day, after="")])

    def test_unconfirmed_delivery_fails_without_posting_a_summary(self):
        day = "2020-01-10"
        post = {"ids": ["n1"]}
        replies = [{}, {"posts": [post]}, {"message_id": 77}, {"rows": [{"news_id": "n1"}]}]
        with patch.object(edition, "worker", side_effect=replies) as worker:
            with self.assertRaisesRegex(ValueError, "не все новости"):
                edition.finalize(None, day)
        self.assertEqual([c.args[0] for c in worker.call_args_list], ["close", "plan", "publish", "queue"])

    def test_one_off_manual_release(self):
        day = "2026-12-16"
        with patch.object(edition, "worker") as worker:
            edition.finalize(None, day)
            worker.assert_not_called()
            with self.assertRaises(ValueError):
                edition.finalize(None, "2026-12-17", manual_close=True)
            worker.assert_not_called()
            worker.side_effect = [{"manual_closed":True},{"posts":None},{"rows":[]}]
            with patch.object(edition, "datetime", wraps=edition.datetime) as clock:
                clock.now.return_value = edition.datetime.fromisoformat("2026-12-16T19:00:00+03:00")
                edition.finalize(None, day, manual_close=True)
            self.assertEqual(worker.call_args_list[0], call("manual-close",day=day,confirm=day))

    def test_empty_final_edition_skips_telegram_summary(self):
        day = "2026-12-12"
        with patch.object(edition, "worker", side_effect=[{}, {"posts": None}, {"rows": []}]) as worker:
            edition.finalize(None, day)
        self.assertEqual(worker.call_args_list, [
            call("close", day=day), call("plan", day=day),
            call("queue", queue="final", day=day, after=""),
        ])

    def test_carrier_child_filter_moves_only_the_matching_story(self):
        health, telecom = "Здоровье и красота", "Телеком-операторы и MVNO"
        topics = {telecom: 10, health: 14}
        def story(key, headline, body="Описание"):
            return dict(news_id=key, headline=headline, body=body)
        child = story("child", "МТС запустила опцию автонастройки доступа к сайтам по возрасту",
                      "Фильтр настраивает доступ в зависимости от возраста ребёнка.")
        doctor = story("doctor", "МТС открыла запись к педиатру", "Для детей разного возраста.")
        sim = story("sim", "Оператор добавил eSIM")
        rows = {s["news_id"]: {"short_url": "https://clck.ru/example"} for s in [child, doctor, sim]}
        posts = [{"sections": [{"topic": health, "stories": [child, doctor]},
                               {"topic": telecom, "stories": [sim]}]}]
        self.assertEqual(edition.publication_groups(posts, topics, rows, False),
                         [[{"topic": telecom, "stories": [child, sim]}, {"topic": health, "stories": [doctor]}]])
        feature = [{"sections": [{"topic": health, "stories": [child]}]}]
        self.assertEqual(edition.publication_groups(feature, topics, {"child": rows["child"]}, True),
                         [[{"topic": telecom, "stories": [child]}]])
        self.assertEqual(edition.publication_topic("Обзоры и исследования", child, rows["child"]),
                         "Обзоры и исследования")

    def test_rating_routes_and_reference_weights(self):
        editor = edition.Editor(self.rules)
        stages = []
        def generate(stage, task, payload, **options):
            stages.append(stage)
            rows = payload["sources"] if isinstance(payload,dict) else payload
            ids = [r["news_id"] for r in rows]
            return {"posts":[{"sections":[{"topic":"Телеком-операторы и MVNO","stories":[
                {"news_id":key,"headline":"Заголовок","body":"Описание","people":[],"priority":4,"attachments":[]} for key in ids]}]}]}
        data = [dict(news_id=str(i),rating=rating,priority=4,short_url="https://clck.ru/example",materials=[])
                for i,rating in enumerate(["Интересно","Очень интересно","Неинтересно"])]
        with patch.object(editor,"ask",side_effect=generate):
            posts = edition.prepare_publications(editor,data)
        self.assertEqual(stages,["news-feature-post"]*2+["news-digest"]*2)
        self.assertEqual([(p["ids"],p["weight"]) for p in posts],[(["1"],1),(["0"],1)])
