"""Конфиг и сборки рации -> Obsidian vault.

Источники правды (только чтение):
  cb-radio/version.json              — текущая версия и дата
  cb-radio/config.json               — боевой конфиг (пилотные флаги, параметры эфира)
  cb-radio/tools/update_channels.json — варианты -> каналы обновлений
  build/app_*/CB-Radio.exe           — локальные сборки (размер, дата)

Приватность: слаги/хэши приватных каналов обновлений в vault НЕ печатаются
(любой канал, кроме "public", выводится как «приватный канал»); из config.json
не выводятся convoy.pin и update.url.

Делает:
  vault/Инфра/Конфиг и сборки (авто).md — версия и каналы, локальные сборки,
                                          пилотные флаги, ключевые параметры эфира.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_runtime.py
"""
import json
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
VERSION_PATH = ROOT / "version.json"
CFG_PATH = ROOT / "config.json"
CHANNELS_PATH = ROOT / "tools" / "update_channels.json"
OUT_PATH = VAULT / "Инфра" / "Конфиг и сборки (авто).md"


def _esc_cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _channel_label(value):
    """Публичный канал печатаем как есть, любой приватный — строго без слага."""
    return "`public`" if value == "public" else "приватный канал"


def main():
    today = date.today().isoformat()
    version = json.loads(VERSION_PATH.read_text(encoding="utf-8"))
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    channels = json.loads(CHANNELS_PATH.read_text(encoding="utf-8")).get("channels") or {}

    upd = cfg.get("update") or {}
    chan_rows = ["| Вариант | Канал |", "|---|---|"]
    for variant, chan in channels.items():
        chan_rows.append(f"| {_esc_cell(variant)} | {_channel_label(chan)} |")

    builds = sorted(REPO.glob("build/app_*/CB-Radio.exe"))
    build_rows = ["| Сборка | Путь | Размер (МБ) | Обновлён |", "|---|---|---|---|"]
    for exe in builds:
        st = exe.stat()
        mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        build_rows.append(
            f"| `{exe.parent.name}` | `{exe.relative_to(REPO).as_posix()}` | "
            f"{st.st_size / 1024 / 1024:.1f} | {mtime} |"
        )

    pilots = [(k, v) for k, v in cfg.items() if k.endswith("_pilot")]
    pilot_rows = ["| Флаг | Состояние |", "|---|---|"]
    for k, v in pilots:
        pilot_rows.append(f"| `{k}` | {'вкл' if v else 'выкл'} |")

    ptt = cfg.get("ptt") or {}
    overlay = cfg.get("overlay") or {}
    actors_off = ", ".join(f"`{a}`" for a in (cfg.get("actors_off") or [])) or "—"
    params = [
        f"- `actors_off`: {actors_off}",
        f"- `foreign_per_hour`: {cfg.get('foreign_per_hour')}",
        f"- `gap_min_s`–`gap_max_s`: {cfg.get('gap_min_s')}–{cfg.get('gap_max_s')} с",
        f"- `air`: `{cfg.get('air')}`",
        f"- `static`: `{cfg.get('static')}`",
        f"- `ptt`: backend `{ptt.get('backend')}`, device `{ptt.get('device')}`, button `{ptt.get('button')}`",
        f"- `overlay`: enabled `{overlay.get('enabled')}`, port `{overlay.get('port')}`",
        f"- `lock_port`: {cfg.get('lock_port')}",
    ]

    note = f"""---
tags: [инфра, релиз, авто]
обновлено: {today}
источник: cb-radio/config.json
---

# Конфиг и сборки (авто)

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_runtime.py` — править источники (`cb-radio/config.json`, `cb-radio/version.json`), потом перегенерировать. Слаги приватных каналов и секреты сюда не выводятся.

## Версия и каналы

- Версия: **{version.get('version')}** (дата: {version.get('date')}) — из `cb-radio/version.json`.
- Канал обновлений в `config.json`: {_channel_label(upd.get('channel'))}, автообновление (`update.auto`): {'вкл' if upd.get('auto') else 'выкл'}.

{chr(10).join(chan_rows)}

## Локальные сборки

{chr(10).join(build_rows)}

## Пилотные флаги

{chr(10).join(pilot_rows)}

## Ключевые параметры эфира

{chr(10).join(params)}

---
[[Хаб — Канал 15]] · [[Релиз и версии]] · [[Пилотные механики 1.39]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (сборок: {len(builds)}, пилотов: {len(pilots)}, "
          f"версия: {version.get('version')})")


if __name__ == "__main__":
    main()
