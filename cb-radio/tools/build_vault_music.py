"""Музыка стрима и треклист -> Obsidian vault.

Источники правды (только чтение):
  promo/stream_music/TRACKLIST.md — треклист фоновой музыки стрима
  build/music/stream/             — принятые mp3 (подсчёт, если папка есть)
  build/music/_rejected/          — отклонённые mp3 (подсчёт, если папка есть)
  D:/ace-step-dataset/lokr_chill_xl_out/checkpoints — чекпоинты LoKr (опционально)

Делает:
  vault/Промо/Музыка и треклист.md — сводка по файлам и чекпоинтам + треклист.

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_music.py
"""
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
VAULT = REPO / "vault"
TRACKLIST_PATH = REPO / "promo" / "stream_music" / "TRACKLIST.md"
STREAM_DIR = REPO / "build" / "music" / "stream"
REJECTED_DIR = REPO / "build" / "music" / "_rejected"
CKPT_DIR = Path("D:/ace-step-dataset/lokr_chill_xl_out/checkpoints")
OUT_PATH = VAULT / "Промо" / "Музыка и треклист.md"


def _count_mp3(folder):
    if not folder.exists():
        return None
    return len(list(folder.glob("*.mp3")))


def _checkpoints():
    """Список чекпоинтов LoKr (*.ckpt и директорий эпох); None — каталог недоступен."""
    try:
        return sorted(p.name for p in CKPT_DIR.iterdir() if p.is_dir() or p.suffix == ".ckpt")
    except OSError:
        return None


def main():
    today = date.today().isoformat()
    stream_cnt = _count_mp3(STREAM_DIR)
    rejected_cnt = _count_mp3(REJECTED_DIR)
    ckpts = _checkpoints()

    summary = [
        f"- Принятых mp3 в `build/music/stream/`: **{stream_cnt if stream_cnt is not None else 'папки нет'}**.",
        f"- Отклонённых mp3 в `build/music/_rejected/`: **{rejected_cnt if rejected_cnt is not None else 'папки нет'}**.",
    ]
    if ckpts is None:
        summary.append("- Чекпоинты LoKr: каталог `D:/ace-step-dataset/lokr_chill_xl_out/checkpoints` недоступен.")
    elif ckpts:
        summary.append(f"- Чекпоинты LoKr ({len(ckpts)}): " + ", ".join(f"`{c}`" for c in ckpts) + ".")
    else:
        summary.append("- Чекпоинты LoKr: каталог пуст.")

    lines = TRACKLIST_PATH.read_text(encoding="utf-8").splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines.pop(0)
    tracklist = "\n".join(lines).rstrip()

    note = f"""---
tags: [промо, музыка, авто]
обновлено: {today}
источник: promo/stream_music/TRACKLIST.md
---

# Музыка и треклист

> Эта заметка генерируется скриптом `cb-radio/tools/build_vault_music.py` — править источники (`promo/stream_music/TRACKLIST.md`), потом перегенерировать.

## Сводка

{chr(10).join(summary)}

## Треклист

{tracklist}

---
[[Хаб — Канал 15]] · [[Стрим и OBS]]
"""
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(note, encoding="utf-8")
    print(f"готово: {OUT_PATH.relative_to(REPO)} (stream: {stream_cnt}, rejected: {rejected_cnt}, "
          f"чекпоинтов: {len(ckpts) if ckpts else 0})")


if __name__ == "__main__":
    main()
