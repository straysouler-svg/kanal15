"""Дайджест проекта для локалки -> Obsidian vault.

Сверхкомпактный срез (строго <= 7 КБ) для локальных моделей 4B/14B с малым
контекстом («Запасной Штурман»).

Источники правды (только чтение):
  STATUS.md                  — дата среза и верхнеуровневые пункты «Сейчас»
  vault/Доска.md             — невыполненные задачи секций П1 и П2
  cb-radio/config.json       — actors_off и активные *_pilot
  cb-radio/intents.py        — NAMES/INTENTS (парсится через ast, код не импортируется)
  cb-radio/sim/canon_stop.json — стоп-слова канона
  cb-radio/version.json      — версия рации

Тела из STATUS.md/Доски перед записью маскируются (_sanitize, как в
build_vault_status.py): имена файлов ключей, токен-переменные и денежные
суммы в vault не попадают.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_digest.py
"""
import ast
import json
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
STATUS_PATH = REPO / "STATUS.md"
BOARD_PATH = VAULT / "Доска.md"
CFG_PATH = ROOT / "config.json"
INTENTS_PATH = ROOT / "intents.py"
STOP_PATH = ROOT / "sim" / "canon_stop.json"
VERSION_PATH = ROOT / "version.json"
CHANNELS_PATH = ROOT / "tools" / "update_channels.json"
OUT_PATH = VAULT / "Пульс" / "Дайджест для локалки.md"

LIMIT = 7 * 1024
# (символов на пункт «Сейчас», макс. пунктов, символов на задачу, макс. задач)
TIERS = [(180, 8, 160, 99), (150, 6, 130, 99), (120, 5, 110, 8), (100, 4, 90, 6)]

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
H2_RE = re.compile(r"^##\s+(.+?)\s*$")

# Маскировка чувствительных упоминаний (как в build_vault_status.py).
SANITIZE_RULES = [
    (re.compile(r"[A-Za-z0-9_.-]*_key\.txt"), "[скрыто]"),
    (re.compile(r"secrets_src\.json"), "[скрыто]"),
    (re.compile(r"\b(?:DA_)?TOKEN_F\b"), "[токен-путь скрыт]"),
    (re.compile(r"\$\d+(?:[.,]\d+)?"), "[сумма скрыта]"),
    (re.compile(r"\b(?:kirill|alive)-[0-9a-f]{8,}\b"), "[приватный канал]"),
]

_PRIVATE_SLUGS_CACHE = None


def _private_channel_slugs():
    """Слаги не-public каналов обновлений из update_channels.json (маскируем в vault)."""
    global _PRIVATE_SLUGS_CACHE
    if _PRIVATE_SLUGS_CACHE is None:
        try:
            data = json.loads(CHANNELS_PATH.read_text(encoding="utf-8"))
            channels = data.get("channels") or {}
            _PRIVATE_SLUGS_CACHE = [s for s in channels.values() if s and s != "public"]
        except (OSError, ValueError):
            _PRIVATE_SLUGS_CACHE = []
    return _PRIVATE_SLUGS_CACHE


def _sanitize(text):
    for slug in _private_channel_slugs():
        text = text.replace(slug, "[приватный канал]")
    for rx, repl in SANITIZE_RULES:
        text = rx.sub(repl, text)
    return text


def _cut(text, limit):
    """Сжать пробелы и обрезать строку до limit символов (с многоточием)."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def _section_lines(lines, prefix):
    """Строки первой H2-секции с заголовком на prefix (заголовки внутри ``` не считаются)."""
    body, in_section, in_fence = [], False, False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if in_section:
                body.append(line)
            continue
        m = None if in_fence else H2_RE.match(line)
        if m:
            if in_section:
                break
            in_section = m.group(1).startswith(prefix)
            continue
        if in_section:
            body.append(line)
    return body


def _status_date(lines):
    for line in lines:
        if line.startswith("Обновлено:"):
            m = DATE_RE.search(line)
            if m:
                return m.group(0)
    return date.today().isoformat()


def _load_intents():
    """NAMES и INTENTS из intents.py через ast (код не исполняется)."""
    tree = ast.parse(INTENTS_PATH.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("NAMES", "INTENTS"):
            out[node.targets[0].id] = ast.literal_eval(node.value)
    return out["NAMES"], out["INTENTS"]


def _build(now_chars, now_max, task_chars, task_max, ctx):
    status_lines = ctx["status_lines"]
    now_items = [ln for ln in _section_lines(status_lines, "Сейчас") if ln.startswith("- **")]
    now_items = [_cut(_sanitize(ln), now_chars) for ln in now_items[:now_max]]

    tasks = []
    for prefix in ("П1", "П2"):
        for ln in _section_lines(ctx["board_lines"], prefix):
            if ln.startswith("- [ ] "):
                tasks.append("- " + _cut(_sanitize(ln[len("- [ ] "):]), task_chars))
    tasks = tasks[:task_max]

    cfg = ctx["cfg"]
    actors_off = ", ".join(f"`{a}`" for a in (cfg.get("actors_off") or [])) or "—"
    pilots = [k for k, v in cfg.items() if k.endswith("_pilot") and v]
    names, intents = ctx["intents"]
    intents_line = f"NAMES: {len(names)} | INTENTS: {len(intents)} — " + ", ".join(n for n, _ in intents)

    stop_lines = []
    for rec in ctx["stops"]:
        words = ", ".join(f"«{w}»" for w in rec.get("words") or [])
        stop_lines.append(_cut(_sanitize(f"- **{rec.get('actor', '')}:** {words} — {rec.get('_why', '')}"), 220))

    parts = [
        "---",
        "tags: [пульс, авто, локалка]",
        f"обновлено: {date.today().isoformat()}",
        "---",
        "",
        "# Дайджест проекта для локалки",
        "",
        "> Компактный срез (≤ 7 КБ) — править источники, затем build_vault_all.py.",
        "",
        "## Срез",
        "",
        f"- Дата STATUS.md: **{ctx['status_date']}**; версия рации: **{ctx['version'].get('version')}**"
        f" (от {ctx['version'].get('date')}).",
        "",
        "## Сейчас (кратко)",
        "",
        *now_items,
        "",
        "## Открытые задачи (П1 и П2)",
        "",
        *tasks,
        "",
        "## Конфиг и интенты",
        "",
        f"- `actors_off`: {actors_off}",
        f"- Активные пилоты ({len(pilots)}): " + ", ".join(f"`{p}`" for p in pilots),
        f"- {intents_line}",
        "",
        "## Стоп-слова канона",
        "",
        *stop_lines,
        "",
        "---",
        "[[Хаб — Канал 15]] · [[Запасной Штурман]] · [[Пульс/Статус (из STATUS)|Статус (из STATUS)]]",
        "",
    ]
    return "\n".join(parts)


def main():
    status_lines = STATUS_PATH.read_text(encoding="utf-8").splitlines()
    ctx = {
        "status_lines": status_lines,
        "status_date": _status_date(status_lines),
        "board_lines": BOARD_PATH.read_text(encoding="utf-8").splitlines(),
        "cfg": json.loads(CFG_PATH.read_text(encoding="utf-8")),
        "intents": _load_intents(),
        "stops": json.loads(STOP_PATH.read_text(encoding="utf-8")),
        "version": json.loads(VERSION_PATH.read_text(encoding="utf-8")),
    }

    note, size = None, 0
    for tier in TIERS:
        note = _build(*tier, ctx)
        # на диске (Windows, text mode) '\n' станет '\r\n' — меряем уже с этой надбавкой
        size = len(note.replace("\n", "\r\n").encode("utf-8"))
        if size <= LIMIT:
            break
    if size > LIMIT:
        raise SystemExit(f"дайджест не влезает в {LIMIT} Б даже на минимальном ярусе ({size} Б) — ужать источники")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} ({size} Б из {LIMIT} Б, дата: {ctx['status_date']})")


if __name__ == "__main__":
    main()
