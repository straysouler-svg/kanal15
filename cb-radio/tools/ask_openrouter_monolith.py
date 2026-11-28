"""Опрос топ-моделей OpenRouter по сегментированию монолита cb_radio.py (28.11, по слову Дмитрия).
Текстовые модели, код не шлём — только структурную карту и зависимости.
Ответы -> reports/openrouter_monolith_advice_*.md
"""
import json
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY = (ROOT / "openrouter_key.txt").read_text(encoding="utf-8").strip()
URL = "https://openrouter.ai/api/v1/chat/completions"
OUT = ROOT / "reports"
OUT.mkdir(exist_ok=True)

MODELS = ["anthropic/claude-opus-5.5", "openai/gpt-5.6-terra-pro", "x-ai/grok-4.7"]

BRIEF = """Ты — эксперт по архитектуре Python-приложений. Помоги решить, как сегментировать монолит, не сломав живой продукт.

КОНТЕКСТ
Офлайн Windows-приложение «Канал 15» (Python 3.13, собирается PyInstaller в один CB-Radio.exe) — фоновый компаньон для симулятора дальнобойщика (ETS2): имитация CB-рации. Читает телеметрию игры из shared memory, играет заранее сгенерированные реплики ~18 персонажей, слушает микрофон по push-to-talk (локальный faster-whisper на CPU), отвечает репликой по смыслу. Один разработчик, продукт живой: бесплатный опенсорс, стримы, автоматическое обновление у пользователей. Релизы частые, откат через бэкап-копию файла (cb_radio.before_*.py) — формальных тестов почти нет, есть симулятор прогона (sim_drive.py, 20 сидов) и --selftest.

МОНОЛИТ: cb_radio.py — 5821 строка, ~370 КБ. Карта секций (номера строк):
- 64-355: загрузка конфига/фраз, журналирование, обработка падений
- 356-482: телеметрия игры (class Game, Fines, Bus — чтение shared memory ETS2)
- 483-777: push-to-talk (winmm joystick API через ctypes, class PTT — 230 строк)
- 778-1202: «колода» реплик (class Deck — выбор фраз, повторы, реакции, иностранцы, плавающий вентиль)
- 1203-1379: квесты/дружба/настроение (обвязка над модулем bonds.py)
- 1380-1625: аудио (DSP degrade, детект конца фразы, class Player — очередь воспроизведения, sounddevice+numpy/scipy)
- 1626-1894: голос игрока (class Ears — запись микрофона, faster-whisper STT)
- 1895-3325: class Operator — ГЛАВНЫЙ класс, 1430 строк, 35 методов: вся оркестровка эфира (кто когда говорит, сценарии, реакции на реплику игрока, погода, время суток, события дороги)
- 3325-3900: арки сюжетов, донаты (поллинг DonationAlerts), стрим-функции (бантер, счётчик зрителей), сцена «гудок», приветствия
- 3888-4346: single instance (socket lock), selftest, диагностика, отправка crash-отчёта (подписанный PUT в S3), редактирование секретов из отчётов
- 4347-5821: main() — разбор аргументов, оверлей OBS, трей, главный цикл

Уже вынесенные модули (строки): intents.py 988 (разбор речи игрока), world.py 834 (дорожная сеть/маршруты), roadlife.py 736, gamecheck.py 677, overlay.py 657 (OBS-оверлей), streampeek.py 546 (метрики YouTube), transport.py 457 + convoy.py 264 (онлайн-конвой), bonds.py 398, cab_bed.py 350 (фон кабины), tray.py 307, updater.py 256, ads.py 238, voicedsp.py 220, horn.py 152, ed25519.py 137, mic.py 87, json_store.py 76, tainik.py 63, report_log.py 31.

ЗАВИСИМОСТИ (requirements.txt, 25 пакетов): numpy, scipy, sounddevice, soundfile, faster-whisper + ctranslate2, av, onnxruntime, huggingface_hub, tokenizers, pynput, pystray, pillow, pygame-ce, requests, PyYAML + транзитивные. Всё это тянется в один exe (~несколько сотен МБ после PyInstaller).

БОЛИ РАЗРАБОТЧИКА
1. class Operator на 1430 строк с 35 методами — центр притяжения всего; внутри всё связано через self и модульные глобалы (PLAYER, VARIANT, TRAY_STATE, OVERLAY, GUEST_HOOK...).
2. Любая правка эфира требует пересборки всего exe; бэкап-файлы копятся (50+ штук cb_radio.before_*.py).
3. Страх: тонны зависимостей (whisper/ctranslate2/onnxruntime) в одном процессе с realtime-аудио и джойстиком; было переполнение памяти от OpenBLAS-потоков (лечится OPENBLAS_NUM_THREADS=1).
4. Параллельные потоки: телеметрия, PTT, запись микрофона, воспроизведение, поллинг донатов — всё в одном процессе, связность через глобалы и threading.

ЖЁСТКИЕ ОГРАНИЧЕНИЯ
- Один exe на выходе (PyInstaller), установщик Inno Setup, автообновление подписанным манифестом.
- Полностью офлайн в рантайме (кроме донатов/обновлений/конвоя — опционально).
- Нельзя менять таймауты STT и приоритеты потоков.
- Один разработчик, нет команды, нет CI с полным покрытием — рискованный рефакторинг может убить продукт.

ВОПРОСЫ
1. Стоит ли вообще сегментировать при живом продукте и одном разработчике? Где граница «монолит нормален»?
2. Если да — целевая структура: на какие модули/пакеты резать cb_radio.py (конкретно по нашей карте секций)? Что вынести ПЕРВЫМ как самый безопасный кандидат?
3. Как расчленять class Operator (1430 строк, 35 методов): по каким осям резать (состояние эфира / сценарии / реакции / расписание), что делать с общим состоянием?
4. Стратегия миграции без потери стабильности: порядок шагов, как выносить куски без формальных тестов (чем страховаться: симулятор, selftest, feature-флаги?), за сколько итераций реально.
5. Зависимости: имеет ли смысл выносить STT (faster-whisper) или DSP в отдельный процесс (multiprocessing) ради изоляции памяти/падений, или это лишняя сложность для офлайн-приложения? Что сказать про размер exe?
6. Что НЕ надо делать: какие модные подходы (микросервисы, DI-контейнеры, event bus, async-переписывание) здесь вредны и почему.

Ответ структурируй по вопросам, по-русски, конкретно под нашу карту секций. Без воды и общих слов про «чистую архитектуру»."""


def ask(model):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": BRIEF}],
        "max_tokens": 4000,
    }).encode("utf-8")
    req = urllib.request.Request(URL, data=body, headers={
        "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.loads(r.read().decode("utf-8"))
        text = d["choices"][0]["message"]["content"]
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError(f"пустой content от {model}: finish={d['choices'][0].get('finish_reason')}")
        name = model.split("/")[1].replace(":", "_")
        (OUT / f"openrouter_monolith_advice_{name}_2026-11-28.md").write_text(
            f"# Совет {model} по сегментированию монолита (28.11.2026)\n\n{text}", encoding="utf-8")
        print(f"OK {model}: {len(text)} chars")
    except Exception as e:
        print(f"FAIL {model}: {e}")


def main():
    threads = [threading.Thread(target=ask, args=(m,)) for m in MODELS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
