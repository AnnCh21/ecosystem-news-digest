import unittest
from unittest.mock import Mock, patch

import edition as ed
import editorial_checks as checks


def story(key, title, company=""):
    return dict(news_id=key, title=title, companies=company, summary=title, source_url="https://example.org/" + key)


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        self.editor = Mock()
        self.deferred = {}
        self.rows = [
            story("13", "ВЦ «Компьютеры и сети» модернизировал торговую и платежную инфраструктуру «Снежной Королевы»", "Снежная Королева, Яндекс"),
            story("44", "ВЦ «Компьютеры и сети» модернизировал платежную инфраструктуру «Снежной Королевы» с оплатой цифровыми рублями", "Снежная Королева"),
            story("18", "Bi.Zone встроила ИИ-ассистента Cubi в Bi.Zone GRC для анализа свидетельств", "Bi.Zone"),
            story("35", "BI.ZONE встроила ИИ-ассистента Cubi в BI.ZONE GRC для подготовки заключений", "BI.ZONE"),
            story("22", "Т-Банк запустил оплату по QR-коду в Китае и еще семи странах", "Т-Банк"),
            story("42", "Т-Банк запустил оплату по QR в Китае, Аргентине, Бразилии, Индии и других странах", "Т-Банк"),
            story("37", "МАИ создал и протестировал ИИ-установку для печатных плат с браком на 15% ниже", "МАИ"),
            story("38", "МАИ разработал и протестировал прототип установки для печатных плат с ИИ", "МАИ"),
            story("new", "Т-Банк запустил оплату по QR в новой стране после завершения пилота", "Т-Банк"),
        ]

    def run_pairs(self, rows, results):
        def answer(stage, task, data, **opts):
            return {"rows": [dict(news_id=r["news_id"], main="left", reason="Сравнение стадии и объекта",
                                  result=results.get((r["left"]["news_id"], r["right"]["news_id"]), "different"))
                             for r in data["pairs"]]}
        self.editor.ask.side_effect = answer
        initial = {r["news_id"]: (r["news_id"], "Одиночное упоминание") for r in rows}
        return checks.reconcile(self.editor, ed.review_batch, rows, initial, self.deferred.__setitem__)

    def test_missed_singles_and_new_event(self):
        pairs = [("13", "44"), ("18", "35"), ("22", "42"), ("37", "38")]
        result = self.run_pairs(self.rows, dict.fromkeys(pairs, "same"))
        for main, duplicate in pairs:
            self.assertEqual(result[duplicate][0], main)
        self.assertEqual(result["new"][0], "new")
        self.assertFalse(self.deferred)

    def test_uncertainty_and_contradictions_never_produce_a_card(self):
        rows = self.rows[4:6] + self.rows[-1:]
        result = self.run_pairs(rows, {("22", "42"): "same", ("42", "new"): "same"})
        self.assertFalse(result)
        self.assertEqual(set(self.deferred), {"22", "42", "new"})
        result = self.run_pairs(rows[:2], {("22", "42"): "unknown"})
        self.assertFalse(result)

    def test_transitive_match_points_directly_to_original(self):
        rows = self.rows[4:6] + [dict(self.rows[4], news_id="original", is_original=True)]
        pairs = [("22", "42"), ("42", "original"), ("22", "original")]
        result = self.run_pairs(rows, dict.fromkeys(pairs, "same"))
        self.assertEqual({v[0] for v in result.values()}, {"original"})

    def test_archive_miss_and_incomplete_answer(self):
        fresh = story("n1", "ББР Банк запустил продажу долларов нового образца через банкомат за рубли", "ББР Банк")
        old = story("a1", "ББР Банк запустил продажу долларов нового образца в банкомате", "ББР Банк")
        previous, unresolved = {}, set()
        self.editor.ask.return_value = {"rows": []}
        checks.check_archive(self.editor, ed.review_batch, [fresh], [old], previous, unresolved)
        self.assertEqual(unresolved, {"n1"})
        unresolved.clear()
        self.editor.ask.return_value = {"rows": [dict(news_id="pair0", result="same", main="right", reason="Тот же запуск")]}
        checks.check_archive(self.editor, ed.review_batch, [fresh], [old], previous, unresolved)
        self.assertEqual(previous, {"n1": "a1"})
        self.assertFalse(unresolved)


class EditorialTests(unittest.TestCase):
    def test_audit_overrules_initial_acceptance_and_checks_evidence(self):
        examples = [
            ("РусГидро внедрит ИИ в счётчики", "off_topic"),
            ("Предложено ограничить долю марок торговых сетей", "off_topic"),
            ("В Таиланде ввели туристический сбор", "off_topic"),
            ("Обнаружены вредоносные ИИ-модели", "off_topic"),
            ("ЦБ опубликовал таксономию XBRL", "off_topic"),
            ("Банк запустил вклад с другой ставкой", "standard"),
            ("ОТП Банк продвигает карту UnionPay", "promotion"),
            ("Банк выпустил карту с новым дизайном", "card_series"),
            ("Впервые можно оплатить сбор по QR", "mechanism"),
            ("Вклад с повышенной ставкой", "mechanism"),
            ("Недостаточно фактов", "unknown"),
        ]
        rows = [story(str(i), text) for i, (text, _) in enumerate(examples)]
        decisions = {r["news_id"]: dict(relevant=True, priority=1, relevance_reason="Факт") for r in rows}
        editor, deferred = Mock(), {}
        editor.ask.return_value = {"rows": [
            dict(news_id=str(i), basis=basis, reason=text, quote=text if i != 9 else "Несуществующая функция")
            for i, (text, basis) in enumerate(examples)]}
        checks.audit_focus(editor, ed.review_batch, rows, decisions, deferred.__setitem__)
        self.assertEqual(set(deferred), {"9", "10"})
        self.assertEqual([k for k, v in decisions.items() if v["relevant"] and k not in deferred], ["7", "8"])
        self.assertTrue(all(decisions[str(i)]["priority"] is None for i in range(7)))

    def test_both_lines_checked_before_send(self):
        for invalid in [
            "Korean government launched a free national AI service for citizens",
            "Южная Корея открыла доступ к ИИ\nИтоговый заголовок не подтверждён для карточки эксперту",
            "Южная Корея открыла доступ к ИИ\nТребуется проверка новизны для России",
            "Банк запустил сервис\nThe service is free",
            "Банк запустил сервис\n\nТекст", "Шохин допустил переток средств",
            "Александр Шохин допустил переток средств", "Сервис запущен\nСтатус: проходит отбор",
        ]:
            with self.subTest(invalid=invalid):
                self.assertFalse(checks.valid_card(dict(headline=invalid, people=[]), invalid))
        self.assertTrue(checks.valid_card(dict(headline="BI.ZONE встроила Cubi в BI.ZONE GRC", people=[]), ""))

    def test_attribution_and_retry(self):
        person = dict(name="Александр Шохин", role="президент", organization="РСПП")
        full = "Президент РСПП Александр Шохин допустил переток средств с депозитов на фондовый рынок"
        card = dict(headline=full, people=[person])
        self.assertFalse(checks.valid_card(card, "Александр Шохин допустил переток средств"))
        self.assertFalse(checks.valid_card(dict(card, headline=full.replace("РСПП ", "")), full))
        self.assertTrue(checks.valid_card(card, full))
        editor = Mock()
        editor.ask.side_effect = [dict(headline="Шохин допустил переток средств", people=[]), card]
        with patch.object(ed, "read_evidence", return_value=full):
            self.assertEqual(ed.prepare_card(editor, story("20", "Шохин допустил переток средств")), full)
        self.assertEqual(editor.ask.call_count, 2)

    def test_named_speaker_in_second_line_and_institution(self):
        facts = "Президент РСПП Александр Шохин допустил переток средств"
        self.assertFalse(checks.valid_people("Возможен переток средств\nТак считает Шохин", [], facts))
        self.assertTrue(checks.valid_people("Банк России предложил изменить порядок списаний", [], ""))
        self.assertTrue(checks.valid_people("Минфин предложил изменить порядок списаний", [], ""))
        self.assertFalse(checks.valid_people("Шохин допустил отток средств", None, facts))

    def test_no_fallback_to_bad_text(self):
        editor = Mock()
        editor.ask.return_value = {"headline": "Service launched", "people": []}
        with patch.object(ed, "read_evidence", return_value="Проверенный текст"):
            self.assertIsNone(ed.prepare_card(editor, story("46", "Service launched")))
        self.assertEqual(editor.ask.call_count, 2)
