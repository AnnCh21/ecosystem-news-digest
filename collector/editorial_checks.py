"""Independent checks before assigning review dates or sending Telegram cards."""
from collections import Counter, defaultdict
from itertools import combinations
import re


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
    'Не используй other_focus для обычного банковского продукта. Для mechanism и card_series '
    'добавь поле quote с точным фрагментом summary или source_excerpt, подтверждающим изменение. '
    'Применяй специальные основания и остальные ограничения. При нехватке фактов верни unknown.')


def audit_focus(editor, review_batch, facts, decisions, defer):
    rows = [{k: r.get(k) for k in ("news_id", "title", "summary", "source_url", "source_excerpt")}
            for r in facts if decisions[r["news_id"]]["relevant"]]
    by_id = {r["news_id"]: r for r in rows}
    include = ("mechanism", "card_series", "market", "regulation", "other_focus")
    reject = ("promotion", "standard", "off_topic")
    def validate(item):
        if (item.get("basis") not in (*include, *reject, "unknown")
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                or len(item["reason"]) > 1000):
            raise ValueError("Нет проверяемого основания")
        if item["basis"] in ("mechanism", "card_series"):
            quote = item.get("quote")
            row = by_id[item["news_id"]]
            if (not isinstance(quote, str) or len(quote.split()) < 2
                    or not any(quote in (row.get(k) or "") for k in ("summary", "source_excerpt"))):
                raise ValueError("Новизна не подтверждена цитатой")
    for start in range(0, len(rows), 12):
        answers = review_batch(editor, "news-qualification", "контроль основного события",
                               FOCUS_TASK, rows[start:start + 12], field="focus", validate=validate, defer=defer)
        for key, result in answers.items():
            if result["basis"] == "unknown":
                defer(key, result["reason"])
            elif result["basis"] in reject:
                decisions[key].update(relevant=False, priority=None, relevance_reason=result["reason"])
            elif result["basis"] in ("mechanism", "card_series"):
                original = decisions[key]["relevance_reason"]
                # Preserve the original reasoning, in particular links to comparisons with local products.
                addition = " Подтверждение изменения — " + result["quote"]
                if len((original + addition).encode("utf-16-le")) <= 8000:
                    decisions[key]["relevance_reason"] = original + addition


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
