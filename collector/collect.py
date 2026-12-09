"""Collect source-backed candidates for a closed Moscow-day window."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
CONFIG = Path(__file__).with_name("monitoring.json")
WORKER = "https://news-digest-ecosystem-bot.news-digest-ecosystem.workers.dev/collect"
MAX_BYTES = 4_000_000
AGENT = "EcosystemNewsCollector/1.0 (daily public news monitoring)"
EVENT = re.compile(r"запус|запуст|запущ|внедр|пилот|исследова|представ|разраб|партнер|сотруднич|договор|тестир|начал|ввел|появ|обнов|расшир|разреш|подключ|выпуст|итог|результат|вырос|рост|сниз|сделк|приобр|одобр|принял|объяв|патент|launch|partner|research|roll.?out|introduc|unveil|acquir|pilot|report|announc|expand|growth|release|adopt|trial|deploy|approv", re.I)
EXCLUDE = re.compile(r"промокод|прогноз(?:ы|а)? (?:по )?(?:ввп|инфляци)|рекламн[а-я]+ кампани|promo code", re.I)


def window(day=None, anchor=None):
    now = datetime.now(UTC)
    ref = anchor or now
    local = ref.astimezone(MSK)
    end = datetime.combine(day or local.date(), time(14, 50), MSK)
    if day is None and end > local:
        end -= timedelta(days=1)
    if end > now:
        raise ValueError("Окно ещё не закончилось в 14:50 МСК")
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


def download(url):
    req = Request(public_url(url, url), headers={"User-Agent": AGENT, "Accept": "*/*"})
    with build_opener(PublicRedirect()).open(req, timeout=9) as response:
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("превышен лимит размера страницы")
        return raw, response.geturl()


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
        if re.fullmatch(r"[а-я]{5,}", word):
            root = re.sub(r"(?:иями|ами|ого|ему|ая|ой|ый|ые|ие|ую|ия|ие|ий|ых|ах|ов|а|я|ы|и|у|е)$", "", word)
            parts.append(re.escape(root) + "[а-я]*")
        else:
            parts.append(re.escape(word))
    return r"\b" + " ".join(parts) + r"\b"


def matchers(config):
    topics = [(name, re.compile("|".join(term_pattern(t) for t in terms if normalize(t))))
              for name, terms in config["topics"].items() if terms]
    companies = []
    for name in config["companies"]:
        aliases = re.split(r"[()/,]", name)
        patterns = [term_pattern(s) for s in aliases if len(normalize(s)) >= 2]
        if patterns:
            companies.append((name, re.compile("|".join(patterns))))
    return topics, companies


def classify(title, body, patterns):
    text = normalize(title + " " + body)
    if EXCLUDE.search(text) or not EVENT.search(text):
        return [], []
    topics, companies = patterns
    categories = [name for name, pattern in topics if pattern.search(text)]
    if not categories:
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
    root = ET.fromstring(raw)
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
    title = meta("og:title")
    desc = meta("description") or meta("og:description")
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
        date_node = content.select_one('[itemprop="datePublished"], article time[datetime]')
        if date_node:
            pub = timestamp(date_node.get("datetime") or date_node.get("content"))
    if not desc:
        paragraphs = [p.get_text(" ", strip=True) for p in content.find_all("p")]
        desc = next((p for p in paragraphs if len(p) > 60), "")
    title = clean(title or (h1.get_text(" ", strip=True) if h1 else ""))
    assets = [material(base, a["href"], "report", a.get_text(" ", strip=True) or title)
              for a in content.select("a[href]") if re.search(r"\.pdf(?:$|[?#])", a["href"], re.I)]
    if meta("og:image"):
        assets.append(material(base, meta("og:image"), "image", title))
    return item(public_url(base, base), title, plain(desc), pub, [a for a in assets if a])


def same_site(a, b):
    return urlsplit(a).hostname.removeprefix("www.") == urlsplit(b).hostname.removeprefix("www.")


def web_source(src, start, end, patterns):
    entries, notes = [], []
    deadline = monotonic() + 130
    for url in src.get("feeds", []):
        try:
            raw, base = download(url)
            entries.extend(feed(raw, base))
        except Exception as exc:
            notes.append("RSS: " + str(exc)[:90])
    if not entries:
        raw, base = download(src["url"])
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup.select('link[rel~="alternate"][href]'):
            if tag.get("type", "").lower() not in ("application/rss+xml", "application/atom+xml"):
                continue
            href = public_url(base, tag["href"])
            if not href:
                continue
            try:
                data, resolved = download(href)
                entries.extend(feed(data, resolved))
                if entries:
                    break
            except Exception as exc:
                notes.append("RSS: " + str(exc)[:90])
        if not entries:
            # Read dated articles linked by the publisher; never use a section page's update time.
            links = []
            for tag in soup.select("a[href]"):
                href = public_url(base, tag["href"])
                if (href and href != base and same_site(base, href) and len(tag.get_text(" ", strip=True)) >= 24
                    and len(urlsplit(href).path.strip("/")) >= 10 and href not in links):
                    links.append(href)
            failures = 0
            checked = 0
            for href in links[:12]:
                if monotonic() > deadline:
                    break
                checked += 1
                try:
                    record = article(href)
                    if record["published"] and record["title"]:
                        entries.append(record)
                except Exception:
                    failures += 1
            notes.append(f"HTML: проверено {checked} ссылок из {len(links)}, ошибок {failures}")
            if not entries:
                raise ValueError("не найдены статьи с датой публикации и часовым поясом")
    # Some Atom feeds have only an updated timestamp. Verify the publication date on the article itself.
    missing = [e for e in entries if not e["published"]]
    for e in missing[:12]:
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
        raise ValueError("нет подтверждённых дат публикации")
    if len(dated) < len(entries):
        notes.append(f"без даты пропущено {len(entries)-len(dated)}")
    if min(e["published"] for e in dated) > start:
        notes.append("доступная выдача начинается позже начала окна")
    if max(e["published"] for e in dated) < start:
        notes.append("самая свежая доступная публикация старше окна")
    in_window = [e for e in dated if start <= e["published"] < end]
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
    return in_window, notes


def telegram_source(src, start, end):
    url, handle = src["url"], src["url"].rstrip("/").split("/")[-1]
    entries, visited, notes = [], set(), []
    for _ in range(16):
        raw, base = download(url)
        soup = BeautifulSoup(raw, "html.parser")
        messages = soup.select(".tgme_widget_message[data-post]")
        if not messages:
            raise ValueError("публичная история канала недоступна")
        dates = []
        for msg in messages:
            post = msg.get("data-post", "")
            if not re.fullmatch(re.escape(handle) + r"/\d+", post, re.I):
                continue
            dt = msg.select_one("a.tgme_widget_message_date time[datetime]")
            published = timestamp(dt.get("datetime")) if dt else None
            if not published:
                continue
            dates.append(published)
            if start <= published < end:
                body = msg.select_one(".tgme_widget_message_text")
                if body is None:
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
                if msg.select_one(".tgme_widget_message_photo_wrap"):
                    assets.append({"kind":"image", "file_url":None, "title":title[:500]})
                entries.append(item(post_url, title, " ".join(lines), published, [a for a in assets if a]))
        if not dates:
            raise ValueError("канал или даты постов не подтверждены")
        if min(dates) <= start:
            break
        older = soup.select_one("a.tme_messages_more[data-before]")
        if not older:
            break
        before = older["data-before"]
        if not before.isdigit() or before in visited:
            notes.append("не удалось продолжить историю канала")
            break
        visited.add(before)
        url = src["url"] + "?before=" + before
    else:
        notes.append("история длиннее 16 страниц, часть окна не проверена")
    return entries, notes


def scan(src, start, end, patterns):
    if not src["url"]:
        return [], "пропуск", src["note"]
    try:
        entries, notes = (telegram_source(src, start, end) if src["group"] == "tg"
                          else web_source(src, start, end, patterns))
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
        return chosen, "частично" if notes else "проверен", "; ".join(dict.fromkeys(notes))[:240]
    except Exception as exc:
        return [], "ошибка", clean(exc)[:180]


def collect(day, anchor, output, only):
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    start, end = window(day, anchor)
    patterns = matchers(config)
    sources = [s for s in config["sources"] if not only or s["name"] in only]
    if not sources:
        raise ValueError("Источники для проверки не выбраны")
    all_items, coverage = {}, []
    with ThreadPoolExecutor(max_workers=8) as pool:
        reports = pool.map(lambda src: scan(src, start, end, patterns), sources)
        for src, (items, status, detail) in zip(sources, reports):
            coverage.append((src["name"],status,len(items),detail))
            for obj in items:
                all_items.setdefault(obj["source_url"], obj)
    totals = Counter(r[1] for r in coverage)
    report = [f"Окно МСК: {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M} (правая граница исключена).",
              f"Кандидатов: {len(all_items)}. Источники: {dict(totals)}.",
              "", "| Источник | Результат | Кандидаты | Примечание |","|---|---|---:|---|"]
    for name, status, count, detail in coverage:
        # Public network errors are untrusted text; escape them in the Actions summary.
        safe = escape(detail).replace("|", " ").replace("[","(").replace("]",")")
        report.append(f"| {name} | {status} | {count} | {safe} |")
    print(report[0], report[1], sep="\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("\n".join(report) + "\n")
    output.write_text(json.dumps({"window_end":end.astimezone(UTC).isoformat(),"items":list(all_items.values())},
                                ensure_ascii=False),encoding="utf-8")
    if totals["проверен"] + totals["частично"] == 0:
        raise RuntimeError("Все источники недоступны. Сбор не подтверждён.")


def store_file(path):
    import http.client
    data = json.loads(path.read_text(encoding="utf-8"))
    token = os.environ["REVIEW_DISPATCH_KEY"]
    items = data["items"]
    counts = Counter()
    # An empty valid window still verifies Worker authentication and D1 connectivity.
    for i in range(0, max(len(items), 1), 6):
        chunk = {"window_end":data["window_end"], "items":items[i:i + 6]}
        for attempt in range(3):
            conn = http.client.HTTPSConnection(urlsplit(WORKER).hostname, timeout=60)
            try:
                conn.request("POST","/collect",json.dumps(chunk,ensure_ascii=False).encode(),
                             {"Content-Type":"application/json","Authorization":"Bearer "+token,"User-Agent":AGENT})
                response = conn.getresponse()
                raw = response.read()
                if response.status == 200:
                    counts.update(json.loads(raw))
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
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as stream:
            stream.write("\n"+line+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["collect","store"])
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--anchor", type=datetime.fromisoformat)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--source",action="append")
    args = parser.parse_args()
    if args.action == "collect":
        collect(args.date,args.anchor,args.file,args.source)
    else:
        store_file(args.file)
