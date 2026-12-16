"""Generate a guarded D1 update and independent readback for reviewed publications."""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


FIELDS = ("country", "companies", "category", "event_type", "source_type", "relevance_check", "relevance_reason", "priority")
KEY = ("news_id", "source_url")


def literal(text):
    if text is None:
        return "NULL"
    if type(text) is int:
        return str(text)
    return "'" + text.replace("'", "''") + "'"


def render(date, decisions):
    if datetime.strptime(date, "%d.%m.%y").strftime("%d.%m.%y") != date:
        raise ValueError("Дата поиска должна быть в формате ДД.ММ.ГГ.")
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("Нужен непустой JSON-массив решений.")
    ids = set()
    values = []
    for row in decisions:
        if not isinstance(row, dict):
            raise ValueError("Каждая запись должна быть JSON-объектом.")
        priority = row.get("priority")
        if priority is not None or row.get("relevance_check") == "🟢":
            if type(priority) is not int or not 1 <= priority <= 4:
                raise ValueError("Нужен номер приоритета от 1 до 4.")
        for field in KEY + FIELDS[:-1]:
            value = row.get(field)
            optional = field == "event_type" and row.get("relevance_check") != "🟢"
            if not isinstance(value, str) or (not optional and not value.strip()) or "\x00" in value:
                raise ValueError(f"Требуется текстовое значение поля {field}.")
        if row["news_id"] in ids or row["relevance_check"] not in ("🟢", "🔴", "Требуется проверка"):
            raise ValueError(f"Повтор ID или некорректный результат для {row['news_id']}.")
        ids.add(row["news_id"])
        values.append("(" + ", ".join(literal(row.get(k)) for k in KEY + FIELDS) + ")")
    rows = ",\n".join(values)
    cte = f"WITH d({', '.join(KEY + FIELDS)}) AS (VALUES\n{rows}\n)"
    match = "n.news_id = d.news_id AND n.source_url = d.source_url AND n.search_date = " + literal(date)
    update = (
        f"{cte}\nUPDATE news AS n SET ({', '.join(FIELDS)}) = "
        f"({', '.join('d.' + f for f in FIELDS)})\nFROM d WHERE {match}\n"
        "AND n.news_id IN (SELECT news_id FROM qualification_queue);"
    )
    expected = " AND ".join("n." + f + " IS d." + f for f in FIELDS)
    verify = (
        f"{cte}\nSELECT d.news_id, CASE WHEN n.news_id IS NULL THEN 'missing' "
        f"WHEN {expected} THEN 'verified' ELSE 'different' END AS result\n"
        f"FROM d LEFT JOIN news AS n ON {match} ORDER BY d.news_id;"
    )
    return update, verify


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", help="Дата поиска ДД.ММ.ГГ")
    parser.add_argument("decisions", type=Path, help="JSON с решениями по п. 2.1")
    parser.add_argument("--verify", action="store_true", help="Вывести контрольный SELECT")
    args = parser.parse_args()
    try:
        statements = render(args.date, json.loads(args.decisions.read_text(encoding="utf-8-sig")))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    sys.stdout.reconfigure(encoding="utf-8")
    print(statements[1] if args.verify else statements[0])
