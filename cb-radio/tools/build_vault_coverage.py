"""Покрытие реплик по актёрам и группам -> Obsidian vault.

Источники правды (только чтение):
  cb-radio/phrases/level3_eleven.json — все реплики, реакции и сцены
  cb-radio/CHARACTERS.md              — список именных персонажей и их роли
  cb-radio/config.json                — список actors_off (исключённые из ротации)

Делает:
  vault/Инфра/Покрытие реплик.md — таблицы покрытия по актёрам (с отметкой actors_off)
                                   и по группам реплик.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_coverage.py
"""
import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
PHRASES_PATH = ROOT / "phrases" / "level3_eleven.json"
CHARS_PATH = ROOT / "CHARACTERS.md"
CFG_PATH = ROOT / "config.json"
OUT_PATH = VAULT / "Инфра" / "Покрытие реплик.md"


def _load_characters():
    """Читает таблицу 'Полные имена (личные дела)' из CHARACTERS.md."""
    order = []
    info = {}
    in_table = False
    for line in CHARS_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("| Позывной | Ключ |"):
            in_table = True
            continue
        if in_table:
            if s.startswith("|---"):
                continue
            if not s.startswith("|"):
                break
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 3:
                handle, key, fio = cells[0], cells[1], re.sub(r"\*\*|\s*\([^)]*\)", "", cells[2]).strip()
                order.append(key)
                info[key] = {"handle": handle, "fio": fio}
    return order, info


def _load_actors_off():
    if not CFG_PATH.exists():
        return set()
    try:
        cfg = json.loads(CFG_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    return set(cfg.get("actors_off") or [])


def _walk_utterances(obj, subkey_root=None):
    """Возвращает пары (actor_id, subkey) для всех реплик со словарём {'actor': ...}."""
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict) and "actor" in item:
                yield item["actor"], subkey_root
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k.startswith("_"):
                continue
            yield from _walk_utterances(v, subkey_root or k)


def main():
    today = date.today()
    data = json.loads(PHRASES_PATH.read_text(encoding="utf-8"))
    char_order, char_info = _load_characters()
    actors_off = _load_actors_off()

    actors_data = data.get("actors") or {}
    reactions_data = data.get("reactions") or {}
    scenes_data = data.get("scenes") or {}

    actor_stats = defaultdict(lambda: {"greet_signoff": 0, "phrases": 0, "lanes": 0, "reactions": 0, "scenes": 0})
    for aid, adata in actors_data.items():
        st = actor_stats[aid]
        st["greet_signoff"] = len(adata.get("greet") or []) + len(adata.get("signoff") or [])
        st["phrases"] = len(adata.get("phrases") or [])
        st["lanes"] = len(adata.get("lanes") or [])

    group_rows = []
    total_reaction_lines = 0
    for gname, gval in reactions_data.items():
        if gname.startswith("_"):
            continue
        subkeys = set()
        g_actors = defaultdict(int)
        g_total = 0
        for aid, subk in _walk_utterances(gval):
            g_total += 1
            total_reaction_lines += 1
            if subk:
                subkeys.add(subk)
            g_actors[aid] += 1
            actor_stats[aid]["reactions"] += 1
        top_actors = ", ".join(
            f"`{a}` ({n})" for a, n in sorted(g_actors.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        )
        if len(g_actors) > 5:
            top_actors += f" и ещё {len(g_actors) - 5}"
        group_rows.append({
            "name": gname,
            "subkeys": len(subkeys),
            "total": g_total,
            "actors": len(g_actors),
            "top": top_actors or "—",
        })

    total_scene_lines = 0
    for sname, slines in scenes_data.items():
        if sname.startswith("_") or not isinstance(slines, list):
            continue
        for item in slines:
            if isinstance(item, dict) and "actor" in item:
                actor_stats[item["actor"]]["scenes"] += 1
                total_scene_lines += 1

    def _actor_row(aid):
        st = actor_stats[aid]
        total = st["greet_signoff"] + st["phrases"] + st["lanes"] + st["reactions"] + st["scenes"]
        adata = actors_data.get(aid, {})
        label = (char_info.get(aid, {}).get("handle") or adata.get("name") or aid)
        if aid in actors_off:
            status = "⛔ вне ротации (`actors_off`)"
        elif aid == "buh":
            status = "служебный"
        elif aid in char_info:
            status = "активен"
        else:
            status = "проезжий / наёмный"
        return (
            f"| {label} (`{aid}`) | {status} | {st['greet_signoff']} | {st['phrases']} | "
            f"{st['lanes']} | {st['reactions']} | {st['scenes']} | **{total}** |"
        )

    main_keys = [k for k in char_order if k in actor_stats or k in actors_data]
    other_keys = sorted(set(actor_stats.keys()) - set(main_keys))

    main_table = [
        "| Персонаж (ключ) | Статус | Привет/прощ. | Фразы | Трассы | Реакции | Сцены | Всего |",
        "|---|---|---|---|---|---|---|---|",
        *(_actor_row(k) for k in main_keys),
    ]
    other_table = [
        "| Актёр (ключ) | Статус | Привет/прощ. | Фразы | Трассы | Реакции | Сцены | Всего |",
        "|---|---|---|---|---|---|---|---|",
        *(_actor_row(k) for k in other_keys),
    ]

    group_rows.sort(key=lambda r: (-r["total"], r["name"]))
    group_table = [
        "| Группа `reactions` | Подключей | Реплик | Актёров | Лидеры по объёму |",
        "|---|---|---|---|---|",
        *(
            f"| `{r['name']}` | {r['subkeys']} | {r['total']} | {r['actors']} | {r['top']} |"
            for r in group_rows
        ),
    ]

    grand_total = sum(
        st["greet_signoff"] + st["phrases"] + st["lanes"] + st["reactions"] + st["scenes"]
        for st in actor_stats.values()
    )
    off_str = ", ".join(f"`{a}`" for a in sorted(actors_off)) if actors_off else "нет"

    note = f"""---
tags: [инфра, реплики]
обновлено: {today.isoformat()}
---

# Покрытие реплик

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_coverage.py` — править источники (`cb-radio/phrases/level3_eleven.json`, `cb-radio/CHARACTERS.md`, `cb-radio/config.json`), потом перегенерировать.

## Сводка

- Всего реплик в `level3_eleven.json`: **{grand_total}** (реакций: **{total_reaction_lines}**, сценных реплик: **{total_scene_lines}** в {len(scenes_data)} сценках).
- Актёров в базе: **{len(actors_data)}** (персонажей из `CHARACTERS.md`: **{len(main_keys)}**, проезжих и наёмных: **{len(other_keys)}**).
- Исключены из ротации (`actors_off` в `cb-radio/config.json`): {off_str}.

## Основной состав и бухгалтерия

{chr(10).join(main_table)}

## Проезжие и наёмные голоса

{chr(10).join(other_table)}

## Группы реакций (`reactions`)

{chr(10).join(group_table)}

---
[[Хаб — Канал 15]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (реплик: {grand_total}, актёров: {len(actors_data)}, групп: {len(group_rows)})")


if __name__ == "__main__":
    main()
