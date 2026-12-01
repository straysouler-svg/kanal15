"""Очередь Shorts (YouTube) -> Obsidian vault.

Источники правды (только чтение):
  promo/youtube/queue.json — расписание и слоты шортсов
  promo/youtube/state.json — уже опубликованные ролики (id -> video_id, url, posted_at)

Делает:
  vault/Промо/Очередь Shorts.md — сводка запаса дней вперёд, проверка файлов на диске
                                  и таблица всех слотов очереди.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_shorts.py
"""
import json
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
YT_DIR = REPO / "promo" / "youtube"
QUEUE_PATH = YT_DIR / "queue.json"
STATE_PATH = YT_DIR / "state.json"
OUT_PATH = VAULT / "Промо" / "Очередь Shorts.md"


def _is_enabled(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return bool(val)


def _esc_cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _resolve_video(file_str):
    if not file_str:
        return None
    p = Path(file_str)
    if not p.is_absolute():
        p = (YT_DIR / p).resolve()
    return p


def _parse_when(when_str):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(when_str.strip(), fmt)
        except ValueError:
            continue
    return None


def main():
    today = date.today()
    queue_data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    posts = queue_data.get("posts") or []
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}

    rows = []
    published_cnt = 0
    disabled_cnt = 0
    pending_future = []
    pending_overdue = []
    missing_total = 0
    missing_pending = 0

    for post in posts:
        pid = post.get("id", "")
        when_str = post.get("when", "")
        when_dt = _parse_when(when_str)
        when_date = when_dt.date() if when_dt else None
        title = post.get("title", "")
        enabled = _is_enabled(post.get("enabled", True))
        file_str = post.get("file", "")
        video_path = _resolve_video(file_str)
        file_ok = bool(video_path and video_path.exists())
        if not file_ok:
            missing_total += 1

        st = state.get(pid)
        if st:
            published_cnt += 1
            posted_at = (st.get("posted_at") or "")[:16].replace("T", " ")
            url = st.get("url") or ""
            status = f"опубликован ({posted_at})" if posted_at else "опубликован"
            if url:
                status = f"[опубликован]({url}) ({posted_at})" if posted_at else f"[опубликован]({url})"
        elif not enabled:
            disabled_cnt += 1
            status = "выключен"
        else:
            if not file_ok:
                missing_pending += 1
            if when_date and when_date < today:
                pending_overdue.append(when_date)
                status = "ждёт (просрочен слот)"
            else:
                if when_date:
                    pending_future.append(when_date)
                status = "в очереди"

        rows.append({
            "id": pid,
            "when": when_str,
            "title": title,
            "enabled": "да" if enabled else "нет",
            "file_ok": "✅" if file_ok else "❌ нет файла",
            "file_str": file_str,
            "status": status,
        })

    rows.sort(key=lambda r: r["when"])

    pending_total = len(pending_future) + len(pending_overdue)
    if pending_future:
        last_date = max(pending_future)
        days_ahead = (last_date - today).days
        unique_future_days = len(set(pending_future))
        reserve_line = (
            f"до **{last_date.isoformat()}** включительно — **{days_ahead} дн.** вперёд "
            f"({len(pending_future)} слотов на {unique_future_days} дат)"
        )
    else:
        days_ahead = 0
        reserve_line = "**0 дн.** (будущих активных слотов нет)"

    table_lines = [
        "| № | `when` | `id` | Заголовок | `enabled` | Видео на диске | Статус |",
        "|---|---|---|---|---|---|---|",
    ]
    for idx, r in enumerate(rows, 1):
        table_lines.append(
            f"| {idx} | `{_esc_cell(r['when'])}` | `{_esc_cell(r['id'])}` | "
            f"{_esc_cell(r['title'])} | {r['enabled']} | {r['file_ok']} | {r['status']} |"
        )

    missing_rows = [r for r in rows if r["file_ok"].startswith("❌")]
    missing_block = ""
    if missing_rows:
        missing_items = "\n".join(
            f"- `{r['id']}` (`{r['when']}`): `{r['file_str']}` — {r['status']}"
            for r in missing_rows
        )
        missing_block = f"\n## Отсутствующие файлы видео\n\n{missing_items}\n"

    note = f"""---
tags: [промо, shorts]
обновлено: {today.isoformat()}
---

# Очередь Shorts

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_shorts.py` — править источники (`promo/youtube/queue.json`), потом перегенерировать.

## Сводка

- Всего записей в `queue.json`: **{len(rows)}** (опубликовано: **{published_cnt}**, в очереди: **{pending_total}**, просроченных: **{len(pending_overdue)}**, выключено: **{disabled_cnt}**).
- Запас публикаций вперёд от {today.isoformat()}: {reserve_line}.
- Проверка видеофайлов на диске: отсутствует всего **{missing_total}**, из них в активной очереди — **{missing_pending}**.

## Таблица слотов

{chr(10).join(table_lines)}
{missing_block}
---
[[Хаб — Канал 15]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} ({len(rows)} слотов, в очереди: {pending_total}, запас дней: {days_ahead})")


if __name__ == "__main__":
    main()
