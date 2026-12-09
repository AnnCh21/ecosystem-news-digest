import json
import unittest
from datetime import datetime
from unittest.mock import patch
import collect as c


class ArchiveTests(unittest.TestCase):
    start = datetime(2026, 12, 8, 14, 50, tzinfo=c.MSK)
    end = datetime(2026, 12, 9, 14, 50, tzinfo=c.MSK)
    root = "https://example.org/"
    patterns = c.matchers(json.loads(c.CONFIG.read_text(encoding="utf-8")))

    def test_short_feed_follows_archive_and_preserves_feed(self):
        root = self.root
        urls = [root+"news/"+str(n)+"-article-slug" for n in range(3)]
        feed = f"<rss><channel><item><title>News</title><link>{urls[0]}</link><pubDate>Wed, 09 Dec 2026 12:00:00 +0300</pubDate></item></channel></rss>"
        pages = {root+"rss": feed, root: '<a href="/archive/">Архив новостей</a>',
                 root+"archive/": f'<a href="{urls[1]}">Другой материал из архива</a><a href="?page=2">2</a>',
                 root+"archive/?page=2": f'<a href="{urls[2]}">Вчерашний материал из архива</a>'}
        def article(url):
            dt = self.start if url == urls[2] else self.start + c.timedelta(hours=1)
            return c.item(url, "Заголовок", "Описание статьи", dt)
        with patch.object(c, "download", side_effect=lambda url, **kwargs: (pages[url].encode(),url)), patch.object(c,"article",side_effect=article):
            rows, notes = c.web_source({"name":"Example","url":root,"feeds":[root+"rss"]},self.start,self.end,self.patterns)
        self.assertEqual({row["source_url"] for row in rows}, set(urls))
        self.assertFalse(notes)

    def test_bank_publication_time_and_exclusive_end(self):
        entries = [dict(slug="bank-premium", title="Банк обновил набор привилегий", textshort="Клиентам доступны новые услуги",
                        publishedAt="2026-12-09T11:24:10.346Z"),
                   dict(slug="later",title="Другая новость",publishedAt=self.end.isoformat())]
        data = json.dumps({"response":{"total":2,"items":entries}}).encode()
        with patch.object(c,"download",return_value=(data,self.root)):
            rows, notes = c.bank_archive({"press_api":{"url":self.root,"articles":self.root}},self.start,self.end)
        self.assertFalse(notes)
        self.assertEqual([r["source_url"] for r in rows],[self.root+"bank-premium/"])
        self.assertIn("Привилегии и подписки", c.classify(rows[0]["title"],rows[0]["summary"],self.patterns)[0])

    def test_rb_card(self):
        html = '<div class="materials-item__info"><a>Яндекс Go запустил поездки с попутчиком</a><time datetime="9 декабря 2026 г. 12:40"></time></div>'
        row = c.rb_card(c.BeautifulSoup(html,"html.parser").a,self.root)
        self.assertEqual(row["published"].astimezone(c.UTC).isoformat(),"2026-12-09T09:40:00+00:00")
        self.assertIn("Автосервисы, парковка и шеринг",c.classify(row["title"],"",self.patterns)[0])

    def test_failed_numbered_page_does_not_hide_older_pages(self):
        root = self.root
        def download(url, **kwargs):
            if url.endswith("page=2"):
                raise TimeoutError("timed out")
            page = "old-article" if url.endswith("page=3") else "new-article"
            html = f'<div data-num-pages="3"></div><a href="/news/{page}">Подробный заголовок новости</a>'
            return html.encode(), url
        def article(url):
            return c.item(url, "Заголовок", "Описание", self.start if "old-article" in url else self.end)
        records = {}
        with patch.object(c,"download",side_effect=download), patch.object(c,"article",side_effect=article):
            count, notes = c.archive_records({"name":"Example","archive":{"url":root,"numbered":True}},
                                             self.start,self.end,root,{},records,c.monotonic()+10)
        self.assertEqual(count,2)
        self.assertIn(root+"news/old-article",records)
        self.assertTrue(any("страница архива 2" in note for note in notes))

    def test_sitemap_lastmod_does_not_promote_old_article(self):
        url = self.root + "news/story"
        xml = f"<urlset><url><loc>{url}</loc><lastmod>2026-12-09</lastmod></url></urlset>"
        records = {}
        with patch.object(c,"download",return_value=(xml.encode(),self.root)), patch.object(
            c,"article",return_value=c.item(url,"Старая новость","Описание",self.start-c.timedelta(days=5))
        ) as article:
            c.news_sitemaps(self.root,self.start,self.end,records,c.monotonic()+10,[self.root+"sitemap.xml"])
        article.assert_called_once_with(url)
        self.assertFalse(records)

    def test_separate_short_and_stale_feeds_do_not_prove_depth(self):
        def feed_at(hour):
            return (f"<rss><channel><item><title>Новость</title><link>{self.root}{hour}</link>"
                    f"<pubDate>Tue, 08 Dec 2026 {hour}:00:00 +0300</pubDate>"
                    "<description>Сообщение редакции</description></item></channel></rss>").encode()
        feeds = {self.root + "old": feed_at(13), self.root + "new": feed_at(16)}
        depth = c.Coverage()
        with patch.object(c, "download", side_effect=lambda url: (feeds[url], url)), patch.object(
            c, "archive_records", return_value=(0, ["архив недоступен"])
        ) as archive, patch.object(c, "news_sitemaps"):
            rows, notes = c.web_source({"url": self.root, "feeds": list(feeds)}, self.start, self.end,
                                       self.patterns, depth)
        archive.assert_called_once()
        self.assertFalse(depth.method)
        self.assertEqual(len(rows), 1)
        self.assertTrue(any("лента устарела" in note for note in notes))

    def test_yandex_publisher_dates_and_window(self):
        news = [{"title": "Пресс-релиз", "date": dt.isoformat(), "url": f"/company/news/{i}"}
                for i, dt in enumerate([self.end, self.start, self.start - c.timedelta(days=1)])]
        state = json.dumps({"page": {"news": {"list": news}}})
        raw = f"<script>Client.default({state})</script>".encode()
        depth = c.Coverage()
        with patch.object(c, "download", return_value=(raw, self.root)), patch.object(
            c, "article", return_value=c.item(self.root, "Заголовок", "Описание", None)
        ):
            rows, notes = c.web_source({"url": self.root, "yandex_news": True}, self.start, self.end,
                                       self.patterns, depth)
        self.assertEqual([r["source_url"] for r in rows], [self.root + "company/news/1"])
        self.assertEqual(depth.oldest, self.start - c.timedelta(days=1))
        self.assertTrue(depth.method)
        self.assertFalse(notes)

    def test_pinned_old_feed_entry_does_not_mask_a_short_feed(self):
        entries = "".join(f"<item><title>Новость</title><link>{self.root}{hour}</link>"
                          f"<description>Текст</description><pubDate>Tue, 08 Dec 2026 {hour}:00:00 +0300</pubDate></item>"
                          for hour in (12, 17, 16))
        raw = f"<rss><channel>{entries}</channel></rss>".encode()
        depth = c.Coverage()
        with patch.object(c, "download", return_value=(raw, self.root)), patch.object(
            c, "archive_records", return_value=(0, ["архив недоступен"])
        ) as archive, patch.object(c, "news_sitemaps"):
            c.web_source({"url": self.root, "feeds": [self.root+"rss"]}, self.start, self.end, self.patterns, depth)
        archive.assert_called_once()
        self.assertFalse(depth.method)

    def test_rbc_cursor_and_article_publication_time(self):
        urls = [self.root + name for name in ("story", "promoted")]
        stamp = int(self.start.timestamp())
        def page(cursor, links):
            return json.dumps({"items": [{"publish_date_t": cursor, "html": f'<a href="{u}?from=newsfeed">Текст</a>'}
                                         for u in links]}).encode(), self.root
        depth, records = c.Coverage(), {}
        def article(url):
            dt = self.start if url == urls[0] else self.start - c.timedelta(days=2)
            return c.item(url, "Заголовок", "Описание", dt)
        with patch.object(c, "download", side_effect=[page(stamp+12, urls), page(stamp-1, [self.root])]) as fetch, patch.object(c, "article", side_effect=article):
            notes = c.rbc_archive(self.root, self.start, self.end, records, depth, c.monotonic()+10, self.patterns)
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(depth.method)
        self.assertFalse(notes)
        self.assertEqual([r["source_url"] for r in records.values() if self.start <= r["published"] < self.end], urls[:1])

    def test_rbc_article_uses_matching_material_and_its_publication_time(self):
        url = "https://www.rbc.ru/rbcfreenews/test-story"
        story = {"id": "test-story", "title": "Событие", "anonsText": "Описание",
                 "publishDate": self.start.isoformat(), "modifDate": self.end.isoformat()}
        raw = ('<script id="__NEXT_DATA__">' + json.dumps({"props": {"pageProps": {"material": story}}}) + '</script>').encode()
        with patch.object(c, "download", return_value=(raw, url)):
            row = c.article(url)
        self.assertEqual(row["published"], self.start)
        self.assertEqual(row["summary"], "Описание")

    def test_telegram_short_history_reports_gap(self):
        raw = b'<div class="tgme_widget_message" data-post="example/10"><a class="tgme_widget_message_date"><time datetime="2026-12-09T09:00:00Z"></time></a><div class="tgme_widget_message_text">News</div></div>'
        depth = c.Coverage()
        with patch.object(c, "download", return_value=(raw, self.root)):
            rows, notes = c.telegram_source({"url": "https://t.me/s/example"}, self.start, self.end, depth)
        self.assertEqual(len(rows), 1)
        self.assertTrue(notes)
        self.assertFalse(depth.method)
        self.assertGreater(depth.oldest, self.start)

    def test_frank_uses_publication_date_for_the_matching_link(self):
        page = '<script>data=[{date:"2026-12-08T15:00:00+03:00",link:"/news/a"},{link:"/news/b",date:"2026-12-07T10:00:00+03:00"}]</script>'
        dates = c.frank_dates(c.BeautifulSoup(page, "html.parser"), self.root)
        self.assertEqual(dates[self.root + "news/a"], self.start + c.timedelta(minutes=10))
        self.assertEqual(dates[self.root + "news/b"].astimezone(c.MSK).hour, 10)

    def test_thematic_feed_reaches_start_but_does_not_cover_general_news(self):
        url = self.root + "tech-feed"
        src = dict(name="Example", group="world", url=self.root, feeds=[url],
                   required_sections=["Все новости"], feed_sections={url: ["Технологии"]})
        entries = "".join(f"<item><title>Текст</title><description>Сообщение</description>"
                          f"<link>{self.root}{hour}</link><pubDate>Tue, 08 Dec 2026 {hour}:00:00 +0300</pubDate></item>"
                          for hour in (16, 13))
        feed = f"<rss><channel>{entries}</channel></rss>".encode()
        with patch.object(c, "download", return_value=(feed, url)), patch.object(
            c, "archive_records", return_value=(0, ["архив недоступен"])
        ) as archive, patch.object(c, "news_sitemaps"):
            _, status, detail, audit = c.scan(src, self.start, self.end, self.patterns)
        archive.assert_called_once()
        self.assertEqual(status, "частично")
        self.assertIn("Все новости", detail)
        self.assertEqual(audit.sections_at_start, {"Технологии"})
        self.assertEqual(audit.routes[0]["response_url"], url)
        self.assertTrue(audit.routes[0]["at_start"])

    def test_old_pinned_message_does_not_stop_telegram_pagination(self):
        def message(number, dt, css=""):
            return (f'<div class="tgme_widget_message {css}" data-post="example/{number}">'
                    f'<a class="tgme_widget_message_date"><time datetime="{dt.isoformat()}"></time></a>'
                    '<div class="tgme_widget_message_text">Пост канала</div></div>')
        older = self.start - c.timedelta(days=1)
        first = message(1, older, "pinned") + message(12, self.start+c.timedelta(hours=3))
        first += '<a class="tme_messages_more" data-before="12"></a>'
        second = message(9, older) + message(10, older) + message(11, self.start)
        audit = c.Coverage()
        with patch.object(c, "download", side_effect=[(first.encode(), self.root), (second.encode(), self.root)]):
            rows, notes = c.telegram_source({"url":"https://t.me/s/example"}, self.start, self.end, audit)
        self.assertFalse(notes)
        self.assertEqual(len(rows), 2)
        self.assertEqual(audit.routes[1]["url"], "https://t.me/s/example?before=12")
        self.assertFalse(audit.routes[0].get("at_start"))
        self.assertTrue(audit.routes[1]["at_start"])

    def test_empty_bounded_api_records_interval(self):
        src = {"name":"Банк", "url":self.root, "group":"ru", "required_sections":["Релизы"],
               "press_api":{"url":self.root+"api", "articles":self.root}}
        with patch.object(c, "download", return_value=(b'{"response":{"total":0,"items":[]}}',self.root)):
            rows, status, _, audit = c.scan(src, self.start, self.end, self.patterns)
        self.assertEqual((rows, status, audit.api_total), ([], "проверен", 0))
        self.assertEqual(audit.sections_at_start, {"Релизы"})
        self.assertIn("dateTimeFrom=", audit.routes[0]["url"])
        self.assertIn("dateTimeTo=", audit.routes[0]["url"])
