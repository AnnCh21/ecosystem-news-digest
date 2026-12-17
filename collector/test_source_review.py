"""Regression cases for the decisions of 16 December. No live D1 or AI calls."""
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

import collect
import edition as ed
import editorial_checks as checks


def story(key, title, url=None):
    return dict(news_id=key, title=title, summary=title, source_url=url or "https://example.org/" + key)


class SourceTests(unittest.TestCase):
    def test_telegram_links_survive_hidden_labels_and_resume(self):
        url = "https://t.me/news/11"
        markup = b'''<div class="tgme_widget_message_text">Research
        <a href="https://example.org/research?utm_source=tg">Read</a>
        <a href="https://example.org/research">Full text</a>
        <a href="https://example.org/full.pdf">PDF</a><a href="https://t.me/source">channel</a>
        <a href="javascript:void(0)">skip</a></div>'''
        self.assertEqual(collect.article_links(BeautifulSoup(markup, "html.parser"), url),
                         ["https://example.org/research"])
        ed.evidence.cache_clear()
        self.addCleanup(ed.evidence.cache_clear)
        with patch.object(ed, "download", return_value=(markup, url)):
            self.assertIn("https://example.org/research", ed.evidence(url))

    def test_pre_window_and_undated_original_can_only_confirm_facts(self):
        end = ed.datetime.fromisoformat("2026-12-16T12:42:00+03:00")
        paper = "https://example.org/study"
        event = story("n1", "Рост гибридных программ", "https://t.me/news/2")
        event.update(source_links=[paper], companies="Автор", category="Лояльность")
        for published in [None, end-ed.timedelta(days=1, minutes=4), end-ed.timedelta(days=1)]:
            editor = Mock()
            editor.ask.side_effect = [
                {"rows": [dict(news_id="n1", url=paper)], "visited": {paper}},
                dict(confirmed=True, summary="Доля гибридных программ выросла на 1 п. п.",
                     reason="Автор и объект совпадают", source_type="Исследование")]
            refs = {}
            with patch.object(ed,"article",return_value=dict(source_url=paper, title="Результаты", summary="Рост",
                                                           published=published, materials=[])), \
                    patch.object(ed,"evidence",return_value="Результаты исследования"):
                found, reasons = ed.find_originals(editor, [event], end, references=refs)
            if published == end-ed.timedelta(days=1):
                self.assertIn("n1", found)
                self.assertFalse(refs)
            else:
                self.assertFalse(found)
                self.assertEqual(refs["n1"][0], paper)
                self.assertIn(paper, reasons["n1"])

    def test_incomplete_source_search_retries_only_missing_story(self):
        events = [story("n1", "Открытие"), story("n2", "Партнёрство")]
        editor = Mock()
        editor.ask.side_effect = [{"rows":[{"news_id":k,"url":None}],"visited":set()} for k in ("n1", "n2")]
        ed.find_originals(editor, events, ed.datetime.now(ed.MSK))
        self.assertEqual(editor.ask.call_args.args[2]["events"], events[1:])

    def test_mirror_chain_and_archive(self):
        path = "/news/line/2026-12-16_diasoft_predstavil"
        rows = [story(str(i), "Архив сообщений", "https://" + host + path)
                for i, host in enumerate(("www.cnews.ru","banks.cnews.ru","safe.cnews.ru","other.ru"))]
        rows.append(story("4", "Другой материал", rows[0]["source_url"] + "?id=2"))
        selected, mirrors = checks.split_mirrors(rows)
        self.assertEqual(mirrors, {"1":"0", "2":"0"})
        self.assertEqual([r["news_id"] for r in selected], ["0","3","4"])
        self.assertEqual(checks.archive_mirrors(selected, [rows[1]]), {"0":"1"})
        self.assertIsNone(checks.mirror_key("https://www.cnews.ru/news/"))
        self.assertIsNone(checks.mirror_key("https://notcnews.ru" + path))

    def test_incomplete_partition_is_recovered_and_reconciled(self):
        editor = Mock()
        def answer(stage, prompt, data, **kw):
            if "mentions" in data:
                ids = [r["news_id"] for r in data["mentions"]]
                return dict(singles=ids if len(ids) <= 2 else ids[:1], groups=[])
            return {"rows":[dict(news_id=p["news_id"], main="left", result="same", reason="То же событие")
                            for p in data["pairs"]]}
        editor.ask.side_effect = answer
        rows = [story("1","Сбер запустил оплату по QR в Танзании"), story("2","Сбер запустил оплату по QR-коду в Танзании"),
                story("3","Сервис авторизации"), story("4","Архив сообщений")]
        for r, c in zip(rows, ("А","Я","В","Г")):
            r["companies"] = c
        defer = Mock()
        groups = ed.group_release(editor, rows, defer)
        result = checks.reconcile(editor, ed.review_batch, rows, groups, defer)
        self.assertEqual(len(result),4)
        self.assertEqual(result["1"][0],result["2"][0])
        self.assertEqual(len(set(v[0] for v in result.values())),3)
        defer.assert_not_called()

    def test_archived_mirrors_never_become_new_cards(self):
        path = ".cnews.ru/news/line/2026-12-16_diasoft"
        rows = [story(str(i),"Диасофт представил архив","https://"+h+path)
                for i,h in enumerate(("www","banks","corp"))]
        def resume(editor, pending, ids, day):
            self.assertEqual(len(pending),1)
            decision = dict(relevant=True, priority=1, is_original=True, source_type="СМИ", event_type="Запуск",
                            relevance_reason="Новая функция", companies="Диасофт", category="Цифровой рубль")
            return pending, {"n1":decision}, {"n1":{"summary":pending[0]["summary"]}}
        editor = Mock()
        editor.ask.return_value = {"rows":[dict(news_id="n1",basis="other_focus",reason="Новая функция")]}
        with patch.object(ed,"review_date",return_value="2026-12-16"), patch.object(ed,"resume_inputs",side_effect=resume), patch.object(ed,"registry",side_effect=[rows[:2],rows[2:],[]]), \
                patch.object(ed,"read_evidence",return_value="Описание"), patch.object(ed,"worker",return_value={"changed":1}) as worker:
            ed.review(editor, "2026-12-16")
        self.assertEqual([(c.kwargs["row"]["news_id"],c.kwargs["row"]["main_id"]) for c in worker.call_args_list],
                         [("0","2"),("1","2")])
        self.assertEqual(editor.ask.call_count,1)


class FocusTests(unittest.TestCase):
    def audit(self, title, answer, source="", category="Банки"):
        row = story("n",title)
        row["source_excerpt"] = source
        decisions = {"n":dict(relevant=True, priority=2, category=category, relevance_reason="Событие")}
        deferred = {}
        editor = Mock()
        editor.ask.return_value = {"rows":[dict(news_id="n", reason="Проверка", **answer)]}
        checks.audit_focus(editor, ed.review_batch, [row], decisions, deferred.__setitem__)
        return row, decisions["n"], deferred

    def test_keep_result_not_definition(self):
        title = "ВТБ рассказал, кто чаще подключает мультибанкинг"
        finding = "Чаще всего сервис подключают мужчины 36–45 лет"
        row, _, deferred = self.audit(title, dict(basis="market", finding=finding), finding)
        self.assertFalse(deferred)
        self.assertIn(finding, row["summary"])
        self.assertIn("n", self.audit(title, dict(basis="market", finding="Возраст 18–25 лет"), finding)[2])

    def test_main_service_not_incidental_terms(self):
        for title, intended in [
                ("ВТБ добавил раздел «Налоги» по брокерским счетам и ИИС", "Инвестиции и брокерские сервисы"),
                ("Вход по WB ID в публичной сети Hot-WiFi", "Цифровая идентификация"),
                ("Вход по ID в Wi-Fi с проверкой по лицу", "Биометрия"),
                ("Теперь можно оплатить налог по ИИС", "Платежи")]:
            self.assertEqual(checks.service_category(story("n",title),
                             "Биометрия" if "по лицу" in title else "Платежи"), intended)

    def test_direct_impact_required_and_no_automatic_ban(self):
        fines = "Госдума повысила штраф за неоплаченный проезд"
        self.assertFalse(self.audit(fines,dict(basis="off_topic"))[1]["relevant"])
        self.assertIn("n",self.audit(fines,dict(basis="regulation",quote=fines))[2])
        direct = "Госдума изменила правила автосписаний за проезд"
        self.assertFalse(self.audit(direct,dict(basis="regulation",quote=direct,impact="Нужно согласие клиента"))[2])

    def test_ai_requires_supported_application(self):
        title = "ИИ-агент звонит в ресторан по поручению клиента"
        self.assertIn("n",self.audit(title,dict(basis="other_focus", quote=title))[2])
        for basis in range(1,6):
            self.assertFalse(self.audit(title,dict(basis="other_focus", ai_basis=basis,
                             application="Звонок по поручению клиента",quote=title))[2])
