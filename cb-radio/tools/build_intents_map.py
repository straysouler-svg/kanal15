"""Карта интентов рации -> Obsidian vault (2026-11-28, Штурман: «обновлять карту автоматом»).

Источники правды (только чтение):
  intents.py                          — NAMES (актёр -> стемы имён), INTENTS (упорядоченный список,
                                        first match wins) — парсится через ast, код не импортируется
  audio/reactions/intent/<kind>/      — пул реплик интента: index.json {"actors": [...]} + NN.wav

Делает:
  vault/Инфра/Схема интентов.md — mermaid-карта «триггеры -> интенты -> пулы -> актёры»
                                  по тематическим кластерам + сводка и порядок приоритета.

Запуск: ../build/venv/Scripts/python.exe -X utf8 tools/build_intents_map.py
"""
import ast
import hashlib
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VAULT = ROOT.parent / "vault"
INTENT_DIR = ROOT / "audio" / "reactions" / "intent"

RU = {"mihalych": "Михалыч", "stas": "Стас", "yanek": "Янек", "lastochka": "Ласточка", "boroda": "Борода",
      "soroka": "Сорока", "student": "Студент", "professor": "Профессор", "petrovna": "Петровна", "ten": "Тень",
      "vitek": "Витёк", "sova": "Сова", "ment": "Палыч", "kardan": "Кардан", "lisa": "Лиса", "rustam": "Рустам",
      "bahti": "Бахтияр", "vera": "Вера",
      # служебный голос в NAMES (бухгалтерия эфира; своей заметки в Персонажи/ нет)
      "buh": "Бухгалтерия (Мария)"}
SERVICE = {"buh"}   # служебный голос (в NAMES для адресата, но без заметки в Персонажи/)

# Тематические кластеры (разбивка по смыслу комментариев в intents.py).
# Внутри кластера интенты идут в ПОРЯДКЕ ПРИОРИТЕТА (первый совпавший стем побеждает).
CLUSTERS = [
    ("Эфир и связь", ["what_ask", "stream_on", "stream_off", "radio_tech", "radio_check", "who", "repeat",
                      "knows", "hush", "calm_down", "sorry", "news", "how_are_you", "support", "thanks",
                      "praise", "greet", "bye"]),
    ("Личное и отношения", ["rude", "bot", "mock", "swear_q", "swear_calm", "flare", "looks", "nationality",
                            "handle", "musya", "nostalgia_echo", "family", "family_edge", "health_small",
                            "football", "health", "experience", "philosophy"]),
    ("Дорога и полиция", ["police_rules", "eta", "horn", "dist", "meet", "police", "traffic_local", "alert_other",
                          "road_rage3rd", "road", "road_ask", "station_detail", "season_local", "weather",
                          "night", "game_world"]),
    ("Работа и техника", ["salary", "haul_work", "truck_market", "fav_city", "truck", "bus", "help",
                          "tech_cab", "barter", "where", "life_route"]),
    ("Быт и развлечения", ["music_down", "music_up", "song", "book", "food", "joke", "story", "cab_life"]),
]

# Пулы-варианты: интент роутится не на голый intent/<kind>, а на несколько пулов
# (dist -> dist_far/dist_near по дальности и т.п.), либо пул живёт в другой группе.
VARIANT_POOLS = {
    "dist": ["intent/dist_far", "intent/dist_near"],
    "eta": ["intent/eta_long", "intent/eta_soon"],
    "meet": ["intent/meet_yes", "intent/meet_no"],
    "police": ["intent/police", "intent/police_ack"],
    "road": ["intent/road", "intent/road_unknown"],
    "stream_on": ["intent/stream"],
    "stream_off": ["intent/stream"],
    "horn": ["horn"],          # сцена гудка: reactions/horn (horn_scene), не intent/horn
}
POOL_NOTES = {
    "nationality": "пула пока нет — перехватывает вопрос о национальности выше handle, фолбэк player/dunno",
    "police_rules": "общие правила/штрафы/тахограф/весы/запреты фур (отделено от живой police 29.11, Экзамен-800 v4)",
    "musya": "пула intent/musya намеренно нет — отвечает Борода через _musya_answer (story/musya)",
    "football": "пул intent/football озвучен, но cb_radio.py пока роутит в player/dunno",
    "music_down": "пула пока нет — cab_bed реально приглушает магнитолу адресата, голосом фолбэк player/ack",
    "music_up": "пула пока нет — фолбэк player/ack",
    "bus": "пул появится через tools/add_bus_lines.py; пока честное «не знаю»",
    "horn": "сцена гудка reactions/horn (again/ask_day/ask_night/far/missed/seen) — horn_scene, не intent-пул",
    "knows": "без пула — ответ по графу знакомств (canon_relations), см. Граф знакомств",
    "calm_down": "без пула — да/нет по настроению, с последствием (обработка в answer)",
    "support": "настроение +1 (уставшему +2), отвечает пул intent/support (при пустом — praise)",
    "sorry": "без пула — извинение обидевшемуся (фолбэк player/ack)",
}

# Куда уходит интент, если своего intent-пула нет (по роутингу cb_radio.py answer()).
FALLBACK = {
    "repeat": "special/repeat — повтор последней реплики",
    "who": "special/who — перекличка: каждый в зоне отвечает разок",
    "news": "player/news",
    "greet": "player/greet",
}


def load_intents():
    """NAMES и INTENTS из intents.py через ast (код не исполняется)."""
    tree = ast.parse((ROOT / "intents.py").read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("NAMES", "INTENTS"):
            out[node.targets[0].id] = ast.literal_eval(node.value)
    return out["NAMES"], out["INTENTS"]


def pool_actors(rel):
    """Актёры пула reactions/<rel> по index.json (только озвученные файлы)."""
    d = ROOT / "audio" / "reactions" / rel
    try:
        idx = json.loads((d / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    actors = []
    for i, a in enumerate(idx.get("actors") or [], 1):
        if any((d / f"{i:02d}{ext}").exists() for ext in (".wav", ".ogg")):
            actors.append(a)
    return actors


def esc(s):
    return s.replace('"', "'").replace("#", "№")


def main():
    names, intents = load_intents()
    order = [n for n, _ in intents]
    stems = {n: st for n, st in intents}
    covered = [k for cl in CLUSTERS for k in cl[1]]
    missing = set(order) - set(covered)
    extra = set(covered) - set(order)
    if missing or extra:
        raise SystemExit(f"CLUSTERS не совпадает с INTENTS: нет в кластерах {sorted(missing)}, "
                         f"лишние {sorted(extra)}")

    sha = hashlib.sha256((ROOT / "intents.py").read_bytes()).hexdigest()[:12]
    today = date.today().isoformat()

    no_pool, total_stems = [], 0
    diagrams = []
    for cl_name, kinds in CLUSTERS:
        lines = [f"### {cl_name}", "", "```mermaid", "flowchart LR"]
        seen_lines = set()

        def emit(s):
            if s not in seen_lines:
                seen_lines.add(s)
                lines.append(s)

        for kind in kinds:
            st = stems[kind]
            total_stems += len(st)
            ex = ", ".join(esc(s.strip()) for s in st[:4])
            emit(f'    i_{kind}["{kind}<br/>{len(st)} стемов: {ex}…"]')
            rels = VARIANT_POOLS.get(kind, [f"intent/{kind}"])
            pools = [(rel, pool_actors(rel)) for rel in rels]
            if any(acts for _, acts in pools):
                for rel, acts in pools:
                    pid = "p_" + rel.replace("/", "_")
                    emit(f'    {pid}["reactions/{rel}"]')
                    emit(f"    i_{kind} --> {pid}")
                    for a in acts:
                        label = RU.get(a, a) + (" · служебный голос" if a in SERVICE else "")
                        emit(f'    a_{a}["{esc(label)}"]')
                        emit(f"    {pid} --> a_{a}")
            else:
                fb = FALLBACK.get(kind, "пула нет — фолбэк player/ack (не вопрос) / player/dunno (вопрос)")
                emit(f'    i_{kind} -.-> np_{kind}["{esc(fb)}"]')
                no_pool.append(kind)
            note = POOL_NOTES.get(kind)
            if note:
                emit(f'    note_{kind}["{esc(note)}"]')
                emit(f"    i_{kind} -.-> note_{kind}")
        lines.append("```")
        diagrams.append("\n".join(lines))

    # порядок приоритета: компактная нумерованная линия на интент
    prio = " · ".join(f"{i + 1}. `{k}`" for i, k in enumerate(order))
    # сводка актёров по пулам (кто сколько интентов озвучивает)
    per_actor = {}
    for kind in order:
        for rel in VARIANT_POOLS.get(kind, [f"intent/{kind}"]):
            for a in pool_actors(rel):
                per_actor[a] = per_actor.get(a, 0) + 1
    actor_summary = ", ".join((f"[[{RU[a]}]]" if a in names and a not in SERVICE else RU.get(a, a) + " — служебный голос")
                              + f" ({n})" for a, n in sorted(per_actor.items(), key=lambda kv: -kv[1]))

    note = f"""---
tags: [инфра]
обновлено: {today}
---

# Схема интентов

Источник правды: `cb-radio/intents.py` (SHA256 `{sha}`, сгенерировано {today}).
Эта заметка генерируется скриптом `cb-radio/tools/build_intents_map.py` — править источники, потом перегенерировать.

- Порядок в `INTENTS` — это приоритет: первый совпавший стем побеждает (first match wins).
- Пул отвечает, если существует `audio/reactions/intent/<пул>/index.json` с озвученными файлами; иначе — фолбэк `player/ack` или `player/dunno` (см. `cb_radio.py`).
- Стемы — подстроки слов: триггер срабатывает, если слово НАЧИНАЕТСЯ со стема.

## Сводка

- Интентов: {len(order)}; стемов-триггеров: {total_stems}; актёров: {len(set(names) - SERVICE)} водителей + {len(SERVICE & set(per_actor))} служебный голос ({", ".join(sorted(SERVICE & set(per_actor)))}).
- Без своего пула (фолбэк ack/dunno): {len(no_pool)} — {", ".join(f"`{k}`" for k in no_pool)}.
- Озвученных ответов по пулам: {actor_summary}.

## Порядок приоритета (first match wins)

{prio}

{chr(10).join(diagrams)}
"""
    out = VAULT / "Инфра" / "Схема интентов.md"
    out.write_text(note, encoding="utf-8")
    print(f"готово: {out.relative_to(VAULT.parent)} ({len(order)} интентов, {total_stems} стемов, "
          f"без пула: {len(no_pool)})")


if __name__ == "__main__":
    main()
