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
                 root+"archive/": f'<a href="{urls[1]}">Другой материал из архива</a><a rel="next" href="?page=2">Next</a>',
                 root+"archive/?page=2": f'<a href="{urls[2]}">Вчерашний материал из архива</a>'}
        def article(url):
            dt = self.start if url == urls[2] else self.start + c.timedelta(hours=1)
            return c.item(url, "Заголовок", "Описание статьи", dt)
        with patch.object(c, "download", side_effect=lambda url: (pages[url].encode(),url)), patch.object(c,"article",side_effect=article):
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
