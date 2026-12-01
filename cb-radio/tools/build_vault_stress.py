"""Словарь ударений озвучки -> Obsidian vault.

Источники правды (только чтение):
  cb-radio/phrases/stress_dict.json      — словарь ударений [{word, stressed, ipa, who, date}]
  build/stress_dict_reverify.json        — (опционально) перепроверка GigaChat {word: {kind, dict, giga}},
                                           в заметку идут только расхождения kind == "diff"

Делает:
  vault/Инфра/Ударения (авто).md — сводка словаря, таблица расхождений GigaChat
                                   и полный словарь ударений.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_stress.py
"""
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
DICT_PATH = ROOT / "phrases" / "stress_dict.json"
REVERIFY_PATH = REPO / "build" / "stress_dict_reverify.json"
OUT_PATH = VAULT / "Инфра" / "Ударения (авто).md"


def _esc_cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def main():
    today = date.today().isoformat()
    words = json.loads(DICT_PATH.read_text(encoding="utf-8"))

    diffs = []
    reverify_exists = REVERIFY_PATH.exists()
    if reverify_exists:
        reverify = json.loads(REVERIFY_PATH.read_text(encoding="utf-8"))
        diffs = sorted(
            ((w, v.get("dict", ""), v.get("giga", "")) for w, v in reverify.items() if v.get("kind") == "diff"),
            key=lambda r: r[0].lower(),
        )

    with_ipa = sum(1 for x in words if x.get("ipa"))
    max_date = max((x.get("date") or "" for x in words), default="")

    summary = [
        f"- Всего слов в словаре: **{len(words)}**.",
        f"- Записей с непустым `ipa`: **{with_ipa}**.",
        f"- Максимальная дата записи: **{max_date or '—'}**.",
    ]
    if reverify_exists:
        summary.append(f"- Расхождений GigaChat (`kind == \"diff\"`) в `build/stress_dict_reverify.json`: **{len(diffs)}**.")
    else:
        summary.append("- Файл `build/stress_dict_reverify.json` отсутствует — сверка GigaChat не проводилась.")

    diff_block = ""
    if reverify_exists and diffs:
        lines = ["| Слово | Словарь | GigaChat |", "|---|---|---|"]
        for w, d, g in diffs:
            lines.append(f"| {_esc_cell(w)} | {_esc_cell(d)} | {_esc_cell(g)} |")
        diff_block = f"\n## Расхождения GigaChat\n\n{chr(10).join(lines)}\n"

    rows = ["| Слово | Ударение | IPA | Источник | Дата |", "|---|---|---|---|---|"]
    for x in sorted(words, key=lambda r: (r.get("word") or "").lower()):
        rows.append(
            f"| {_esc_cell(x.get('word', ''))} | {_esc_cell(x.get('stressed', ''))} | "
            f"{_esc_cell(x.get('ipa', ''))} | {_esc_cell(x.get('who', ''))} | {_esc_cell(x.get('date', ''))} |"
        )

    note = f"""---
tags: [инфра, озвучка, авто]
обновлено: {today}
источник: cb-radio/phrases/stress_dict.json
---

# Ударения в озвучке (авто)

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_stress.py` — править источники (`cb-radio/phrases/stress_dict.json`), потом перегенерировать.

## Сводка

{chr(10).join(summary)}
{diff_block}
## Полный словарь

{chr(10).join(rows)}

---
[[Хаб — Канал 15]] · [[Ударения]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (слов: {len(words)}, с ipa: {with_ipa}, расхождений: {len(diffs)})")


if __name__ == "__main__":
    main()
