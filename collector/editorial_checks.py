"""Independent checks before assigning review dates or sending Telegram cards."""
from collections import Counter, defaultdict
from itertools import combinations
import re
from urllib.parse import urlsplit

from collect import public_url


def mirror_key(url):
    """Only collapse dated CNews article paths, never sites generally or content parameters."""
    url = public_url(url, url) if url else ""
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path.rstrip("/")
    if ((host == "cnews.ru" or host.endswith(".cnews.ru")) and not parts.query
            and re.fullmatch(r"/news/(?:line|top)/\d{4}-\d{2}-\d{2}_[^/]+", path)):
        return path
    return None


def split_mirrors(pending):
    representatives, mirrors, by_path = [], {}, {}
    for row in pending:
        key = mirror_key(row.get("source_url"))
        if key and key in by_path:
            mirrors[row["news_id"]] = by_path[key]
        else:
            representatives.append(row)
            if key:
                by_path[key] = row["news_id"]
    return representatives, mirrors


def archive_mirrors(primary, archive):
    saved = {}
    for row in archive:
        path = mirror_key(row.get("source_url"))
        if path:
            saved.setdefault(path, row["news_id"])
    return {row["news_id"]: saved[path] for row in primary
            if (path := mirror_key(row["source_url"])) in saved}


def signals(row):
    def norm(text):
        return re.sub(r"[^а-яёa-z0-9]", "", text.casefold().replace("ё", "е"))
    companies = {norm(c) for c in re.split("[,;/]", row.get("companies") or "")}
    companies -= {"", "банк", "участник", "россия", "компания", "сми"}
    text = " ".join([row.get("title") or "", *row.get("other_titles", [])])
    tokens = re.findall(r"[a-zа-я0-9]+", text.casefold().replace("ё", "е"))
    words = {w[:6] for w in tokens if len(w) >= 3 and w[:6] not in
             {"банк", "банка", "для", "как", "что", "запуст", "новый", "новая", "предст", "россии"}}
    # Reprints may use completely different titles. A shared subject and distinctive
    # details from both checked summaries still warrant a comparison.
    details = {w[:7] for w in re.findall(r"[a-zа-я0-9]{5,}", (row.get("summary") or "").casefold().replace("ё", "е"))}
    return companies, words, details


def similar(left, right):
    companies, words, details = left
    other, tokens, context = right
    overlap = len(words & tokens)
    return (overlap >= 3 or (bool(companies & other) and (overlap >= 1 or len(details & context) >= 3))
            or (overlap >= 2 and overlap * 2 >= min(len(words), len(tokens))))


def pairs_to_check(rows, history=None):
    items = [(r, signals(r)) for r in rows]
    if history is None:
        pairs = combinations(items, 2)
    else:
        archive = [(r, signals(r)) for r in history]
        pairs = ((a, b) for a in items for b in archive)
    for (a, left), (b, right) in pairs:
        if similar(left, right):
            yield a, b


def compare_pairs(editor, review_batch, pairs, *, archive=False):
    """Ask for an explicit decision on each suspicious pair, including missed singles."""
    task = (
        'Независимо перепроверь каждую пару по фактам шага 2. В паре left и right два источника. '
        'Верни {"rows":[{"news_id":"ID пары","result":"same|different|unknown",'
        '"main":"left|right","reason":"общий факт или конкретное различие"}]}. '
        'Если стадия, объект и действие те же, дополнительные цифры, список стран или подробность '
        'внедрения не создают нового события. Разные запуски или подтверждённый переход от плана '
        'к запуску разделяй. При нехватке данных верни unknown. Для same выбери лучший источник, '
        'предпочти is_original=true. Для different и unknown поле main оставь пустым.')
    if archive:
        task += ' Правая запись уже в архиве. При совпадении всегда main=right.'
    if pairs:
        print(f"Пары для контрольной сверки ({'архив' if archive else 'выпуск'}): {len(pairs)}.", flush=True)
    for start in range(0, len(pairs), 10):
        batch = pairs[start:start + 10]
        rows = [dict(news_id=f"pair{i}", left=a, right=b) for i, (a, b) in enumerate(batch)]
        def validate(item):
            if (item.get("result") not in ("same", "different", "unknown")
                    or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                    or len(item["reason"]) > 1000):
                raise ValueError("Не подтверждено различие или совпадение событий")
            if item["result"] == "same":
                if item.get("main") not in ("left", "right") or (archive and item["main"] != "right"):
                    raise ValueError("Не определён основной источник")
        answers = review_batch(editor, "news-qualification", "контроль совпадений", task,
                               rows, field="pairs", validate=validate, defer=lambda *_: None)
        for row in rows:
            result = answers.get(row["news_id"], {})
            yield row["left"]["news_id"], row["right"]["news_id"], result


def reconcile(editor, review_batch, mentions, assignments, defer):
    """Merge only confirmed matches. Never publish a component with conflicting evidence."""
    roots = {r["news_id"]: dict(r, other_titles=[]) for r in mentions
             if assignments[r["news_id"]][0] == r["news_id"]}
    for row in mentions:
        key = row["news_id"]
        main = assignments[key][0]
        if main != key:
            roots[main]["other_titles"].append(row["title"])
    pairs = list(pairs_to_check(roots.values()))
    parents = {k: k for k in roots}
    votes = Counter()
    reasons, different, uncertain = {}, [], set()
    def root(key):
        while parents[key] != key:
            key = parents[key]
        return key
    for a, b, result in compare_pairs(editor, review_batch, pairs):
        if result.get("result") == "same":
            parents[root(b)] = root(a)
            winner = a if result["main"] == "left" else b
            votes[winner] += 1
            reasons[a] = reasons[b] = result["reason"]
        elif result.get("result") == "different":
            different.append((a, b))
        else:
            uncertain.update((a, b))
    blocked = {root(k) for k in uncertain}
    blocked.update(root(a) for a, b in different if root(a) == root(b))
    groups = defaultdict(list)
    for key in roots:
        groups[root(key)].append(key)
    winners = {group: max(keys, key=lambda k: (bool(roots[k].get("is_original")), votes[k]))
               for group, keys in groups.items()}
    checked = {}
    for key, (main, reason) in assignments.items():
        group = root(main)
        if group in blocked:
            defer(key, "Не удалось однозначно разделить похожие события")
        else:
            checked[key] = (winners[group], reasons.get(main, reason))
    return checked


def check_archive(editor, review_batch, primary, history, previous, unresolved):
    candidates = [r for r in primary if r["news_id"] not in previous and r["news_id"] not in unresolved]
    pairs = list(pairs_to_check(candidates, history))
    for key, archived, result in compare_pairs(editor, review_batch, pairs, archive=True):
        if result.get("result") == "same":
            previous.setdefault(key, archived)
        elif result.get("result") != "different":
            unresolved.add(key)
    # A confirmed prior event already prevents a second delivery.
    unresolved.difference_update(previous)


def focus_requirements(row, decision):
    event = decision.get("event_type", "").lower()
    category = decision.get("category", "")
    title = row.get("title", "")
    text = title + " " + (row.get("summary") or "")
    checks = []
    if "исследован" in event or re.search(r"исследовани|опросил|кто чаще|по данным опроса|зафиксировал[аи]? (?:рост|снижени)", text, re.I):
        checks.append("research")
    if "законодат" in event or re.search(r"законопроект|госдум|минпромторг|закон о\b", text, re.I):
        checks.append("regulation")
    if re.search(r"\b(?:ИИ|AI)\b|искусственн\w* интеллект|нейросет", title + " " + category, re.I):
        checks.append("ai")
    return checks


def service_category(row, supplied):
    """Resolve two unambiguous service actions, leave mixed/other subjects to the editor."""
    text = (row.get("title", "") + " " + row.get("summary", "")).lower().replace("ё", "е")
    if (re.search(r"брокерск\w* счет|\bиис\b", text) and "налог" in text
            and re.search(r"планируем\w* к оплате|удержанн\w* налог|предстоящ\w* налог|раздел .налог", text)
            and not re.search(r"оплатить налог|уплатить налог|оплат[ау] налог", text)):
        return "Инвестиции и брокерские сервисы"
    if (re.search(r"авторизац|вход|войти", text) and re.search(r"\bid\b", text)
            and re.search(r"wi[\s‑-]?fi", text) and not re.search(r"биометр|по лицу|по отпечатку", text)):
        return "Цифровая идентификация"
    return supplied


def normalized(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def require_fact(item, field):
    value = item.get(field)
    if not isinstance(value, str) or len(value.split()) < 2 or len(value) > 600:
        raise ValueError(f"Уточни поле {field} по источнику")
    return value.strip()


FOCUS_TASK = (
    'Независимо проверь основной сюжет по ограничениям. Для каждого ID верни '
    '{"rows":[{"news_id":"…","basis":"…","reason":"конкретный факт и критерий"}]}. '
    'Выбери ровно одно основание. Для включения: mechanism (что стало возможно клиенту, '
    'для планов укажи стадию), card_series (новый дизайн, партнёр или серия), '
    'market (прогноз, исследование или значимый показатель), regulation (прямое влияние '
    'на фокусную услугу), other_focus (другой конкретный разрешённый инфоповод). '
    'Для исключения: promotion (продвижение доступной услуги), standard (обычный продукт, '
    'смена тарифа или образца банкнот), off_topic (включая электроэнергетику и РусГидро, '
    'ассортимент сетей, размер туристического сбора, форматы отчётности, обнаружение вредоносных '
    'моделей без внедрения новой защиты). Само упоминание платежей или ИИ недостаточно. '
    'Не используй other_focus для обычного банковского продукта. Для каждой положительной оценки '
    'пройди все проверки checks и добавь поля в эту же строку. Если category ошибочна, верни '
    'corrected_category по основной функции клиента. Для research верни finding — точную цитату '
    'с главным результатом из summary или source_excerpt, например лидирующий сегмент аудитории '
    'или изменение доли, а не факт проведения исследования. Для regulation или basis=regulation '
    'укажи impact (норма, конкретная услуга и прямое последствие). Размер штрафа, маркировка и '
    'описание товара без изменения фокусной услуги — off_topic. Для ai назови ai_basis (число '
    '1–5 из раздела 6.1) и application (действие, результат или новое поручение). Сохраняй '
    'учёт агентов, прикладных сценариев и исследований без квот. Для mechanism, card_series, '
    'regulation и ai добавь quote с точным фрагментом summary или source_excerpt. '
    'При нехватке фактов верни unknown. Для отказа и unknown достаточно basis и reason.')


def audit_focus(editor, review_batch, facts, decisions, defer):
    rows = []
    originals = {r["news_id"]: r for r in facts}
    for key, r in originals.items():
        decision = decisions[key]
        if decision["relevant"]:
            row = {k: r.get(k) for k in ("news_id", "title", "summary", "source_url", "source_excerpt")}
            row.update(category=decision.get("category", ""), checks=focus_requirements(r, decision))
            rows.append(row)
    by_id = {r["news_id"]: r for r in rows}
    include = ("mechanism", "card_series", "market", "regulation", "other_focus")
    reject = ("promotion", "standard", "off_topic")

    def validate(item):
        if (item.get("basis") not in (*include, *reject, "unknown")
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                or len(item["reason"]) > 1000):
            raise ValueError("Нет проверяемого основания")
        if item["basis"] not in include:
            return
        row = by_id[item["news_id"]]
        checks = row["checks"]
        correction = item.get("corrected_category")
        if correction is not None and (not isinstance(correction, str) or len(correction) > 500):
            raise ValueError("Проверь категорию")
        if "regulation" in checks or item["basis"] == "regulation":
            require_fact(item, "impact")
        if "ai" in checks:
            if type(item.get("ai_basis")) is not int or not 1 <= item["ai_basis"] <= 5:
                raise ValueError("Требуется номер основания ИИ по п. 6.1")
            require_fact(item, "application")
        fields = []
        if item["basis"] in ("mechanism", "card_series", "regulation") or {"ai","regulation"}.intersection(checks):
            fields.append("quote")
        if "research" in checks:
            fields.append("finding")
        for field in fields:
            fragment = require_fact(item, field)
            if not any(normalized(fragment) in normalized(row.get(k) or "") for k in ("summary", "source_excerpt")):
                raise ValueError(f"Поле {field} должно дословно совпадать с источником")
            if field == "finding" and re.fullmatch(r".{0,65}(?:пров[её]л[аи]?|опубликовал[аи]?) (?:результаты )?(?:исследование|опроса?)\.?", fragment, re.I):
                raise ValueError("Приведи вывод исследования, а не факт его публикации")

    for start in range(0, len(rows), 12):
        answers = review_batch(editor, "news-qualification", "контроль основного события",
                               FOCUS_TASK, rows[start:start + 12], field="focus", validate=validate, defer=defer)
        for key, result in answers.items():
            decision = decisions[key]
            if result["basis"] == "unknown":
                defer(key, result["reason"])
                continue
            if result["basis"] in reject:
                decision.update(relevant=False, priority=None, relevance_reason=result["reason"])
                continue
            row = originals[key]
            fields = by_id[key]["checks"]
            category = (result.get("corrected_category") or "").strip() or by_id[key]["category"]
            decision["category"] = service_category(row, category)
            if "research" in fields:
                finding = result["finding"].strip()
                row["research_finding"] = finding
                if normalized(finding) not in normalized(row["summary"]):
                    row["summary"] = finding + " " + row["summary"][:1300]
            notes = []
            if "regulation" in fields or result["basis"] == "regulation":
                notes.append(result["impact"])
            if "ai" in fields:
                notes.append(f'Основание ИИ {result["ai_basis"]}. {result["application"]}')
            if result["basis"] in ("mechanism", "card_series"):
                notes.append("Подтверждение изменения — " + result["quote"])
            for note in notes:
                extended = decision["relevance_reason"] + " " + note
                if len(extended.encode("utf-16-le")) <= 8000:
                    decision["relevance_reason"] = extended


INTERNAL = re.compile(
    r"итогов\w* заголов|(?:заголовок|пояснение|комментарий|статус|приоритет|обоснование)\s*:"
    r"|(?:заголовок|новость|событие|факт|информация|источник) не подтвержд"
    r"|(?:требует(?:ся)?|нужна|необходима|нужно|следует) (?:дополнительн\w* )?проверк[аиу]|нужно проверить"
    r"|карточк\w* (?:для )?эксперт|правил\w* (?:текущего )?этапа|по критериям отбора"
    r"|не удалось (?:подтвердить|проверить|установить)|не могу (?:подтвердить|проверить|составить)"
    r"|служебн\w* (?:комментарий|пометк)|нет данных для|недостаточно (?:данных|информации)"
    r"|(?:news_id|relevance_check|archive_check|review_date|blocked|headline)\b"
    r"|https?://|[<>{}\r]|\*\*|[\x00-\x09\x0b-\x1f\u200b-\u200f\u2028\u2029\ufeff]", re.I)
# Short brands in Latin letters are fine. A Russian label on an English sentence is not.
ENGLISH = re.compile(r"\b(?:the|has|have|launch(?:ed|es)|introduce[ds]|announce[ds]|will|for|with|from|is|are)\b", re.I)
SPEAKER = re.compile(
    r"(?:^|\n)(?:[А-ЯЁ][а-яё-]+ ){1,2}(?:допустил|заявил|рассказал|сказал|отметил|сообщил|"
    r"предложил|оцени[лв]|предупредил|спрогнозировал|счита[ею]т|объяснил|назвал|анонсировал)"
    r"(?:а|и)?\b")
SURNAME = re.compile(r"\b[А-ЯЁ][а-яё-]+(?:ов|ев|ин|ова|ева|ина|ский|ская|енко|чук|ян)\b")


def valid_text(text):
    if not isinstance(text, str) or INTERNAL.search(text) or re.search(r"[\ud800-\udfff]", text):
        return False
    for line in text.split("\n"):
        if not line or line != line.strip() or not re.search("[а-яё]{2}", line.lower()):
            return False
        if ENGLISH.search(line) and len(re.findall("[a-z]{2,}", line.lower())) > len(re.findall("[а-яё]{2,}", line.lower())):
            return False
    return True


def valid_card(card, evidence):
    if not isinstance(card, dict) or card.get("blocked"):
        return False
    text = card.get("headline")
    if (not valid_text(text) or text.count("\n") > 1 or len(text.encode("utf-16-le", errors="replace")) > 1000
            or not isinstance(card.get("people"), list)):
        return False
    return valid_people(text, card["people"], evidence)


def valid_people(text, people, evidence):
    if not isinstance(people, list):
        return False
    for person in people:
        if not isinstance(person, dict):
            return False
        fields = [person.get(k) for k in ("name", "role", "organization")]
        if any(not isinstance(s, str) or not s.strip() for s in fields) or len(set(fields)) != 3:
            return False
        name, role, org = fields
        if len(name.split()) < 2 or name not in text or name.casefold() not in evidence.casefold():
            return False
        first = next((line for line in text.split("\n") if name.split()[-1] in line), "")
        if not all(s.casefold() in first.casefold() and s.casefold() in evidence.casefold() for s in fields):
            return False
        if first.index(name.split()[-1]) != first.index(name) + name.rindex(name.split()[-1]):
            return False
    # A role in the source is also a signal when the generated caption drops the
    # attribution or moves the speaker to the middle of a sentence.
    roles = r"(?i:президент|председатель|глава|директор|руководитель|министр|зампред|основатель)"
    speaker = re.compile(r"\b" + roles + r"\s+(?:[\w«».-]+\s+){0,6}?([А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+)\b")
    for match in speaker.finditer(evidence):
        full = match[1]
        last = full.split()[-1]
        if SURNAME.fullmatch(last) and re.search(r"\b" + re.escape(last) + r"\b", text):
            if not any(last in p["name"].split() for p in people):
                return False
    # Catch undeclared speakers even if the model omitted the person from its response.
    for match in SPEAKER.finditer(text):
        subject = match[0].strip().rsplit(" ", 1)[0]
        if subject in ("Минфин", "Минцифры", "Кабмин", "Магазин", "Банк России", "Центробанк России"):
            continue
        if SURNAME.search(subject):
            if not any(p["name"] in subject for p in people):
                return False
    return True
