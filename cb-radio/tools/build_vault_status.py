"""Статус проекта (STATUS.md) -> Obsidian vault.

Источник правды (только чтение):
  STATUS.md — текущее состояние «Канала 15» (корень репо)

Делает:
  vault/Пульс/Статус (из STATUS).md — публично-безопасный срез STATUS.md:
    только белый список секций (Сейчас / Ждут Шефа / Подвисшее / Площадки / Канон).
    Секции с ключами, бюджетами и служебными данными НЕ копируются.
    Тела отобранных секций дополнительно маскируются (_sanitize):
    имена файлов ключей, токен-переменные и денежные суммы не попадают в vault.
    Заголовки секций стабильны (без дат), чтобы встройки
    ![[Пульс/Статус (из STATUS)#...]] не ломались.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_status.py
"""
import json
import re
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
STATUS_PATH = REPO / "STATUS.md"
STATUS_REF_PATH = REPO / "STATUS_REF.md"
CHANNELS_PATH = REPO / "cb-radio" / "tools" / "update_channels.json"
OUT_PATH = REPO / "vault" / "Пульс" / "Статус (из STATUS).md"

# Белый список: префикс заголовка H2 в STATUS.md -> стабильный заголовок в vault.
# Порядок фиксирован — на него опираются встройки ![[...#...]].
SECTIONS = [
    ("Сейчас", "## Сейчас"),
    ("Ждут Шефа", "## Ждут Шефа"),
    ("Подвисшее", "## Подвисшее"),
    ("Площадки", "## Площадки"),
    ("Канон", "## Канон"),
]

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
H2_RE = re.compile(r"^##\s+(.+?)\s*$")

# Маскировка чувствительных упоминаний в выводе зеркала (см. _sanitize).
# Обычные числа, версии (v1.43), хэши коммитов (8de3fe4), символы/BPM не трогаем.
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


def _parse_header(lines):
    """Строка 'Обновлено: ...' -> (дата YYYY-MM-DD, компактный срез до '(')."""
    status_date = None
    slice_txt = ""
    for line in lines:
        if line.startswith("Обновлено:"):
            after = line[len("Обновлено:"):]
            m = DATE_RE.search(after)
            if m:
                status_date = m.group(0)
            slice_txt = after.split("(", 1)[0].strip()
            break
    if status_date is None:
        status_date = date.today().isoformat()
    if not slice_txt:
        slice_txt = status_date
    return status_date, slice_txt


def _trim(lines):
    """Обрезать пустые строки по краям блока."""
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _sanitize(text: str) -> str:
    """Замаскировать чувствительные упоминания в теле секции перед записью."""
    for slug in _private_channel_slugs():
        text = text.replace(slug, "[приватный канал]")
    for rx, repl in SANITIZE_RULES:
        text = rx.sub(repl, text)
    return text


def _parse_sections(lines):
    """H2-секции STATUS.md -> {префикс из SECTIONS: текст секции}.

    Строки '## ...' внутри fenced-блоков (```), например в примерах кода,
    секцию не обрывают: заголовки распознаются только вне fenced-блоков.
    """
    found = {}
    current = None
    body = []
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if current is not None:
                body.append(line)
            continue
        m = None if in_fence else H2_RE.match(line)
        if m:
            if current is not None:
                found[current] = _trim(body)
            title = m.group(1)
            current = next((p for p, _ in SECTIONS if title.startswith(p)), None)
            body = []
        elif current is not None:
            body.append(line)
    if current is not None:
        found[current] = _trim(body)
    return found


def main():
    lines = STATUS_PATH.read_text(encoding="utf-8").splitlines()
    status_date, slice_txt = _parse_header(lines)
    sections = _parse_sections(lines)
    if STATUS_REF_PATH.exists():
        ref_sections = _parse_sections(STATUS_REF_PATH.read_text(encoding="utf-8").splitlines())
        for key, val in ref_sections.items():
            sections.setdefault(key, val)

    parts = [
        "---",
        "tags: [пульс, авто]",
        f"обновлено: {status_date}",
        "источник: STATUS.md",
        "---",
        "",
        "# Статус проекта (авто из STATUS.md)",
        "",
        "> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_status.py`"
        " — править `STATUS.md`, потом перегенерировать.",
        "",
        f"**Срез:** {slice_txt}",
    ]
    count = 0
    for prefix, canonical in SECTIONS:
        body = sections.get(prefix)
        if body is None:
            continue
        count += 1
        parts.append("")
        parts.append(canonical)
        parts.append("")
        parts.append(_sanitize(body))
    parts.append("")
    parts.append("---")
    parts.append("[[Хаб — Канал 15]] · [[Доска]] · [[Пульс проекта]]")
    parts.append("")

    note = "\n".join(parts)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    size = OUT_PATH.stat().st_size
    rel = OUT_PATH.relative_to(REPO)
    print(f"готово: {rel} (секций: {count}, дата: {status_date}, {size} Б)")


if __name__ == "__main__":
    main()
