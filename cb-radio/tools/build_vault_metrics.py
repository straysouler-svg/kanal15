"""Метрики и Веха («выстрелил / прогорел») -> Obsidian vault.

Источники правды (только чтение):
  promo/metrics/history.md        — таблица динамики снимков
  promo/metrics/YYYY-MM-DD.json   — последний снимок счётчиков и разбивки по релизам

Делает:
  vault/Промо/Метрики и Веха.md — динамика метрик, разбивка по релизам, отсчёт до Ступени 1
                                   (16.12.2026) и Ступени 2 (16.02.2027), пороги вехи.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_metrics.py
"""
import json
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
METRICS_DIR = REPO / "promo" / "metrics"
HISTORY_PATH = METRICS_DIR / "history.md"
OUT_PATH = VAULT / "Промо" / "Метрики и Веха.md"

STEP1_DATE = date(2026, 12, 16)
STEP2_DATE = date(2027, 2, 16)
SNAPSHOT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")


def _fmt_opt(val, suffix=""):
    if val is None or val == "":
        return "н/д"
    return f"{val}{suffix}"


def _version_key(tag):
    nums = [int(x) for x in re.findall(r"\d+", tag)]
    return (nums, tag)


def _find_latest_snapshot():
    candidates = []
    for p in METRICS_DIR.iterdir():
        m = SNAPSHOT_RE.match(p.name)
        if m and p.is_file():
            candidates.append((m.group(1), p))
    if not candidates:
        raise SystemExit(f"Не найдены снимки YYYY-MM-DD.json в {METRICS_DIR}")
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


def _parse_history():
    if not HISTORY_PATH.exists():
        return []
    rows = []
    seen = set()
    for raw in HISTORY_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("|") or line.startswith("| дата") or line.startswith("|---"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 5 or not re.match(r"^\d{4}-\d{2}-\d{2}$", cells[0]):
            continue
        while len(cells) < 6:
            cells.append("")
        key = tuple(cells[:6])
        if key in seen:
            continue
        seen.add(key)
        rows.append(cells[:6])
    return rows


def main():
    today = date.today()
    snap_path = _find_latest_snapshot()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    history_rows = _parse_history()

    days_step1 = (STEP1_DATE - today).days
    days_step2 = (STEP2_DATE - today).days

    downloads = snap.get("installer_downloads")
    yt_subs = snap.get("youtube_subs")
    tg_subs = snap.get("telegram_subs")
    wishlist = snap.get("steam_wishlist")
    players = snap.get("steam_players")
    boosty_subs = snap.get("boosty_subs")
    reach_week = snap.get("reach_week")
    by_release = snap.get("github_by_release") or {}

    dl_progress = f"{downloads} / 1000 ({downloads / 10:.1f}%)" if isinstance(downloads, (int, float)) else "н/д"

    rel_lines = [
        "| Релиз | Скачивания | Доля |",
        "|---|---|---|",
    ]
    total_rel = sum(v for v in by_release.values() if isinstance(v, (int, float)))
    for tag, count in sorted(by_release.items(), key=lambda kv: _version_key(kv[0]), reverse=True):
        pct = f"{(count / total_rel * 100):.1f}%" if total_rel and isinstance(count, (int, float)) else "0.0%"
        rel_lines.append(f"| `{tag}` | {count} | {pct} |")

    hist_lines = [
        "| Дата | Скачивания установщика | Подписчики YT | Подписчики TG | Охват недели | По релизам |",
        "|---|---|---|---|---|---|",
    ]
    for d, dl, yt, tg, reach, rels in history_rows:
        hist_lines.append(
            f"| {d} | {_fmt_opt(dl)} | {_fmt_opt(yt)} | {_fmt_opt(tg)} | {_fmt_opt(reach)} | {rels or '—'} |"
        )

    note = f"""---
tags: [промо, метрики]
обновлено: {today.isoformat()}
---

# Метрики и Веха

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_metrics.py` — править источники (`promo/metrics/history.md` и `promo/metrics/YYYY-MM-DD.json`), потом перегенерировать.

## Отсчёт и пороги Вехи («выстрелил / прогорел»)

- **Ступень 1 — 16.12.2026** (осталось **{days_step1} дн.** от {today.isoformat()}): скачивания установщика за месяц на 1000 просмотров; `<5` на 1000 — чинить дорогу до установщика.
- **Ступень 2 — 16.02.2027** (осталось **{days_step2} дн.** от {today.isoformat()}):
  - **«Выстрелил»** = два из трёх: `>=1000` скачиваний; `>=2000` вишлистов или `>=100` человек `>1` дня; `>=3` чужих ролика.
  - **«Прогорел»** = всё сразу.

## Последний снимок ({snap.get('date', snap_path.stem)})

Источник: `promo/metrics/{snap_path.name}`

| Метрика | Значение | Ориентир |
|---|---|---|
| Скачивания установщика (всего) | **{_fmt_opt(downloads)}** | {dl_progress} до порога 1000 |
| Подписчики YouTube | {_fmt_opt(yt_subs)} | — |
| Подписчики Telegram | {_fmt_opt(tg_subs)} | — |
| Вишлисты Steam | {_fmt_opt(wishlist)} | порог >=2000 |
| Игроки Steam (>1 дня) | {_fmt_opt(players)} | порог >=100 |
| Подписчики Boosty | {_fmt_opt(boosty_subs)} | — |
| Охват недели | {_fmt_opt(reach_week)} | для нормы на 1000 просмотров |

## Разбивка скачиваний по релизам

{chr(10).join(rel_lines)}

## Динамика по снимкам (`history.md`)

{chr(10).join(hist_lines)}

---
[[Хаб — Канал 15]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (снимок {snap_path.stem}, записей истории: {len(history_rows)})")


if __name__ == "__main__":
    main()
