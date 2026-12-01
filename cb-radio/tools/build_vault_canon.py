"""Запреты канона -> Obsidian vault.

Источники правды (только чтение):
  cb-radio/sim/canon_stop.json — стоп-слова по актёрам [{actor, words, _why}]
  cb-radio/config.json         — actors_off (исключённые из ротации)

Делает:
  vault/Канон/Запреты канона (авто).md — кто вне ротации, таблица стоп-слов
                                         по актёрам и встройка общих правил канона.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_canon.py
"""
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
STOP_PATH = ROOT / "sim" / "canon_stop.json"
CFG_PATH = ROOT / "config.json"
OUT_PATH = VAULT / "Канон" / "Запреты канона (авто).md"

# Карта имён (как в build_intents_map.py), значение — вики-ссылка на заметку персонажа.
ACTOR_LINK = {"sova": "[[Сова]]", "lisa": "[[Лиса]]", "ment": "[[Палыч]]", "bahti": "[[Бахтияр]]",
              "vitek": "[[Витёк]]", "mihalych": "[[Михалыч]]", "stas": "[[Стас]]", "yanek": "[[Янек]]",
              "lastochka": "[[Ласточка]]", "boroda": "[[Борода]]", "soroka": "[[Сорока]]",
              "student": "[[Студент]]", "professor": "[[Профессор]]", "petrovna": "[[Петровна]]",
              "ten": "[[Тень]]", "kardan": "[[Кардан]]", "rustam": "[[Рустам]]", "vera": "[[Вера]]"}


def _esc_cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _actor_link(code):
    return ACTOR_LINK.get(code, code)


def main():
    today = date.today().isoformat()
    stops = json.loads(STOP_PATH.read_text(encoding="utf-8"))
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    actors_off = cfg.get("actors_off") or []

    if actors_off:
        off_lines = [f"- `{_esc_cell(a)}` — {_actor_link(a)}" for a in actors_off]
    else:
        off_lines = ["- Нет — все актёры в ротации."]

    rows = ["| Актёр | Запрещённые слова и формы | Причина |", "|---|---|---|"]
    for rec in stops:
        words = ", ".join(f"«{_esc_cell(w)}»" for w in rec.get("words") or [])
        rows.append(f"| {_actor_link(rec.get('actor', ''))} | {words} | {_esc_cell(rec.get('_why', ''))} |")

    note = f"""---
tags: [канон, авто]
обновлено: {today}
источник: cb-radio/sim/canon_stop.json
---

# Запреты канона (авто)

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_canon.py` — править источники (`cb-radio/sim/canon_stop.json`, `cb-radio/config.json`), потом перегенерировать.

## Вне ротации (actors_off)

{chr(10).join(off_lines)}

## Стоп-слова по актёрам

{chr(10).join(rows)}

## Общие правила канона

![[Пульс/Статус (из STATUS)#Канон]]

---
[[Хаб — Канал 15]] · [[Расхождения канона]] · [[Граф знакомств]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (записей стоп-слов: {len(stops)}, вне ротации: {len(actors_off)})")


if __name__ == "__main__":
    main()
