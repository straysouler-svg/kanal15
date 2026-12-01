"""Единый раннер генераторов дашбордов Obsidian vault.

Запускает последовательно 12 генераторов:
  - build_vault_shorts.py    (Промо/Очередь Shorts.md)
  - build_vault_metrics.py   (Промо/Метрики и Веха.md)
  - build_vault_coverage.py  (Инфра/Покрытие реплик.md)
  - build_vault_streams.py   (Пульс/Стримы — сводка.md)
  - build_intents_map.py     (Инфра/Схема интентов.md)
  - build_vault_relations.py (Канон/Граф знакомств.md + секции «Связи» персонажей)
  - build_vault_status.py    (Пульс/Статус (из STATUS).md)
  - build_vault_stress.py    (Инфра/Ударения (авто).md)
  - build_vault_canon.py     (Канон/Запреты канона (авто).md)
  - build_vault_runtime.py   (Инфра/Конфиг и сборки (авто).md)
  - build_vault_music.py     (Промо/Музыка и треклист.md)
  - build_vault_digest.py    (Пульс/Дайджест для локалки.md)

Запуск: build\\venv\\Scripts\\python.exe -X utf8 cb-radio/tools/build_vault_all.py [--quiet-log]

Без флагов — прежнее поведение: вывод каждого генератора идёт в stdout.
С --quiet-log — весь вывод подпроцессов собирается молча, а в
build/vault_sync.log дописывается одна строка «[YYYY-MM-DD HH:MM:SS] OK (12/12)»;
при ошибке — строка ERROR с полным traceback и выводом упавшего подпроцесса,
код возврата 1 (режим для планировщика задач).
"""
import argparse
import subprocess
import sys
import traceback
from datetime import datetime
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
REPO = TOOLS_DIR.parent.parent
LOG_PATH = REPO / "build" / "vault_sync.log"
SCRIPTS = [
    "build_vault_shorts.py",
    "build_vault_metrics.py",
    "build_vault_coverage.py",
    "build_vault_streams.py",
    "build_intents_map.py",
    "build_vault_relations.py",
    "build_vault_status.py",
    "build_vault_stress.py",
    "build_vault_canon.py",
    "build_vault_runtime.py",
    "build_vault_music.py",
    "build_vault_digest.py",
]


def run_all(capture=False):
    """Прогоняет все генераторы по очереди; возвращает число успешных.

    capture=True — stdout/stderr подпроцессов собираются (для --quiet-log);
    при ненулевом коде подпроцесса бросает RuntimeError с его выводом.
    """
    done = 0
    for name in SCRIPTS:
        script = TOOLS_DIR / name
        cmd = [sys.executable, "-X", "utf8", str(script)]
        if capture:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"{name} упал с кодом {res.returncode}\n--- stdout ---\n{res.stdout}"
                    f"\n--- stderr ---\n{res.stderr}"
                )
        else:
            subprocess.run(cmd, check=True)
        done += 1
    return done


def main_quiet():
    """Режим планировщика: ничего не печатает, итог дописывает в build/vault_sync.log."""
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        done = run_all(capture=True)
    except Exception as exc:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{stamp}] ERROR: {exc}\n{traceback.format_exc()}\n")
        return 1
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{stamp}] OK ({done}/{len(SCRIPTS)})\n")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Единый раннер генераторов Obsidian vault (12 скриптов).")
    parser.add_argument("--quiet-log", action="store_true",
                        help="без вывода в stdout; итог одной строкой в build/vault_sync.log")
    args = parser.parse_args()
    if args.quiet_log:
        return main_quiet()
    run_all(capture=False)
    print(f"все генераторы завершены успешно ({len(SCRIPTS)}/{len(SCRIPTS)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
