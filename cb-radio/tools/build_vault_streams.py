"""Сводка стримов -> Obsidian vault.

Источники правды (только чтение):
  promo/shorts/s*_moments_*.md       — разборы моментов для Shorts
  promo/telegram/announce_stream*.md — анонсы стримов в Telegram/YouTube
  vault/Дневник *.md и vault/Дневники/Дневник *.md — упоминания стримов в дневниках

Делает:
  vault/Пульс/Стримы — сводка.md — таблица стримов с датами, ссылками на артефакты
                                    и фактическими примечаниями из источников.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_streams.py
"""
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
OUT_PATH = VAULT / "Пульс" / "Стримы — сводка.md"

ANNOUNCE_RE = re.compile(r"^announce_stream(\d+)_(\d{4}-\d{2}-\d{2})\.md$")
MOMENTS_RE = re.compile(r"^s(\d+)_moments_(\d{4}-\d{2}-\d{2})\.md$")
DIARY_DATE_RE = re.compile(r"Дневник (\d{4}-\d{2}-\d{2})\.md$")
STREAM_NUM_RE = re.compile(r"[Сс]трим[аеу]?\s*#(\d+)")


def _rel(path):
    return path.relative_to(REPO).as_posix()


def _esc(text):
    return text.replace("|", "\\|").strip()


def _diary_files():
    """Собирает дневники из vault/Дневники/ и vault/, убирая дубликаты по имени."""
    by_name = {}
    for directory in (VAULT, VAULT / "Дневники"):
        if not directory.is_dir():
            continue
        for p in sorted(directory.glob("Дневник *.md")):
            by_name[p.name] = p
    return [by_name[k] for k in sorted(by_name)]


def _extract_announce_note(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines[1:8]:
        s = line.strip()
        if not s or s.startswith("#") or s == "---":
            continue
        if "Опубликовано" in s:
            return "анонс опубликован"
        if "Черновик" in s:
            return "черновик анонса"
    return "анонс"


def _extract_moments_note(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    cand_count = sum(1 for l in lines if l.startswith("## Кандидат "))
    rec_info = ""
    for line in lines[:10]:
        if line.startswith("- **Запись:**"):
            rec_info = line.replace("- **Запись:**", "").strip().rstrip(".")
            break
    parts = []
    if cand_count:
        parts.append(f"кандидатов: {cand_count}")
    if rec_info:
        parts.append(rec_info)
    return "; ".join(parts) if parts else "разбор моментов"


def _clean_md_line(line):
    text = line.strip()
    text = re.sub(r"^(?:#+\s*|[-*]\s+|\d+\.\s+)", "", text)
    text = text.replace("**", "").strip()
    if len(text) > 140:
        text = text[:137].rstrip() + "…"
    return text


def main():
    today = date.today()
    streams = defaultdict(lambda: {
        "dates": set(),
        "announces": [],
        "moments": [],
        "diaries": [],
        "notes": [],
    })

    for p in sorted((REPO / "promo" / "telegram").glob("announce_stream*.md")):
        m = ANNOUNCE_RE.match(p.name)
        if not m:
            continue
        num = int(m.group(1))
        dt = m.group(2)
        st = streams[num]
        st["dates"].add(dt)
        st["announces"].append(f"`{_rel(p)}`")
        st["notes"].append(_extract_announce_note(p))

    for p in sorted((REPO / "promo" / "shorts").glob("s*_moments_*.md")):
        m = MOMENTS_RE.match(p.name)
        if not m:
            continue
        num = int(m.group(1))
        dt = m.group(2)
        st = streams[num]
        st["dates"].add(dt)
        st["moments"].append(f"`{_rel(p)}`")
        st["notes"].append(_extract_moments_note(p))

    unnumbered = []
    for p in _diary_files():
        dm = DIARY_DATE_RE.search(p.name)
        d_date = dm.group(1) if dm else ""
        diary_link = f"[[{p.stem}]]"
        lines = p.read_text(encoding="utf-8").splitlines()
        matched_any_num = False
        unnumbered_hits = []
        for line in lines:
            if not re.search(r"стрим", line, re.I):
                continue
            nums = [int(n) for n in STREAM_NUM_RE.findall(line)]
            if nums:
                matched_any_num = True
                for num in set(nums):
                    st = streams[num]
                    if diary_link not in st["diaries"]:
                        st["diaries"].append(diary_link)
                    if d_date and not st["dates"]:
                        st["dates"].add(d_date)
                    snippet = _clean_md_line(line)
                    if snippet and snippet not in st["notes"]:
                        st["notes"].append(snippet)
            elif re.search(r"(?:^|\s|\*)[Сс]трим\b", line):
                unnumbered_hits.append(_clean_md_line(line))
        if not matched_any_num and unnumbered_hits:
            unnumbered.append((d_date, diary_link, unnumbered_hits[0]))

    table_lines = [
        "| Стрим | Дата | Анонс TG | Разбор Shorts | Дневник | Примечания |",
        "|---|---|---|---|---|---|",
    ]
    for num in sorted(streams.keys(), reverse=True):
        st = streams[num]
        date_str = ", ".join(sorted(st["dates"])) if st["dates"] else "—"
        ann_str = "<br>".join(st["announces"]) if st["announces"] else "—"
        mom_str = "<br>".join(st["moments"]) if st["moments"] else "—"
        dia_str = ", ".join(st["diaries"]) if st["diaries"] else "—"
        # Оставляем до 2 кратких примечаний, чтобы таблица оставалась читаемой
        notes_unique = []
        for n in st["notes"]:
            if n and n not in notes_unique:
                notes_unique.append(n)
        note_str = "; ".join(notes_unique[:2]) if notes_unique else "—"
        table_lines.append(
            f"| **#{num}** | {date_str} | {ann_str} | {mom_str} | {dia_str} | {_esc(note_str)} |"
        )

    unnumbered_block = ""
    if unnumbered:
        items = "\n".join(
            f"- {dt} ({link}): {snippet}" for dt, link, snippet in sorted(unnumbered, reverse=True)
        )
        unnumbered_block = f"\n## Упоминания в дневниках без номера `#N`\n\n{items}\n"

    note = f"""---
tags: [пульс, стримы]
обновлено: {today.isoformat()}
---

# Стримы — сводка

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_streams.py` — править источники (`promo/telegram/announce_stream*.md`, `promo/shorts/s*_moments_*.md`, `vault/Дневник*.md`), потом перегенерировать.

## Сводка

- Учтено пронумерованных стримов (`#N`): **{len(streams)}** (от #{min(streams)} до #{max(streams)}).
- Источники: анонсы `promo/telegram/announce_stream*.md`, разборы `promo/shorts/s*_moments_*.md` и дневники из `vault/` и `vault/Дневники/`.

## Таблица стримов

{chr(10).join(table_lines)}
{unnumbered_block}
---
[[Хаб — Канал 15]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (стримов #N: {len(streams)}, без номера: {len(unnumbered)})")


if __name__ == "__main__":
    main()
