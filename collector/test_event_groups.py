import os
import random
import unittest
from unittest.mock import Mock, patch

import edition
from project_rules import ProjectRules


# Редакторские примеры за 14 декабря. Варианты пересказов и контрольные
# события ниже составлены для теста, а не выгружены из D1.
STORIES = [
    ("Минцифры может получить право устанавливать лимиты на международный трафик мобильных операторов",
     "Абонентам предложили ограничить зарубежный мобильный трафик до 50 ГБ",
     "Обсуждается одно предложение о полномочиях Минцифры и пороге 50 ГБ."),
    ("Якутия и Knomary создадут единую цифровую образовательную платформу",
     "В Якутии появится общая платформа обучения от Knomary", "Якутия и Knomary договорились о создании платформы."),
    ("МТС запустила LTE в центре Прогресса", "В центре посёлка Прогресс появился 4G от МТС",
     "МТС включила LTE в центральной части посёлка Прогресс."),
    ("HRlink расширяет применение ИИ в платформе управления опытом сотрудника",
     "В платформе HRlink для управления опытом сотрудников стало больше ИИ-функций",
     "HRlink объявила о расширении функций ИИ в своей платформе."),
    ("«Яндекс» создал ИИ-инструмент для развития и восстановления речи",
     "Восстанавливать речь поможет новая разработка «Яндекса»", "Яндекс представил ИИ-инструмент для работы с речью."),
    ("Нацмессенджер «Макс» втихую вернули на iPhone против воли Apple",
     "У владельцев iPhone вновь появилась возможность установить мессенджер «Макс»",
     "На iPhone снова доступна установка Макса."),
    ("Центр ИИ МГУ и компания «Сапран» заключили индустриальное партнёрство",
     "«Сапран» стал индустриальным партнёром Центра ИИ МГУ", "Стороны заключили соглашение о партнёрстве."),
    ("Операторы «большой четверки» договорились с Samsung о поддержке сетей 5G",
     "Samsung открыл абонентам «ВымпелКома» поддержку 5G на новых моделях Galaxy S, A и F",
     "Объявлена поддержка 5G на смартфонах Galaxy в сетях четырёх операторов, включая ВымпелКом."),
    ("Американский платежный сервис собрал деньги с покупателей ПО «Касперского» и закрылся",
     "Покупатели ПО «Касперского» заплатили через сервис в США перед его закрытием",
     "Платёжный посредник прекратил работу после сбора денег у покупателей ПО Касперского."),
    ("Astra Cloud и MIND Software автоматизируют миграцию ИТ-систем в облако",
     "MIND Software поможет автоматизировать перенос ИТ-систем в Astra Cloud",
     "Компании договорились автоматизировать миграцию в Astra Cloud."),
    ("Южноуральский бизнес в полтора раза чаще внедряет ИИ-инструменты в деловое общение",
     "На Южном Урале внедрение ИИ для бизнес-коммуникаций выросло в 1,5 раза",
     "Опубликованы результаты исследования внедрения ИИ в деловое общение на Южном Урале."),
    ("R-Vision выпустил R-Vision SOAR на платформе EVO", "SOAR от R-Vision вышел на EVO",
     "R-Vision объявил о выпуске решения SOAR на EVO."),
    ("ЦБ предложили повременить с повышением требований по капиталу",
     "ЦБ предложили пересмотреть курс на повышение капитала банков с базовой лицензией",
     "Предложение к Банку России касается капитала банков с базовой лицензией."),
    ("ВТБ заявил о масштабной ИИ-трансформации банка", "ВТБ планирует масштабную ИИ-трансформацию банка",
     "ВТБ сообщил о плане трансформации с применением ИИ."),
    ("Merlion и Bercut объединят усилия для цифровой трансформации российского бизнеса",
     "Bercut договорилась с Merlion о сотрудничестве в цифровизации бизнеса",
     "Merlion и Bercut объявили о партнёрстве."),
]

CONTROLS = [
    "МТС запустила LTE в центре другого посёлка — Заречья",
    "После обсуждения порога 50 ГБ принят закон о полномочиях Минцифры по международному трафику",
]


class EventGroupTests(unittest.TestCase):
    def test_missing_original_is_added_and_becomes_main_for_both_reprints(self):
        official = "https://www.vtb.ru/about/press/news/?id=214234"
        urls = ["https://bankinform.ru/news/144098",
                "https://bosfera.ru/press-release/vtb-planiruet-masshtabnuyu-ii-transformaciyu-banka"]
        rows = [dict(news_id=f"db-{i}", source_url=url, title="Планы ВТБ") for i, url in enumerate(urls)]
        official_row = dict(news_id="db-official", source_url=official)
        page = dict(source_url=official, title="Заявление ВТБ", summary="Планы банка", materials=[],
                    published=edition.datetime.fromisoformat("2026-12-14T09:30:00+03:00"))

        def answer(stage, prompt, data, **options):
            if isinstance(data, list):
                return {"rows": [dict(news_id=r["news_id"], summary="Планы банка") for r in data]}
            if "focus" in data:
                return {"rows": [dict(news_id=r["news_id"], basis="other_focus", reason="Планы развития сервиса",
                                      ai_basis=2, application="Развитие сервиса", quote=r["summary"])
                                 for r in data["focus"]]}
            if "pairs" in data:
                return {"rows": [dict(news_id=r["news_id"], result="different", reason="Разные события")
                                 for r in data["pairs"]]}
            if "requested" in data:
                return {"rows": [dict(news_id=r["news_id"], relevant=True, companies="ВТБ", source_type="СМИ",
                                      category="ИИ", is_original=False, priority=2, country="Россия", needs_check=False, check_analogs=False,
                                      event_type="Стратегия, планы и анонсы", relevance_reason="Планы развития сервиса") for r in data["requested"]]}
            if "mentions" in data:
                return {"singles": [], "groups": [dict(main="n1", others=["n2"], reason="Более полное сообщение")]}
            if "events" in data:
                event, = data["events"]
                self.assertEqual([event["source_url"], *event["other_urls"]], urls)
                return {"rows": [{"news_id": "n1", "url": official}], "visited": {official}}
            self.assertEqual(data["page"]["source_url"], official)
            return dict(confirmed=True, summary="Подтверждённые планы ВТБ", source_type="Пресс-релиз",
                        reason="Выступление представителя банка опубликовано самим ВТБ")

        editor = Mock()
        editor.rules.event_types.return_value = ["Стратегия, планы и анонсы"]
        editor.ask.side_effect = answer
        with patch.object(edition, "evidence", return_value="Планы ВТБ"), patch.object(edition, "article", return_value=page), \
                patch.object(edition, "registry", side_effect=[rows, [], [official_row], []]), \
                patch.object(edition, "store_items") as store, patch.object(edition, "worker") as worker, \
                patch.object(edition, "review_date", return_value="2026-12-14"):
            worker.side_effect = lambda action, **kw: {"changed": len(kw.get("rows", [1]))}
            edition.review(editor, "2026-12-14")
        self.assertEqual(store.call_args.args[1][0]["source_url"], official)
        written = [c.kwargs["row"] for c in worker.call_args_list if c.args == ("decision",)]
        self.assertEqual([r["news_id"] for r in written], ["db-official", "db-0", "db-1"])
        self.assertTrue(all(r["main_id"] == "db-official" for r in written))
        self.assertTrue(all(r["priority"] == 2 and r["relevance_reason"].startswith("Планы развития сервиса") for r in written))
        self.assertTrue(all("ВТБ" in r["source_selection_reason"] for r in written))
        self.assertEqual(written[0]["summary"], "Подтверждённые планы ВТБ")

    def test_single_reprint_unverified_original_remains_a_fallback(self):
        url = "https://example.org/release"
        event = dict(news_id="n1", title="Планы банка", source_url="https://example.com/news")
        end = edition.datetime.fromisoformat("2026-12-14T12:42:00+03:00")
        for visited, published, checked, reads in [
                (set(), end, {}, 0), ({url}, None, {}, 1), ({url}, end, {}, 1),
                ({url}, end - edition.timedelta(hours=1), {"confirmed": False}, 1)]:
            editor = Mock()
            editor.ask.side_effect = [{"rows": [{"news_id":"n1", "url":url}], "visited":visited}, checked]
            with self.subTest(visited=visited, published=published), patch.object(edition, "evidence", return_value="Текст"), \
                    patch.object(edition, "article", return_value=dict(source_url=url, published=published,
                                 title="Заголовок", summary="Описание")) as read:
                found, reasons = edition.find_originals(editor, [event], end)
                self.assertFalse(found)
                self.assertTrue(reasons["n1"])
                self.assertEqual(read.call_count, reads)

    def test_invalid_partition_cannot_advance(self):
        mentions = [{"news_id": "n1"}, {"news_id": "n2"}]
        overlap = {"main": "n1", "others": ["n2"], "reason": "общий факт"}
        for invalid in [
            {"singles": ["n1"], "groups": []},
            {"singles": ["n1", "unknown"], "groups": []},
            {"singles": ["n2"], "groups": [overlap]},
            {"singles": [], "groups": [dict(overlap, others=["n1"])]},
        ]:
            editor = Mock()
            editor.ask.return_value = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "распределение"):
                edition.group_events(editor, mentions)
            self.assertEqual(editor.ask.call_count, 2)

    def test_missing_member_is_deferred_without_guessing_a_group(self):
        editor = Mock()
        editor.ask.return_value = {"singles":["n1"], "groups":[]}
        deferred = []
        result = edition.group_events(editor, [{"news_id":"n1"},{"news_id":"n2"}],
                                      defer=lambda key, reason: deferred.append(key))
        self.assertEqual(deferred, ["n2"])
        self.assertEqual(set(result), {"n1"})
        self.assertEqual(editor.ask.call_count, 2)

    def test_isolate_overlapping_groups_and_unverified_originals(self):
        ids = {"n1","n2","n3","n4","n5","n6","n7","n8"}
        groups = [
            dict(main="n1", others=["n2"], reason="А"),
            dict(main="n3", others=["n2"], reason="Б"),
            dict(main="n4", others=["n5"], reason="В"),
            dict(main="n6", others=["n7"], reason="Г"),
        ]
        result = dict(singles=["n8"], groups=groups)
        accepted, complete = edition.checked_groups(result, ids, {"n5","n6"})
        self.assertFalse(complete)
        self.assertEqual(set(accepted), {"n6","n7","n8"})
        self.assertEqual(accepted["n7"][0], "n6")
        result["singles"].append("n7")
        self.assertEqual(set(edition.checked_groups(result, ids, {"n5","n6"})[0]), {"n8"})

    def test_retry_corrects_overlapping_ids(self):
        editor = Mock()
        group = dict(main="n1", others=["n2"], reason="А")
        editor.ask.side_effect = [dict(singles=["n2","n3"],groups=[group]),
                                  dict(singles=["n3"],groups=[group])]
        deferred = Mock()
        result = edition.group_events(editor, [{"news_id":k} for k in ("n1","n2","n3")],defer=deferred)
        self.assertEqual(result["n2"][0],"n1")
        self.assertIn("n2",editor.ask.call_args.args[1])
        deferred.assert_not_called()

    def test_cross_batch_decisions_reach_worker_once_per_event(self):
        titles = [story[0] for story in STORIES] + CONTROLS + [story[1] for story in STORIES]
        rows = [dict(news_id=f"db-{i}", title=t, source_url=f"https://example.org/{i}") for i,t in enumerate(titles)]
        def answer(stage, prompt, data, **options):
            if isinstance(data, list):
                return {"rows": [dict(news_id=r["news_id"], summary=r["title"]) for r in data]}
            if "focus" in data:
                return {"rows": [dict(news_id=r["news_id"], basis="other_focus", reason="Планы развития сервиса",
                                      ai_basis=2, application="Развитие сервиса", quote=r["summary"],
                                      impact="Лимиты международного мобильного трафика")
                                 for r in data["focus"]]}
            if "pairs" in data:
                return {"rows": [dict(news_id=r["news_id"], result="different", reason="Разные события")
                                 for r in data["pairs"]]}
            if "requested" in data:
                return {"rows": [dict(news_id=r["news_id"], relevant=True, companies="участник", source_type="СМИ",
                                      category="событие", is_original=False, priority=2, country="Россия", needs_check=False, check_analogs=False,
                                      event_type="Стратегия, планы и анонсы", relevance_reason="Планы развития сервиса")
                                 for r in data["requested"]]}
            if "events" in data:
                return {"rows": [dict(news_id=r["news_id"], url=None) for r in data["events"]], "visited": set()}
            self.assertEqual([r["title"] for r in data["mentions"]], titles)
            ids = [r["news_id"] for r in data["mentions"]]
            return {"singles": ids[15:17], "groups": [
                dict(main=ids[i+17], others=[ids[i]], reason="Первоисточник") for i in range(15)]}

        editor = Mock()
        editor.rules.event_types.return_value = ["Стратегия, планы и анонсы"]
        editor.ask.side_effect = answer
        with patch.object(edition, "evidence", return_value="Текст публикации"), patch.object(edition, "review_date", return_value="2026-12-14"), \
                patch.object(edition, "registry", side_effect=[rows, [], []]), patch.object(edition, "worker") as worker:
            worker.side_effect = lambda action, **kw: {"changed": len(kw.get("rows", [1]))}
            edition.review(editor, "2026-12-14")
        written = [c.kwargs["row"] for c in worker.call_args_list if c.args == ("decision",)]
        self.assertEqual(len(written), len(titles))
        self.assertEqual({r["news_id"]: r["main_id"] for r in written},
                         {f"db-{i}": f"db-{i+17 if i < 15 else i}" for i in range(len(titles))})
        self.assertTrue(all(r["main_id"] == r["news_id"] for r in written[:17]))

    @unittest.skipUnless(os.getenv("RUN_EVENT_MODEL_TEST") == "1", "Проверка рабочей моделью включается явно")
    def test_model_recognizes_editorial_examples(self):
        entries = [(event, title, summary if index == 0 else title)
                   for event, (first, second, summary) in enumerate(STORIES)
                   for index, title in enumerate((first, second))]
        entries.extend((i, title, title) for i, title in enumerate(CONTROLS, len(STORIES)))
        random.Random(14).shuffle(entries)
        mentions = [dict(news_id=f"n{i}", title=title, summary=summary)
                    for i, (_, title, summary) in enumerate(entries)]
        assigned = edition.group_events(edition.Editor(ProjectRules()), mentions)
        for i, (event, _, _) in enumerate(entries):
            expected = {f"n{j}" for j, (other, _, _) in enumerate(entries) if other == event}
            main = assigned[f"n{i}"][0]
            self.assertEqual({key for key, (winner, _) in assigned.items() if winner == main}, expected)
