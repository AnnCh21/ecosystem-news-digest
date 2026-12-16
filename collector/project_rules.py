"""Resolve the checked-out project instructions and search catalogues at runtime."""
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
STAGES = ("news-search", "news-qualification", "news-review-card", "news-digest", "news-feature-post")
LINK = re.compile(r"\[[^\]\n]+\]\((?:<([^>]+)>|([^\s)]+))\)")


def linked_files(path, root):
    for match in LINK.finditer(path.read_text(encoding="utf-8-sig")):
        target = (match[1] or match[2]).split("#")[0]
        if not target or urlsplit(target).scheme:
            continue
        linked = (path.parent / target).resolve()
        if not linked.is_relative_to(root) or not linked.exists():
            raise ValueError(f"Недоступная ссылка в {path.name}: {target}")
        yield linked


def spreadsheet(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        return {sheet.title: [list(row) for row in sheet.values if any(row)] for sheet in book}
    finally:
        book.close()


class ProjectRules:
    def __init__(self, root=ROOT):
        self.root = root.resolve()
        router = self.root / "AGENTS.md"
        links = list(linked_files(router, self.root))
        main, = [p for p in links if p.name.lower() == "agents.md"]
        self.library, = [p for p in links if p.is_dir()]
        self.skills = {p.parent.name: p for p in links if p.name == "SKILL.md"}
        if set(self.skills) != set(STAGES):
            raise ValueError("Проверьте ссылки на пять этапов в AGENTS.md")
        self.references = {k: list(linked_files(p, self.root)) for k, p in self.skills.items()}
        self.workbook, = [p for p in self.references["news-search"] if p.suffix == ".xlsx"]
        self.sheets = spreadsheet(self.workbook)
        self.documents = {}
        for path in {router, main, *self.skills.values(), *(p for refs in self.references.values() for p in refs)}:
            self.documents[path] = (json.dumps(self.sheets, ensure_ascii=False) if path == self.workbook
                                    else path.read_text(encoding="utf-8-sig"))
        self.common = [router, main]
        self.largest_companies = list(dict.fromkeys(
            row[0] for row in self.table("Список компаний.md") if row[0]))
        if not self.largest_companies:
            raise ValueError("Пустой первый столбец списка компаний")
        self.spec, = [p for p in self.documents if p.name.startswith("ТЗ ") and p.suffix == ".md"]
        self.common.append(self.spec)
        digest = hashlib.sha256()
        for path, content in sorted(self.documents.items()):
            digest.update(path.relative_to(self.root).as_posix().encode() + b"\0" + content.encode() + b"\0")
        self.version = digest.hexdigest()

    def instructions(self, stage):
        paths = dict.fromkeys([*self.common, self.skills[stage], *self.references[stage]])
        parts = []
        for path in paths:
            content = self.documents[path]
            if path == self.spec:
                # The maintained catalogues are loaded from the individual skill links.
                content = content.split("\n## Приложение 1.", 1)[0]
            parts.append(f"# {path.relative_to(self.root).as_posix()}\n{content}")
        if stage in ("news-search", "news-qualification"):
            parts.append("Крупнейшие компании (только первый столбец, без сокращения общего охвата): "
                         + json.dumps(self.largest_companies, ensure_ascii=False))
        return "\n\n".join(parts)

    def table(self, filename):
        lines = self.documents[self.library / filename].splitlines()
        rows = [line.strip().strip("|").split("|") for line in lines if line.strip().startswith("|")]
        if len(rows) < 3 or len(rows[0]) != 3 or any(len(row) > 3 for row in rows):
            raise ValueError(f"Ожидается таблица из трёх колонок: {filename}")
        return [[v.strip() for v in row] + [""] * (3 - len(row)) for row in rows[2:]]

    def event_types(self):
        doc = self.documents[self.library / "Направления инфоповодов новостей.md"]
        entries = re.findall(r"(?m)^\|\s*2\.(\d+)\s*\|\s*([^|\n]+?)\s*\|\s*$", doc.split("## 4.", 1)[-1])
        if [int(i) for i, _ in entries] != list(range(1, 16)):
            raise ValueError("Проверьте раздел 4 справочника направлений инфоповодов")
        return [name for _, name in entries]

    def search_config(self, technical):
        companies = list(dict.fromkeys(v for row in self.table("Список компаний.md") for v in row if v))
        routes = {(s["group"], s["name"].casefold()): s for s in technical["sources"]}
        sources = []
        for row in self.table("Список источников.md"):
            for group, cell in zip(("ru", "world", "tg"), row):
                if not cell:
                    continue
                link = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", cell)
                name = link[1] if link else cell
                saved = routes.get((group, name.casefold()), {})
                address = link[2] if link else saved.get("url")
                if group == "tg" and name.startswith("@") and not address:
                    address = "https://t.me/s/" + name[1:]
                # Archive and RSS settings belong to the publisher at their original address.
                src = dict(saved) if address == saved.get("url") else {}
                src.update(name=name, group=group, url=address, note=src.get("note") or "Нет подтверждённого адреса")
                sources.append(src)
        known = {s["url"] for s in sources}
        sources.extend(s for s in routes.values() if s.get("publisher_reference") and s["url"] not in known)
        topics, events = {}, []
        rows = iter(self.sheets["Словарь"])
        header = next(row for row in rows if "Ключ или запрос" in row)
        for row in rows:
            entry = dict(zip(header, row))
            key, topic = entry.get("Ключ или запрос"), entry.get("Тема")
            if not key or not topic:
                continue
            if entry["Тип записи"] == "Слово инфоповода":
                events.append(key)
            elif entry["Тип записи"] in {"Ключ", "Связка", "Запрос по архивам",
                                          "Пример связки", "Пример из пояснения", "Пример запроса"}:
                topics.setdefault(topic, []).append(key)
        if not (companies and sources and topics and events):
            raise ValueError("Пустой справочник сбора")
        return dict(sources=sources, companies=companies, largest_companies=self.largest_companies,
                    topics=topics, events=events)
