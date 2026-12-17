"""Collect source-backed candidates for a closed Moscow-day window."""
import argparse
import gzip
import io
from http.client import IncompleteRead
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import escape
import ipaddress
import json
import os
from pathlib import Path
import re
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

MSK = timezone(timedelta(hours=3))
UTC = timezone.utc
COLLECTION_TIME = time(12, 42)
CONFIG = Path(__file__).with_name("monitoring.json")
WORKER = "https://news-digest-ecosystem-bot.news-digest-ecosystem.workers.dev/collect"
MAX_BYTES = 4_000_000
AGENT = "EcosystemNewsCollector/1.0 (daily public news monitoring)"
EVENT = re.compile(r"запус|запуст|запущ|внедр|пилот|исследова|представ|разраб|партнер|сотруднич|договор|тестир|начал|ввел|появ|обнов|расшир|разреш|подключ|выпуст|итог|результат|вырос|рост|сниз|сделк|приобр|одобр|принял|объяв|патент|launch|partner|research|roll.?out|introduc|unveil|acquir|pilot|report|announc|expand|growth|release|adopt|trial|deploy|approv", re.I)


EVENT_DETAIL = re.compile(
    r"нов(?:ый|ая|ое|ые) (?:дизайн|серия|карт|партнер|механик)|кобренд|ко бренд|"
    r"выбор категори|прогнозиру|внес(?:ен|л)|чтени|законопроект|вступит в силу|"
    r"прекрат|закрыва|открыва|тесту|проверя|проверк[аи] наличия|test(?:s|ing)?|forecast|redesign", re.I)


def window(day=None, anchor=None):
    now = datetime.now(UTC)
    ref = anchor or now
    local = ref.astimezone(MSK)
    end = datetime.combine(day or local.date(), COLLECTION_TIME, MSK)
    if day is None and end > local:
        end -= timedelta(days=1)
    if end > now:
        raise ValueError(f"Окно поиска заканчивается в {COLLECTION_TIME:%H:%M} МСК")
    return end - timedelta(days=1), end


def timestamp(value):
    if not value:
        return None
    for parser in (datetime.fromisoformat, parsedate_to_datetime):
        try:
            dt = parser(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo:
                return dt.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def public_url(base, href):
    if not isinstance(href, str) or not href.strip():
        return ""
    try:
        p = urlsplit(urljoin(base, href.strip()))
        host = p.hostname or ""
        if p.scheme not in ("http", "https") or "." not in host or p.username or p.password or p.port not in (None, 80, 443):
            return ""
        if host.endswith((".local", ".localhost", ".internal")):
            return ""
        try:
            ipaddress.ip_address(host)
            return ""
        except ValueError:
            pass
        if re.fullmatch(r"[\d.]+", host):
            return ""
        # Strip tracking without re-encoding unrelated (possibly signed) query parameters.
        query = "&".join(x for x in p.query.split("&") if x and not x.lower().startswith(("utm_", "fbclid=", "gclid=")))
        netloc = host.encode("idna").decode("ascii") + (":" + str(p.port) if p.port else "")
        return urlunsplit((p.scheme, netloc, quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~"),
                           quote(query, safe="=&;%+/:?@!$'()*,~-._"), ""))
    except (ValueError, UnicodeError):
        return ""


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(req.full_url, newurl):
            raise ValueError("недопустимый адрес перенаправления")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, timeout=12):
    req = Request(public_url(url, url), headers={"User-Agent": AGENT, "Accept": "*/*", "Accept-Encoding": "gzip"})
    with build_opener(PublicRedirect()).open(req, timeout=timeout) as response:
        raw = response.read(MAX_BYTES + 1)
        if len(raw) <= MAX_BYTES and (response.headers.get("Content-Encoding") == "gzip" or raw.startswith(b"\x1f\x8b")):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("превышен лимит размера страницы")
        return raw, response.geturl()


def download_feed_page(url, deadline):
    try:
        return download(url)
    except (OSError, IncompleteRead) as exc:
        code = getattr(exc, "code", None)
        if (code is not None and code < 500) or monotonic() >= deadline:
            raise
        return download(url, timeout=25)


def clean(value):
    return " ".join(str(value or "").split())


def plain(markup):
    return clean(BeautifulSoup(markup or "", "html.parser").get_text(" ", strip=True))


def normalize(text):
    return re.sub(r"[^\w]+", " ", text.casefold().replace("ё", "е")).strip()


def term_pattern(term):
    words = normalize(term).split()
    # Accept common inflections of multi-letter Russian words.
    parts = []
    for word in words:
        if word in {"проверить", "проверка", "проверять"}:
            parts.append(r"провер(?:к|и|я)[а-я]*")
        elif re.fullmatch(r"[а-я]{5,}", word):
            root = re.sub(r"(?:иями|ами|ого|ему|ая|ой|ый|ые|ие|ую|ия|ие|ий|ых|ах|ов|а|я|ы|и|у|е)$", "", word)
            parts.append(re.escape(root) + "[а-я]*")
        else:
            parts.append(re.escape(word))
    return r"\b" + " ".join(parts) + r"\b"


def matchers(config):
    topics = []
    for name, terms in config["topics"].items():
        simple, combinations = [], []
        for term in terms:
            groups = []
            for clause in term.split("+"):
                alternatives = re.split(r"\s+или\s+", clause.strip().strip("()"), flags=re.I)
                groups.append("|".join(term_pattern(t) for t in alternatives if normalize(t)))
            if all(groups):
                if len(groups) == 1:
                    simple.extend(groups)
                else:
                    combinations.append(tuple(re.compile(g) for g in groups))
        topics.append((name, re.compile("|".join(simple)) if simple else None, combinations))
    companies = []
    for name in config["companies"]:
        aliases = re.split(r"[()/,]", name)
        patterns = [term_pattern(s) for s in aliases if len(normalize(s)) >= 2]
        if patterns:
            companies.append((name, re.compile("|".join(patterns))))
    events = [term_pattern(t) for t in config.get("events", []) if normalize(t)]
    return topics, companies, re.compile("|".join([EVENT.pattern, *events]), re.I)


def classify(title, body, patterns):
    text = normalize(title + " " + body)
    topics, companies, events = patterns
    # Restriction terms can occur in a qualifying story. Evaluate them in context at review.
    categories = [name for name, simple, combinations in topics
                  if (simple and simple.search(text)) or
                  any(all(p.search(text) for p in group) for group in combinations)]
    if not categories or not (events.search(text) or EVENT_DETAIL.search(text)):
        return [], []
    return categories, [name for name, pattern in companies if pattern.search(text)]


def abstract(body):
    sentences = re.split(r"(?<=[.!?])\s+(?=[А-ЯA-ZЁ«“])", clean(body))
    excerpt = " ".join(sentences[:4])
    if len(excerpt) > 1500:
        excerpt = excerpt[:1499].rsplit(" ", 1)[0] + "…"
    return excerpt


def item(url, title, body, published, materials=None):
    return dict(source_url=url, title=clean(title), summary=abstract(body), published=published, materials=materials or [])


def material(base, href, kind, title):
    url = public_url(base, href)
    return {"file_url": url, "kind": kind, "title": clean(title)[:500]} if url else None


def feed(raw, base):
    root = ET.fromstring(raw.lstrip())
    local = lambda e: e.tag.split("}")[-1].lower()
    if local(root) not in ("rss", "rdf", "feed"):
        raise ValueError("ответ не является RSS/Atom")
    result = []
    for entry in root.iter():
        if local(entry) not in ("item", "entry"):
            continue
        parts = {}
        for child in entry:
            parts.setdefault(local(child), []).append(child)
        def val(k):
            return clean("".join(parts[k][0].itertext())) if k in parts else ""
        links = [e for e in parts.get("link", []) if e.get("rel", "alternate") == "alternate"]
        href = next((e.get("href") or e.text for e in links if e.get("href") or e.text), "")
        url = public_url(base, href or val("guid"))
        pub = timestamp(val("pubdate") or val("published") or val("date"))
        title = plain(val("title"))
        assets = []
        for e in entry.iter():
            kind = e.get("type", "")
            ref = e.get("url") or (e.get("href") if e.get("rel") == "enclosure" else None)
            if ref and (kind.startswith("image/") or e.get("medium") == "image" or kind == "application/pdf" or ref.lower().split("?")[0].endswith(".pdf")):
                assets.append(material(url, ref, "report" if "pdf" in kind or ".pdf" in ref.lower() else "image", title))
        body = plain(val("description") or val("summary") or val("encoded") or val("content"))
        if url and title:
            result.append(item(url, title, body, pub, [a for a in assets if a]))
    return result


def article(url):
    raw, base = download(url)
    soup = BeautifulSoup(raw, "html.parser")
    def meta(key):
        tag = soup.find("meta", property=key) or soup.find("meta", attrs={"name": key})
        return tag.get("content", "") if tag else ""
    pub = timestamp(meta("article:published_time") or meta("datePublished"))
    if not pub and urlsplit(base).hostname == "frankrg.com":
        pub = frank_dates(soup, base).get(public_url(base, base))
    title = meta("og:title")
    desc = meta("description") or meta("og:description")
    if (urlsplit(base).hostname or "").split(".")[-2:] == ["rbc", "ru"]:
        state = soup.select_one("script#__NEXT_DATA__")
        if state:
            try:
                story = json.loads(state.get_text())["props"]["pageProps"]["material"]
                if story.get("id") == urlsplit(base).path.rstrip("/").split("/")[-1]:
                    pub = timestamp(story.get("publishDate")) or pub
                    title = story.get("title") or title
                    desc = story.get("anonsText") or story.get("seoDescription") or desc
            except (KeyError, AttributeError, TypeError, ValueError):
                pass
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.get_text())
        except (ValueError, TypeError):
            continue
        nodes = data if isinstance(data, list) else [data]
        for obj in nodes:
            if not isinstance(obj, dict):
                continue
            nodes.extend(obj.get("@graph", []) if isinstance(obj.get("@graph"), list) else [])
            if "article" in str(obj.get("@type", "")).lower() or obj.get("@type") == "BlogPosting":
                title = obj.get("headline") or title
                pub = timestamp(obj.get("datePublished")) or pub
                desc = obj.get("description") or desc
    h1 = soup.find("h1")
    content = soup.find("article") or soup.find("main") or soup
    if not pub:
        date_node = soup.select_one('[itemprop="datePublished"], time.published[datetime], time[pubdate][datetime]')
        if date_node:
            pub = timestamp(date_node.get("datetime") or date_node.get("content"))
    if not desc:
        paragraphs = [p.get_text(" ", strip=True) for p in content.find_all("p")]
        desc = next((p for p in paragraphs if len(p) > 60), "")
    title = clean(title or (h1.get_text(" ", strip=True) if h1 else ""))
    assets = [material(base, a["href"], "report", a.get_text(" ", strip=True) or title)
              for a in content.select("a[href]") if re.search(r"\.pdf(?:$|[?#])", a["href"], re.I)]
    for image in content.select("figure img, article img, .article-body img"):
        link = image.get("data-src") or image.get("src")
        if link and not link.startswith("data:"):
            assets.append(material(base, link, "image", image.get("alt") or title))
    if meta("og:image"):
        assets.append(material(base, meta("og:image"), "image", title))
    return item(public_url(base, base), title, plain(desc), pub, [a for a in assets if a])


def same_site(a, b):
    return urlsplit(a).hostname.removeprefix("www.") == urlsplit(b).hostname.removeprefix("www.")


def archive_navigation(soup, base, number):
    """Find the publisher's archive and its next (older) results page."""
    archive = next_page = numbered = None
    link = soup.select_one('link[rel~="next"][href], a[rel~="next"][href]')
    candidates = ([link] if link else []) + soup.select("a[href]")
    for tag in candidates:
        url = public_url(base, tag["href"])
        if not url or not same_site(url, base) or url == base:
            continue
        label = normalize(tag.get_text(" ", strip=True) or tag.get("aria-label", ""))
        if next_page is None and (tag is link or label in {
            "следующая", "следующая страница", "далее", "раньше", "предыдущие новости",
            "показать еще", "next", "next page", "older", "older posts", "older articles", "load more"
        }):
            next_page = url
        if label == str(number + 1) and re.search(r"(?:[?&](?:page|paged|pageno|p)=|/page/)\d+", url, re.I):
            numbered = url
        if archive is None and label in {"архив новостей", "архив", "лента новостей", "все новости",
                                         "все материалы", "news archive", "all news", "latest news", "newsroom"}:
            archive = url
    return archive, next_page or numbered


def rb_card(tag, url):
    card = tag.find_parent(class_=re.compile(r"^materials-(?:item|main)__info$"))
    if card is None:
        return None
    clock = card.select_one("time[datetime]")
    match = re.fullmatch(r"(\d{1,2}) (\w+) (\d{4}) г\. (\d{1,2}):(\d\d)", clean(clock.get("datetime"))) if clock else None
    if not match:
        return None
    months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    day, month, year, hour, minute = match.groups()
    if month not in months:
        return None
    published = datetime(int(year), months.index(month)+1, int(day), int(hour), int(minute), tzinfo=MSK)
    lead = card.select_one(".materials-item__subtitle, .materials-main__subtitle")
    return item(url, tag.get_text(" ", strip=True), lead.get_text(" ", strip=True) if lead else "", published)


def frank_dates(soup, base):
    dates = {}
    for script in soup.select("script:not([src])"):
        source = script.string or ""
        pairs = re.findall(r'\bdate:"([^"]{10,40})",link:"([^"]+)"', source)
        pairs.extend((dt, href) for href, dt in re.findall(r'\blink:"([^"]+)",date:"([^"]{10,40})"', source))
        for dt, href in pairs:
            url = public_url(base, href)
            if url and same_site(url, base) and (published := timestamp(dt)):
                dates[url] = published
    return dates


def news_sitemaps(root, start, end, records, deadline, configured=(), coverage=None):
    """Use publisher-declared news maps. Ordinary sitemap lastmod is not a publication time."""
    coverage = coverage or Coverage()
    declared = list(configured)
    if not declared:
        try:
            rules, base = coverage.read(urljoin(root, "/robots.txt"), "robots.txt")
        except Exception:
            return
        declared = [public_url(base, value.strip()) for value in
                    re.findall(r"(?im)^\s*sitemap:\s*([^#\r\n]+)", rules.decode("utf-8", "replace"))]
    queue = sorted(set(filter(None, declared)), key=lambda url: "news" not in url.lower())
    seen = set()
    candidates = {}
    ns = "{http://www.google.com/schemas/sitemap-news/0.9}"
    while queue and len(seen) < 6 and monotonic() < deadline:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            raw, base = coverage.read(url, "sitemap", timeout=20)
            tree = ET.fromstring(raw)
        except Exception:
            continue
        if tree.tag.endswith("sitemapindex"):
            children = [public_url(base, t.text) for t in tree.findall("./{*}sitemap/{*}loc") if t.text]
            queue[:0] = [u for u in children if u and "news" in u.lower() and u not in seen]
            continue
        for entry in tree.findall("./{*}url"):
            source = public_url(base, entry.findtext("{*}loc"))
            if not source or not same_site(root, source):
                continue
            news = entry.find(ns + "news")
            if news is None:
                # A modification date can suggest an article to open, never date a news record.
                modified = (entry.findtext("{*}lastmod") or "")[:10]
                if (source not in records and "news" in (source + url).lower()
                        and start.date().isoformat() <= modified <= end.date().isoformat()):
                    candidates[source] = None
                continue
            published = timestamp(news.findtext(ns + "publication_date"))
            title = clean(news.findtext(ns + "title"))
            if source and same_site(root, source) and title and published and start <= published < end:
                if source not in records or not records[source]["published"]:
                    records[source] = item(source, title, "", published)
        if candidates:
            break
    links = list(candidates)[:100]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(0, len(links), 4):
            if monotonic() >= deadline:
                break
            jobs = {u:pool.submit(article, u) for u in links[i:i+4]}
            for source, job in jobs.items():
                try:
                    row = job.result()
                    if row["published"] and start <= row["published"] < end and row["title"]:
                        records[source] = row
                    elif not row["published"]:
                        coverage.gaps[source] = "sitemap: в статье нет времени первоначальной публикации"
                except Exception as exc:
                    coverage.gaps[source] = clean(exc)
                    continue


@dataclass
class Coverage:
    oldest: datetime = None
    method: str = ""
    routes: list = field(default_factory=list)
    gaps: dict = field(default_factory=dict)
    sections_at_start: set = field(default_factory=set)
    api_total: int = None

    def read(self, url, kind, sections=(), *, deadline=None, timeout=12):
        record = {"url": url, "kind": kind, "sections": list(sections)}
        self.routes.append(record)
        try:
            if deadline is not None:
                raw, base = download_feed_page(url, deadline)
            else:
                raw, base = download(url) if timeout == 12 else download(url, timeout=timeout)
        except Exception as exc:
            record["error"] = clean(exc)
            raise
        record["response_url"] = base
        return raw, base

    def observe(self, dates):
        for dt in dates:
            if dt and (self.oldest is None or dt < self.oldest):
                self.oldest = dt


def archive_records(src, start, end, root, cache, records, deadline, coverage=None):
    coverage = coverage or Coverage()
    archive = src.get("archive", {})
    page = archive.get("url", root)
    seen_pages, seen_urls, notes = set(), set(), []
    failed = undated = pages = 0
    number, total_pages = 1, 0
    pending = {}
    sections = archive.get("sections", src.get("required_sections", ["Новости"]))
    reached = False
    with ThreadPoolExecutor(max_workers=4) as pool:
        while number <= 60:
            if not page or page in seen_pages or monotonic() >= deadline:
                break
            seen_pages.add(page)
            error = None
            prefetch = pending.pop(page, None)
            for attempt in range(2):
                try:
                    if prefetch is not None and attempt == 0:
                        raw, base = prefetch.result()
                    elif page in cache:
                        raw, base = cache[page]
                        coverage.routes.append(dict(kind="архив", url=page, response_url=base, sections=sections))
                    else:
                        raw, base = coverage.read(page, "архив", sections, timeout=25)
                    error = None
                    break
                except (OSError, EOFError, IncompleteRead) as exc:
                    error = exc
                    if attempt or monotonic() >= deadline or getattr(exc, "code", 0) in (401,403,404,429):
                        break
                except ValueError as exc:
                    error = exc
                    break
            if error is not None:
                notes.append(f"страница архива {number}: {clean(error)[:60]}")
                if archive.get("numbered") and number < total_pages and len(notes) < 4:
                    number += 1
                    page = archive["url"] + "?page=" + str(number)
                    continue
                break
            soup = BeautifulSoup(raw, "html.parser")
            landing, older = archive_navigation(soup, base, number)
            if page == root and landing and not archive and not older:
                page = landing
                continue
            pages += 1
            links = {}
            content = soup.select_one("main") or soup
            frank = frank_dates(soup, base) if archive.get("cards") == "frank" else {}
            for tag in content.select(archive.get("links", "a[href]")):
                href = public_url(base, tag.get("href"))
                if (href and href not in seen_pages and href not in (older, landing)
                        and same_site(base, href) and len(urlsplit(href).path.strip("/")) >= 10
                        and len(tag.get_text(" ", strip=True)) >= 18 and not tag.find_parent(["nav","footer","header"])):
                    links[href] = None
                    if archive.get("cards") == "rb" and not records.get(href, {}).get("published"):
                        card = rb_card(tag, href)
                        if card:
                            records[href] = card
                    if href in frank and href not in records:
                        headline = tag.select_one("h2, h3, .title")
                        if headline:
                            records[href] = item(href, headline.get_text(" ", strip=True), "", frank[href])
            if archive.get("numbered") and (pager := soup.select_one("[data-num-pages]")):
                total = pager.get("data-num-pages", "")
                if total.isdigit() and number < int(total):
                    total_pages = int(total)
                    older = archive["url"] + "?page=" + str(number + 1)
                    for index in range(number + 1, min(total_pages, number + 3, 60) + 1):
                        upcoming = archive["url"] + "?page=" + str(index)
                        if upcoming not in pending:
                            pending[upcoming] = pool.submit(coverage.read, upcoming, "архив", sections, timeout=25)
            fresh = [u for u in links if u not in seen_urls and not records.get(u, {}).get("published")]
            seen_urls.update(links)
            for offset in range(0, len(fresh), 4):
                if monotonic() >= deadline:
                    for u in fresh[offset:]:
                        coverage.gaps[u] = "исчерпано время чтения архива"
                    notes.append("не все статьи страницы прочитаны за отведённое время")
                    break
                tasks = [(u, pool.submit(article,u)) for u in fresh[offset:offset+4]]
                for u, task in tasks:
                    try:
                        row = task.result()
                        if row["published"] and row["title"]:
                            records[u] = row
                        else:
                            undated += 1
                            coverage.gaps[u] = "в статье не подтверждены время публикации или заголовок"
                    except Exception as exc:
                        failed += 1
                        coverage.gaps[u] = clean(exc)
            dates = [records[u]["published"] for u in links if u in records and records[u]["published"]]
            if coverage is not None:
                coverage.observe(dates)
            ordered = archive.get("cards") in ("rb", "frank") and dates == sorted(dates, reverse=True)
            if dates and len(dates) == len(links) and (max(dates) <= start or (ordered and dates[-1] <= start)):
                reached = True
                if coverage is not None:
                    coverage.method = "архив"
                    if archive or page != root:
                        coverage.sections_at_start.update(sections)
                    else:
                        notes.append("охват разделов по ссылкам главной страницы не подтверждён")
                break
            page = older
            number += 1
        for task in pending.values():
            task.cancel()
    if not reached:
        notes.append("глубина архива до начала окна не подтверждена")
    print(f"{src['name']}: архив, страниц {pages}, " +
          ("достигнуто начало окна" if reached else "глубина не подтверждена"), flush=True)
    if failed or undated:
        notes.append(f"ошибок чтения {failed}, ссылок без даты {undated}")
    return pages, notes


def bank_archive(src, start, end, coverage=None):
    from urllib.parse import urlencode
    coverage = coverage or Coverage()
    archive = src["press_api"]
    fields = {"lang":"ru-RU", "partTitle":"Новости", "pageSize":30,
              "dateTimeFrom":start.astimezone(UTC).isoformat(), "dateTimeTo":end.astimezone(UTC).isoformat()}
    rows, notes, offset = [], [], 0
    seen_pages = set()
    for _ in range(60):
        query = archive["url"] + "?" + urlencode(dict(fields, pageOffset=offset))
        try:
            raw, _base = coverage.read(query, "API за период", src.get("required_sections", []))
        except Exception as exc:
            if offset:
                return rows, notes + ["выдача API прервана: " + clean(exc)]
            raise
        data = json.loads(raw)["response"]
        entries = data["items"]
        coverage.routes[-1]["entries"] = len(entries)
        signature = tuple((entry.get("slug"), entry.get("publishedAt")) for entry in entries)
        if signature in seen_pages:
            return rows, notes + ["API повторил уже прочитанную страницу"]
        seen_pages.add(signature)
        for entry in entries:
            if entry.get("hidden"):
                continue
            published = timestamp(entry.get("publishedAt"))
            if not published:
                notes.append("у части пресс-релизов не подтверждено время")
                coverage.gaps[public_url(archive["articles"], entry.get("slug")) or query] = notes[-1]
                continue
            if not start <= published < end:
                continue
            slug = entry.get("slug", "")
            if not re.fullmatch(r"[\w-]+", slug):
                notes.append("не подтверждён адрес пресс-релиза")
                continue
            body = plain(entry.get("textshort") or entry.get("text") or "")
            rows.append(item(public_url(archive["articles"], slug + "/"), entry["title"], body, published))
        offset += len(entries)
        if offset >= data["total"]:
            if coverage is not None:
                coverage.observe(r["published"] for r in rows)
                coverage.method = "API за период"
                coverage.api_total = data["total"]
                coverage.sections_at_start.update(src.get("required_sections", []))
            return rows, notes
        if not entries:
            break
    return rows, notes + ["не удалось дочитать выдачу пресс-центра"]


def yandex_archive(raw, base, records, coverage, start):
    soup = BeautifulSoup(raw, "html.parser")
    script = next((s.string.strip() for s in soup.select("script:not([src])")
                   if s.string and s.string.strip().startswith("Client.default(")), "")
    state, _ = json.JSONDecoder().raw_decode(script.removeprefix("Client.default("))
    news = state["page"]["news"]["list"]
    dates = []
    for card in news:
        url = public_url(base, card.get("url"))
        published = timestamp(card.get("date"))
        if not (url and same_site(base, url) and published and card.get("title")):
            continue
        records[url] = item(url, card["title"], "", published)
        dates.append(published)
    coverage.observe(dates)
    if dates and len(dates) == len(news) and dates[-1] <= start <= max(dates):
        coverage.method = "пресс-центр Яндекса"


def rbc_archive(endpoint, start, end, records, coverage, deadline, patterns, sections=()):
    cursor = int(end.timestamp())
    links, notes = {}, []
    for _ in range(60):
        if monotonic() >= deadline:
            break
        try:
            page_url = f"{endpoint}/lastDate/{cursor}/limit/50"
            raw, base = coverage.read(page_url, "архив ленты РБК", sections, deadline=deadline)
            entries = json.loads(raw)["items"]
            times = [int(entry["publish_date_t"]) for entry in entries]
            if not times or min(times) >= cursor:
                break
            for entry, stamp in zip(entries, times):
                if not start.timestamp() <= stamp < end.timestamp():
                    continue
                tag = BeautifulSoup(entry["html"], "html.parser").select_one("a[href]")
                url = public_url(base, tag["href"]) if tag else ""
                if not url:
                    notes.append("РБК: карточка без ссылки")
                    continue
                parts = urlsplit(url)
                query = "&".join(k for k in parts.query.split("&") if k != "from=newsfeed")
                links[urlunsplit(parts._replace(query=query))] = tag.get_text(" ", strip=True)
            if min(times) < start.timestamp():
                coverage.method = "архив ленты РБК"
                coverage.sections_at_start.update(sections)
                break
            # Overlap one second so stories with the same timestamp are read together.
            next_cursor = min(times) + 1
            if next_cursor >= cursor:
                break
            cursor = next_cursor
        except Exception as exc:
            notes.append("лента РБК: " + clean(exc))
            break
    if not coverage.method:
        notes.append("РБК: не достигнуто начало окна по страницам ленты")
    # The feed may promote an older article. Use the article's publication metadata.
    urls = sorted(links, key=lambda url: not classify(links[url], "", patterns)[0])
    failures = Counter()
    with ThreadPoolExecutor(max_workers=6) as pool:
        for i in range(0, len(urls), 6):
            if monotonic() >= deadline:
                notes.append(f"РБК: не прочитано статей {len(urls) - i} по лимиту времени")
                coverage.gaps.update(dict.fromkeys(urls[i:], "исчерпано время чтения РБК"))
                break
            jobs = [pool.submit(article, url) for url in urls[i:i+6]]
            for url, job in zip(urls[i:i+6], jobs):
                try:
                    row = job.result()
                    if row["title"] and row["published"]:
                        coverage.observe([row["published"]])
                        records[row["source_url"]] = row
                    else:
                        failures["без даты или заголовка"] += 1
                        coverage.gaps[url] = "без даты или заголовка"
                except Exception as exc:
                    failures[clean(exc)[:100]] += 1
                    coverage.gaps[url] = clean(exc)
    for reason, count in failures.most_common():
        notes.append(f"РБК: {reason} ({count})")
    return notes


def web_source(src, start, end, patterns, coverage=None):
    coverage = coverage or Coverage()
    records, notes, cache = {}, [], {}
    deadline = monotonic() + (360 if src.get("archive", {}).get("numbered") else 210)
    root = src["url"]
    required = src.get("required_sections", ["Новости"])
    if src.get("yandex_news"):
        try:
            cache[root] = coverage.read(root, "пресс-центр Яндекса", required)
            yandex_archive(*cache[root], records, coverage, start)
            if coverage.method:
                coverage.sections_at_start.update(required)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            notes.append("пресс-центр Яндекса: " + clean(exc)[:100])
    if src.get("press_api"):
        try:
            return bank_archive(src, start, end, coverage)
        except Exception as exc:
            notes.append("архив пресс-центра: " + clean(exc)[:75])
    feeds = list(src.get("feeds", []))
    if not feeds:
        try:
            if root not in cache:
                cache[root] = coverage.read(root, "поиск ленты")
            raw, base = cache[root]
            soup = BeautifulSoup(raw, "html.parser")
            feeds = [public_url(base, t["href"]) for t in soup.select('link[rel~="alternate"][href]')
                     if t.get("type", "").lower() in ("application/rss+xml", "application/atom+xml")]
        except Exception as exc:
            notes.append("страница источника: " + clean(exc)[:65])
    feed_coverage = []
    short_feeds = []
    for url in dict.fromkeys(filter(None, feeds)):
        feed_url = url
        sections = src.get("feed_sections", {}).get(url, [] if "required_sections" in src else required)
        pages = set()
        feed_dates = []
        while url and url not in pages and len(pages) < 32 and monotonic() < deadline:
            pages.add(url)
            try:
                raw, base = coverage.read(url, "RSS/Atom", sections, deadline=deadline)
                batch = feed(raw, base)
                coverage.routes[-1]["entries"] = len(batch)
                for row in batch:
                    previous = records.get(row["source_url"])
                    if not previous or (not previous["published"] and row["published"]):
                        records[row["source_url"]] = row
                    elif not previous["summary"]:
                        previous["summary"] = row["summary"]
                page_dates = [e["published"] for e in batch if e["published"]]
                feed_dates.extend(page_dates)
                coverage.observe(page_dates)
                # A pinned old entry at the top of an otherwise short feed does not
                # prove that pagination has crossed the beginning of the window.
                if page_dates and page_dates[-1] <= start:
                    coverage.routes[-1]["at_start"] = start <= max(feed_dates)
                    break
                xml = ET.fromstring(raw.lstrip())
                container = xml.find("channel")
                container = xml if container is None else container
                older = next((t.get("href") for t in container if t.tag.split("}")[-1] == "link"
                              and t.get("rel") == "next"), None)
                url = public_url(base,older) if older else None
            except Exception as exc:
                coverage.routes[-1]["error"] = clean(exc)
                notes.append("RSS: " + clean(exc)[:70])
                break
        feed_coverage.append(bool(feed_dates and feed_dates[-1] <= start <= max(feed_dates)))
        if feed_coverage[-1]:
            coverage.sections_at_start.update(sections)
        if feed_dates and not feed_coverage[-1]:
            reason = "лента устарела" if max(feed_dates) < start else "лента короче окна"
            short_feeds.append(f"{reason} ({feed_url})")
    if any(feed_coverage):
        coverage.method = "RSS/Atom"
    if not set(required).issubset(coverage.sections_at_start) and src.get("rbc_archive"):
        notes.extend(rbc_archive(src["rbc_archive"], start, end, records, coverage, deadline, patterns, required))
    if not set(required).issubset(coverage.sections_at_start) or any(not e["published"] for e in records.values()):
        pages, gaps = archive_records(src, start, end, root, cache, records, deadline, coverage)
        if gaps:
            budget = 120 if src.get("sitemaps") else 30
            news_sitemaps(root, start, end, records, monotonic() + budget, src.get("sitemaps", []), coverage)
        notes.extend(gaps)
        if gaps:
            notes.insert(0, f"архив: просмотрено страниц {pages}")
    if not set(required).issubset(coverage.sections_at_start):
        notes.extend(short_feeds)
    entries = list(records.values())
    if not entries and notes:
        raise ValueError("; ".join(notes))

    # Give newly discovered sitemap links time for article metadata even after a slow archive.
    deadline = max(deadline, monotonic() + 30)

    # Some Atom feeds have only an updated timestamp. Verify the publication date on the article itself.
    missing = [e for e in entries if not e["published"]]
    for e in missing:
        if monotonic() > deadline:
            break
        try:
            details = article(e["source_url"])
            e["published"] = details["published"]
            e["summary"] = e["summary"] or details["summary"]
            e["materials"].extend(details["materials"])
        except Exception:
            pass
    dated = [e for e in entries if e["published"]]
    if not dated:
        coverage.gaps.update({r["source_url"]: "нет подтверждённого времени" for r in entries})
        raise ValueError("; ".join(["нет подтверждённых дат публикации", *notes]))
    coverage.observe(e["published"] for e in dated)
    if len(dated) < len(entries):
        notes.append(f"без даты пропущено {len(entries)-len(dated)}")
        coverage.gaps.update({r["source_url"]: "нет подтверждённого времени" for r in entries if not r["published"]})
    if not coverage.method and min(e["published"] for e in dated) > start:
        notes.append("доступная выдача начинается позже начала окна")
    dated_archive = coverage.method == "архив" and src.get("archive", {}).get("cards") in ("rb", "frank")
    if max(e["published"] for e in dated) < start and not dated_archive:
        notes.append("самая свежая доступная публикация старше окна")
    in_window = [e for e in dated if start <= e["published"] < end]
    in_window.sort(key=lambda e: not bool(classify(e["title"], e["summary"], patterns)[0]))
    for e in in_window:
        if monotonic() > deadline:
            notes.append("исчерпано время на дополнительное чтение статей")
            break
        if not e["summary"] or (not e["materials"] and classify(e["title"], e["summary"], patterns)[0]):
            try:
                details = article(e["source_url"])
                e["summary"] = e["summary"] or details["summary"]
                e["materials"].extend(details["materials"])
            except Exception:
                notes.append("страница статьи недоступна")
            if not e["summary"]:
                notes.append("часть публикаций без доступного описания")
                coverage.gaps[e["source_url"]] = "нет доступного описания"
    return in_window, notes


def article_links(body, post_url):
    """Extract targets hidden under anchor labels without following arbitrary links."""
    links = {}
    for a in body.select("a[href]"):
        url = public_url(post_url, a["href"])
        if not url or len(url) > 2048 or urlsplit(url).hostname in ("t.me", "telegram.me"):
            continue
        path = urlsplit(url).path
        if (path == "/" and not urlsplit(url).query) or re.search(r"\.(?:pdf|jpe?g|png|gif|zip|mp4)$", path, re.I):
            continue
        links[url] = None
    return list(links)


def telegram_source(src, start, end, coverage=None):
    coverage = coverage or Coverage()
    url, handle = src["url"], src["url"].rstrip("/").split("/")[-1]
    entries, visited, notes = [], set(), []
    ordinary_before = set()
    sections = src.get("required_sections", ["Посты канала"])
    deadline = monotonic() + 210
    for _ in range(64):
        if monotonic() >= deadline:
            notes.append("исчерпано время чтения истории канала")
            break
        try:
            raw, base = coverage.read(url, "Telegram", sections, deadline=deadline)
        except Exception as exc:
            if not visited:
                raise
            notes.append("следующая страница канала: " + clean(exc))
            break
        soup = BeautifulSoup(raw, "html.parser")
        messages = soup.select(".tgme_widget_message[data-post]")
        coverage.routes[-1]["entries"] = len(messages)
        if not messages:
            if not visited:
                raise ValueError("публичная история канала недоступна")
            notes.append("следующая страница истории канала недоступна")
            break
        dates = []
        for msg in messages:
            post = msg.get("data-post", "")
            if not re.fullmatch(re.escape(handle) + r"/\d+", post, re.I):
                continue
            dt = msg.select_one("a.tgme_widget_message_date time[datetime]")
            published = timestamp(dt.get("datetime")) if dt else None
            if not published:
                notes.append("пост без подтверждённого времени")
                coverage.gaps["https://t.me/" + post] = notes[-1]
                continue
            dates.append(published)
            if published <= start and not (msg.select_one('[class*="pinned"]') or
                                           msg.find_parent(class_=re.compile("pinned")) or
                                           any("pinned" in cl for cl in msg.get("class", []))):
                ordinary_before.add(post)
            if start <= published < end:
                body = msg.select_one(".tgme_widget_message_text")
                if body is None:
                    notes.append("пост без доступного текста для отбора")
                    coverage.gaps["https://t.me/" + post] = notes[-1]
                    continue
                for br in body.find_all("br"):
                    br.replace_with("\n")
                lines = [clean(s) for s in body.get_text().splitlines() if clean(s)]
                if not lines:
                    continue
                title = lines[0].split(". ")[0] if len(lines[0]) > 450 else lines[0]
                post_url = "https://t.me/" + post
                assets = [material(post_url, a["href"], "report", a.get_text(" ", strip=True) or title)
                          for a in body.select("a[href]") if re.search(r"\.pdf(?:$|[?#])",a["href"],re.I)]
                for photo in msg.select(".tgme_widget_message_photo_wrap"):
                    match = re.search(r"""url\(\s*['"]?([^'")]+)""", photo.get("style", ""))
                    image = material(post_url, match[1], "image", title) if match else None
                    assets.append(image or {"kind":"image", "file_url":None, "title":title[:500]})
                row = item(post_url, title, " ".join(lines), published, [a for a in assets if a])
                row["source_links"] = article_links(body, post_url)
                entries.append(row)
        if not dates:
            if not visited:
                raise ValueError("канал или даты постов не подтверждены")
            notes.append("даты постов следующей страницы не подтверждены")
            break
        coverage.observe(dates)
        if len(ordinary_before) >= 2:
            coverage.method = "история канала"
            coverage.routes[-1]["at_start"] = True
            coverage.sections_at_start.update(sections)
            break
        older = soup.select_one("a.tme_messages_more[data-before]")
        if not older:
            notes.append("последовательность обычных постов до начала окна не подтверждена")
            break
        before = older["data-before"]
        if not before.isdigit() or before in visited:
            notes.append("не удалось продолжить историю канала")
            break
        visited.add(before)
        url = src["url"] + "?before=" + before
    else:
        notes.append("история длиннее 64 страниц, часть окна не проверена")
    return entries, notes


def scan(src, start, end, patterns):
    coverage = Coverage()
    if not src["url"]:
        return [], "пропуск", src["note"], coverage
    try:
        entries, notes = (telegram_source(src, start, end, coverage) if src["group"] == "tg"
                          else web_source(src, start, end, patterns, coverage))
        missing_sections = set(src.get("required_sections", [])) - coverage.sections_at_start
        if missing_sections:
            notes.append("не подтверждены разделы за всё окно: " + ", ".join(sorted(missing_sections)))
        chosen = []
        for e in entries:
            categories, names = classify(e["title"], e["summary"], patterns)
            if not categories or not e["summary"] or not 0 < len(e["title"]) <= 1000 or len(e["source_url"]) > 2048:
                continue
            e["companies"] = " / ".join(names)[:1000]
            e["category"] = " / ".join(categories)[:1000]
            e["published_at"] = e.pop("published").isoformat()
            e["materials"] = list({(a["kind"], a["file_url"]): a for a in e["materials"]
                                   if not a["file_url"] or len(a["file_url"]) <= 2048}.values())[:4]
            chosen.append(e)
        chosen = list({row["source_url"]: row for row in chosen}.values())
        if coverage.gaps and not notes:
            notes.append("ссылки на пропущенные публикации приведены в отчёте")
        return chosen, "частично" if notes or not coverage.method else "проверен", "; ".join(dict.fromkeys(notes)), coverage
    except Exception as exc:
        return [], "ошибка", clean(exc), coverage


def collect(day, anchor, output, only, coverage_file=None):
    from project_rules import ProjectRules
    rules = ProjectRules()
    config = rules.search_config(json.loads(CONFIG.read_text(encoding="utf-8")))
    start, end = window(day, anchor)
    patterns = matchers(config)
    sources = [s for s in config["sources"] if not only or s["name"] in only]
    if not sources:
        raise ValueError("Источники для проверки не выбраны")
    all_items, coverage = {}, []
    with ThreadPoolExecutor(max_workers=8) as pool:
        reports = pool.map(lambda src: scan(src, start, end, patterns), sources)
        for src, (items, status, detail, depth) in zip(sources, reports):
            coverage.append(dict(name=src["name"], url=src["url"], group=src["group"], status=status,
                                 candidates=len(items), reason=detail, boundary_method=depth.method or None,
                                 required_sections=src.get("required_sections", []),
                                 sections_at_start=sorted(depth.sections_at_start), routes=depth.routes,
                                 publication_gaps=depth.gaps, api_total=depth.api_total,
                                 oldest_seen=depth.oldest.astimezone(MSK).isoformat() if depth.oldest else None))
            for obj in items:
                all_items.setdefault(obj["source_url"], obj)
    totals = Counter(r["status"] for r in coverage)
    reached = sum(bool(r["boundary_method"]) for r in coverage)
    report = [f"Окно МСК: {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} (правая граница исключена).",
              f"Кандидатов: {len(all_items)}. Источники: {dict(totals)}.",
              f"Начало окна достигнуто у {reached} из {len(coverage)} площадок. Полностью проверено: {totals['проверен']}.",
              "", "| Источник | Результат | До начала окна | Самая ранняя дата, МСК | Кандидаты | Примечание |","|---|---|---|---|---:|---|"]
    for row in coverage:
        name = row["name"] + (" (Telegram)" if row["group"] == "tg" else "")
        status, count, detail = row["status"], row["candidates"], row["reason"]
        # Public network errors are untrusted text; escape them in the Actions summary.
        safe = escape(detail).replace("|", " ").replace("[","(").replace("]",")")
        oldest = (row["oldest_seen"] or "—")[:16].replace("T", " ")
        method = row["boundary_method"] or "не подтверждено"
        report.append(f"| {name} | {status} | {method} | {oldest} | {count} | {safe} |")
    print("\n".join(report))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("\n".join(report) + "\n")
    output.write_text(json.dumps({"rules_sha256":rules.version,"window_end":end.astimezone(UTC).isoformat(),"coverage":coverage,"items":list(all_items.values())},
                                ensure_ascii=False),encoding="utf-8")
    if coverage_file:
        audit = {"rules_sha256": rules.version, "window_start": start.isoformat(), "window_end": end.isoformat(),
                 "candidates": len(all_items), "coverage": coverage}
        coverage_file.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    if totals["проверен"] + totals["частично"] == 0:
        raise RuntimeError("Все источники недоступны. Сбор не подтверждён.")


def store_file(path, verify_urls=None):
    data = json.loads(path.read_text(encoding="utf-8"))
    return store_items(data["window_end"], data["items"], verify_urls)


def store_items(window_end, items, verify_urls=None):
    import http.client
    token = os.environ["REVIEW_DISPATCH_KEY"]
    requested = set(os.getenv("VERIFY_URLS", "").split() if verify_urls is None else verify_urls)
    confirmed = set()
    # Isolate requested records so D1's counters identify the exact URL.
    regular = [row for row in items if row["source_url"] not in requested]
    groups = [regular[i:i + 6] for i in range(0, len(regular), 6)]
    groups.extend([row] for row in items if row["source_url"] in requested)
    counts = Counter()
    # An empty valid window still verifies Worker authentication and D1 connectivity.
    for group in groups or [[]]:
        chunk = {"window_end":window_end, "items":group}
        for attempt in range(3):
            conn = http.client.HTTPSConnection(urlsplit(WORKER).hostname, timeout=60)
            try:
                conn.request("POST","/collect",json.dumps(chunk,ensure_ascii=False).encode(),
                             {"Content-Type":"application/json","Authorization":"Bearer "+token,"User-Agent":AGENT})
                response = conn.getresponse()
                raw = response.read()
                if response.status == 200:
                    result = json.loads(raw)
                    if result["inserted"] + result["existing"] != len(group):
                        raise ValueError("D1 не подтвердил все записи пакета")
                    counts.update(result)
                    if len(group) == 1 and group[0]["source_url"] in requested:
                        url = group[0]["source_url"]
                        confirmed.add(url)
                        print(f"D1 | {url} | " + ("добавлена" if result["inserted"] else "уже сохранена"), flush=True)
                    break
                if response.status not in (429,500,502,503,504):
                    raise ValueError(f"Worker HTTP {response.status}: {raw[:250].decode(errors='replace')}")
                raise OSError(f"Worker HTTP {response.status}")
            except (OSError,http.client.HTTPException):
                if attempt == 2:
                    raise
                from time import sleep
                sleep(2 ** attempt)
            finally:
                conn.close()
    line = f"D1: новых публикаций {counts['inserted']}, уже в реестре {counts['existing']}, новых материалов {counts['materials']}."
    print(line)
    for url in sorted(requested - confirmed):
        print(f"Сбор не передал в D1 указанный URL: {url}")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as stream:
            stream.write("\n"+line+"\n")
    if requested - confirmed:
        raise RuntimeError("D1 не подтвердила все контрольные URL за указанное окно")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["collect","store"])
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--anchor", type=datetime.fromisoformat)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--source",action="append")
    parser.add_argument("--coverage-file", type=Path)
    args = parser.parse_args()
    if args.action == "collect":
        collect(args.date,args.anchor,args.file,args.source,args.coverage_file)
    else:
        store_file(args.file)
