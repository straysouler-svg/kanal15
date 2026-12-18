"""CB radio for ETS2, level 3: rare idle chatter from pre-generated phrases.

Runs in the background next to the game. Plays one random phrase every few minutes
while you drive; silent when the game is paused, in a menu, closed, or the engine is off.
Phrases never repeat until all of them have been heard (state survives restarts).

  cb_radio.py            normal mode (waits for the game)
  cb_radio.py --listen   play every phrase now, one by one, no game needed
  cb_radio.py --now      play one phrase from the deck right now
  cb_radio.py --devices  list audio outputs (for "device" in config.json)
  cb_radio.py --ptt-test print every wheel/joystick button press (to find the push-to-talk number)
Push-to-talk ("ptt" in config.json: SDL device name part + 0-based button): while held, the radio
goes quiet (you are transmitting) and your microphone ("mic" in config.json, default fifine) is recorded;
after release your words are recognised LOCALLY (faster-whisper small, CPU) and understood by intents.py
(topic + who you called by name) - the right person answers with a pre-voiced line.
Last recording: last_ptt.wav (for checking what was heard).
No network is used.
"""
import os

os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
# numpy and scipy each bring OpenBLAS, which reserves ~32 MB per CPU thread (20 here) -> +1.2 GB of commit for
# nothing (we never do big matrix maths). With ETS2 committing 16 GB the system ran out of virtual memory and
# MOZA Pit House died (2026-11-03). One thread is plenty.
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import ctypes  # noqa: E402
import gc  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402
import soundfile as sf  # noqa: E402

from report_log import pick_log_fragment, mask_speech  # noqa: E402  # P0-3 (19.11): фрагмент журнала для отчёта — чистый модуль; 29.11 (аудит A.14): mask_speech — единая маскировка слов игрока
import streampeek  # noqa: E402  # 19.11 (stream_viewers_pilot): счётчик зрителей YouTube — модуль, в рации только узкий вызов (урок 9)
import streamchat  # noqa: E402  # 02.12 (stream_chat_reply_pilot): «Чат отвечает трассе» — чат Twitch/YouTube -> эфир (только stdlib, анонимно)
import voicedsp  # noqa: E402  # 22.11: DSP-модуль голосов проезжих (только foreign.*/streambot/night_mystic, пилот voicedsp_pilot)

ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent   # next to CB-Radio.exe when frozen
CFG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "state.json"
LOG_FILE = ROOT / "cb_radio.log"

AUDIO = ROOT / "audio" / "level3"
SCENES = ROOT / "audio" / "scenes"
FX = ROOT / "audio" / "fx"
REACT = ROOT / "audio" / "reactions"
PHRASES_JSON = ROOT / "phrases" / "level3_eleven.json"
PERSONAL_PHRASES = ROOT / "phrases" / "personal_local.json"   # локальный личный оверлей (Железяка): не в git, не в релиз
AUDIO_ROOT = ROOT / "audio"

# 29.11 (предрелизный аудит B.1): признак «нет консоли» считаем ЗДЕСЬ, до main() — main переназначает
# sys.stdout на devnull, после чего любая проверка «sys.stdout is None» навсегда ложна (pythonw/exe
# теряли диалог повторного запуска, --quit и понятный crash-box)
WINDOWLESS = sys.stdout is None


def load_phrases():
    """level3_eleven.json + локальный overlay personal_local.json. Оверлей ТОЛЬКО дописывает
    строки в конец пулов reactions (позиции озвученного/manifest.json не сдвигаются).
    Файла нет или он битый -> голый эфир (релиз без личного пула работает).
    29.11 (аудит A.3): битый основной файл — ПОНЯТНАЯ ошибка в журнал, а не безмолвный краш."""
    try:
        d = json.loads(PHRASES_JSON.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as e:
        log(f"файл фраз {PHRASES_JSON.name} битый/не читается: {e!r}", ch="ОШИБКА")
        raise
    try:
        p = json.loads(PERSONAL_PHRASES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return d
    for g, kinds in (p.get("reactions") or {}).items():
        if not isinstance(kinds, dict):
            continue
        dst = d.setdefault("reactions", {}).setdefault(g, {})
        if not isinstance(dst, dict):
            continue
        for k, lines in kinds.items():
            if isinstance(lines, list):
                dst.setdefault(k, []).extend(lines)
    return d


def snd(p):
    """A sound file as .wav or, in a shared (compressed) build, .ogg (Opus) - whichever exists."""
    p = Path(p)
    if p.exists():
        return p
    o = p.with_suffix(".ogg")
    return o if o.exists() else p


def snd_glob(d, pattern):
    """glob for sounds in either format ("*.wav" also finds the .ogg ones), one per name."""
    seen = {}
    for ext in (".wav", ".ogg"):
        for f in Path(d).glob(pattern.replace(".wav", ext)):
            seen.setdefault((f.parent, f.stem), f)
    return sorted(seen.values())


# ---- which version of the lines that call the player by name (config "variant", 2026-11-04):
# "" = the original (Железяка), "kirill" = for Кирилл, "neutral" = no name (public build).
VARIANT = ""
BUILD_NAME = ""               # config "build" (set by pack_release): kirill / <customer> -> reactions/only_<build>
HANDLE_LINES = set()          # "reactions/player/greet/01", ... - lines that call the player by name


def load_variant(cfg):
    global VARIANT, BUILD_NAME
    BUILD_NAME = str(cfg.get("build") or "")
    VARIANT = str(cfg.get("variant") or "")
    if not VARIANT:
        return
    try:
        d = load_phrases()
        for sid, ls in d.get("scenes", {}).items():
            for i, ln in enumerate(ls, 1):
                if "v_neutral" in ln:
                    HANDLE_LINES.add(f"scenes/{sid}/{i:02d}")
        for g, ks in d.get("reactions", {}).items():
            if g.startswith("_"):
                continue
            for k, ls in ks.items():
                if k.startswith("_"):
                    continue
                for i, ln in enumerate(ls, 1):
                    if "v_neutral" in ln:
                        HANDLE_LINES.add(f"reactions/{g}/{k}/{i:02d}")
    except (OSError, ValueError):
        pass


def _rel(p):
    try:
        return Path(p).relative_to(AUDIO_ROOT).with_suffix("").as_posix()
    except ValueError:
        return None


def _tmp_wav(name):
    """Временный wav для обработанного звука (_foreign.wav/_murmur.wav). 29.11 (предрелизный аудит
    A.11): пишем в %TEMP%\\kanal15, а не в ROOT — установка в Program Files без прав записи роняла
    ответ иностранцу и ночной мурмур. Базовые имена СОХРАНЯЮТСЯ: на path.name опираются проверки
    в Player.file() и гейт cab_bed."""
    d = Path(tempfile.gettempdir()) / "kanal15"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d / name


def variant_of(p):
    """The file to play for this line in the chosen variant; None = this line must not be played
    (it calls the player by a name and has no version for this variant yet)."""
    if not VARIANT:
        return p
    rel = _rel(p)
    if rel is None or rel not in HANDLE_LINES:
        return p
    alt = snd(AUDIO_ROOT / "variants" / VARIANT / (rel + ".wav"))
    return alt if alt.exists() else None
OFFLINE_S = 40 * 60     # after a sign-off the actor is silent this long

GUEST_HOOK = None       # «онлайн-конвой» (convoy.py): хозяин/гость шлют ptt через транспорт
GUEST_QUIET = [0]       # >0 — идёт ответ гостю (онлайн-конвой): дружба и настроение не меняются

DEFAULT_CFG = {
    "actors_off": [],              # 18.11: ключи актёров вне ротации (решение пользователя): не едут в мире и не говорят в эфире; данные не удаляются
    "gap_min_s": 300,          # pause between phrases: random in [min, max]
    "gap_max_s": 720,
    "first_after_s": [60, 180],  # first phrase after this much driving
    "volume": 0.8,
    "device": None,            # None = Windows default output; or part of a device name
    "require_engine_on": True,
    "kerchunk_gap_s": [100, 320],  # empty push-to-talk clicks between phrases; [] = off
    "greet_reply_chance": 0.85,    # someone answers an actor's hello
    "horn_pilot": False,           # «бибикни — гудок», пилот 11.11: триггер ТОЛЬКО голосовой просьба (16.11)
    "hooks_pilot": False,          # зацепки из библии (reactions/hooks/<actor>) после личного вопроса, пилот 15.11
    "arcs_pilot": False,           # 22.11: арка «Ковбой->Сова на кофе», поломки по времени, news_followup, «Кто такая Муся»
    "voicedsp_pilot": False,       # 22.11: DSP-модуль голосов проезжих (voicedsp.py, dsp_profiles.json) — только foreign.*/streambot/night_mystic
    "streambot_pilot": False,      # 22.11: проезжий x_ru (streambot/ru) частично заменяет бантер в режиме стрима
    "foreign_per_hour": 14.0,      # 23.11: целевая плотность проезжих за РЕАЛЬНЫЙ час (вентиль на time.monotonic; регулируется на стриме);
                                   # 24.11: 9.0 -> 9.45 — распоряжение Дмитрия, +5%;
                                   # 27.11: 9.45->14 — решение Дмитрия (дефолт; живой config.json не трогаем)
    "foreign_night_factor": 0.85,  # 25.11: множитель вентиля в ночном окне 23–05 игр. (решение Дмитрия):
                                   # ночь чуть спокойнее дня, но не мёртвая, как при старых 0.5
    "bus_ids": ["vehicle.man.lions_24", "vehicle.scania.touring_23", "vehicle.volvo.9700_23"],   # 23.11: паттерны vehicle id автобусов (RenCloud @2428; полный список моделей из dlc_bus.scs: def/vehicle/bus/)
    "stream_mode_pilot": False,    # «мы на стриме»: пасхалка для стримеров, вкл/выкл фразой, пилот 16.11
    "donation_pilot": False,       # 19.11: донаты DonationAlerts -> голосовое бухгалтерии (пул buh/donation)
    "stream_greet_pilot": False,   # 19.11: при включении режима стрима — голосовое buh/stream_greet через 1-2 мин
    "stream_news_pilot": False,    # 19.11: в режиме стрима каждые 15-25 мин голосовое buh/stream_news (раз за сессию)
    "stream_viewers_pilot": False, # 19.11: бухгалтерия комментирует зрителей YouTube (пул buh/viewers, события из streampeek.py)
    "stream_donate_pitch_pilot": False,  # 19.11: питч донатов (пулы buh/donate_pitch/*, решения в streampeek.pitch_tick)
    "stream_chat_reply_pilot": False,  # 02.12: «Чат отвечает трассе» — обращения зрителей Twitch/YouTube
                                       # по позывным и «!»-команды -> голосовой конвейер (streamchat.py);
                                       # ответы как гостю (GUEST_QUIET): дружба/настроение игрока не меняются
    "twitch_channel": "",              # 02.12: канал Twitch для анонимного IRC-чтения (пусто = не читать)
    "stream_chat_cool_s": 20,          # 02.12: глобальный кулдаун ответов чату, настоящие секунды
    "stream_chat_user_cool_s": 45,    # 02.12: кулдаун на одного зрителя, настоящие секунды
    "stream_chat_ad_cool_s": 300,      # 02.12: кулдаун «!реклама», настоящие секунды
    "stream_chat_allow_roast": True,   # 02.12: False — грубость/подколки зрителей (rude/mock/swear) игнорируются
    "stream_banter_min_s": 150,    # 16.12 (стрим #27, бантер теснил эфир): интервал обращений 150-240 с
    "stream_banter_max_s": 240,    # (было 90-150 с 20.11; бантер звучит ТОЛЬКО в режиме стрима, обычная езда не задета)
    "stream_banter_cool_s": [120, 240],   # 20.11: кулдаун на актёра после обращения (было 180-360)
    "horn_button": {"device": "", "button": None},  # «кнопка гудка» для ответа водителю: как тангента (winmm)
    "ptt": {"device": "", "button": None},  # 29.11 (аудит A.1): пустой дефолт — у руля пользователя нет «R5 Base»;
                                           # 0-based (pygame); ETS2 controls.sii joy.bN = N-1
    "lock_port": 47819,
    "guest": {"port": 47821, "enabled": False},   # «онлайн-конвой» (этап 1): хозяин слушает гостя на 127.0.0.1 (выкл по умолчанию)
    "convoy": {"bind": "127.0.0.1", "pin": "", "host": "127.0.0.1:47821"},
    # этап 2 (21.11, решение пользователя): bind — адрес приёма хозяина (0.0.0.0 = проброс порта на роутере),
    # pin — ОБЯЗАТЕЛЕН для внешних подключений (пустой = только localhost, как этап 1); host — адрес хозяина у гостя
    "update": {"url": "", "channel": "public", "auto": True},   # tools/pack_release.py fills url + channel per build
    "gigaam_pilot": True,          # 24.11: GigaAM v3 — первый движок русского STT (A/B: build/gigaam_ab/report.md, ~25× быстрее);
                                   # фолбэк в whisper: латиница / пусто / обрывок <3 слов без интента.
                                   # Решение Дмитрия 24.11: дефолт ВКЛ, модель идёт в установщике.
                                   # Без модели стартовая самопроверка (Ears._bench) сама выключает пилот — остаётся whisper
    "gigaam_model_dir": "",        # путь к модели GigaAM; пусто = искать models/gigaam-v3 (рядом с рацией), затем build/sherpa-onnx-...
    "ads_pilot": False,            # 25.11: местная реклама в эфире (ads.py) — вентиль по гео из
                                   # build/ads150 (одобрено Испытателем); живой диалог всегда выше (D2)
    "cab_bed_pilot": False,        # 25.11: непрерывный фон кабины у водителей (cab_bed.py) — зацикленная музыка
                                   # стиля актёра / дорожный эмбиент, дакинг под голос. Пилотные актёры — с wet-рендером
                                   # БЕЗ music-экстры (rerender_actor.py --nomusic), иначе двойная музыка
    "director_pilot": False,       # 18.12: AI Director (director.py) — кривая темпа, utility-скоринг колоды, паузы/реклама
    "semantic_intent_pilot": False,  # 18.12: Ступень 2 (intent_semantic.py) — ONNX rubert-tiny2 fallback при промахе стемов
    "return_back_pilot": False,    # 18.12: возвращение игрока после отсутствия (director_state.json, пул return_back/<tier>)
    "streamer_director_pilot": False,  # 18.12: «Режиссёр за кадром» (streamer_director.py) — подсказки хуков для Shorts
    "streamer_director_first_s": [240, 360],   # первый хук после включения режима стрима (настоящие сек)
    "streamer_director_min_s": 420,            # интервал между хуками: min..max настоящих секунд
    "streamer_director_max_s": 660,
    "exit_with_game": True,
    "exit_with_game_delay_s": 12.0,
}


def log(msg, ch=None, tb=None):
    """Журнал рации (переделка 09.11, спека в STATUS.md; P1-9 19.11): append-only,
    строки пишутся В ХРОНОЛОГИЧЕСКОМ порядке (новые — в конец файла), порциями-буфером
    под lock (I/O вне lock), схлопывание повторов ×N, префиксы-каналы [эфир]/[тангента]/
    [дружба]/[тех]/[ОШИБКА], тех. шум — только при --verbose, кап ~10 МБ (старые строки —
    в cb_radio_archive.log), ошибки с traceback — в cb_radio_errors.log."""
    now = datetime.now()
    if ch is None:
        low = msg.lower()
        ch = ("ОШИБКА" if low.startswith(("traceback", "ошибк", "error", "крэш"))
              else "тангента" if low.startswith("тангента")
              else "дружба" if low.startswith(("дружба", "настроение", "переход"))
              else "тех" if low.startswith(("компания", "обновления", "плагин", "значок", "папка рации",
                                            "доставки", "установщик", "тангента через", "winmm", "selftest"))
              else "эфир")
    if ch == "тех" and not VERBOSE:
        return
    line = f"{now:%H:%M:%S} [{ch}] {msg}"
    try:
        print(line, flush=True)
    except (UnicodeEncodeError, OSError, ValueError, AttributeError):
        pass    # a cp1251 console can't print «→» (06.11: the radio died on start); the log file is what matters
    if ch == "ОШИБКА":
        _err_write(line, tb or "")
    with _log_lock:                                   # P1-9: dedup+append атомарно, гонок потоков нет
        if _log_buf and _log_buf[-1][0] == line:
            _log_buf[-1][1] += 1
            return
        _log_buf.append([line, 1])
    now_m = time.monotonic()
    if now_m - _flush_t[0] > _FLUSH_EVERY:
        _flush_log(auto=True)             # 29.11 (аудит B.14): таймерный флаш перепроверяет _flush_t под локом


LOG_CAP = 10 * 1024 * 1024            # головной cb_radio.log ~10 МБ, хвост — в архив
ERR_CAP = 5 * 1024 * 1024
ARC_KEEP = 90 * 1024 * 1024           # архив: одна ротация, суммарно ≤100 МБ
ERR_FILE = ROOT / "cb_radio_errors.log"
ARC_FILE = ROOT / "cb_radio_archive.log"
VERBOSE = "--verbose" in sys.argv
_FLUSH_EVERY = 2.0
_log_buf = []          # [[text, count]] — порция до флаша (доступ — только под _log_lock)
_log_lock = threading.Lock()          # P1-9: защита буфера; файловый I/O флаша — ВНЕ lock
_flush_t = [time.monotonic()]


_flush_lock = threading.Lock()        # 29.11 (аудит B.14): тело флаша (запись + ротация) — атомарно
_err_lock = threading.RLock()         # 29.11 (аудит B.14): _err_write/_ERR_SEEN зовутся из любых потоков
_ERR_SEEN_MAX = 200                   # потолок словаря ошибок (динамические тексты не раздувают его)


def _err_write(head, tb_text):
    """cb_radio_errors.log (11.11): каждая запись с датой; стек — при первом появлении,
    повторы той же ошибки — счётчиком «×N» в заголовке, трассировка один раз.
    29.11 (аудит B.14): всё под _err_lock (excepthook'и зовут из разных потоков); в _ERR_SEEN
    храним и ТЕКУЩИЙ заголовок в файле — повторы ×3, ×4… обновляют ту же строку (раньше со
    второго повтора replace не находил «hdr\\n» и плодил новые заголовки-дубли)."""
    now = datetime.now()
    with _err_lock:
        ent = _ERR_SEEN.get(head)
        try:
            old = ERR_FILE.read_text(encoding="utf-8", errors="replace") if ERR_FILE.exists() else ""
            if ent is None:
                hdr = f"{now:%Y-%m-%d} {head}"
                while len(_ERR_SEEN) >= _ERR_SEEN_MAX:      # FIFO: самые старые заголовки уходят
                    _ERR_SEEN.pop(next(iter(_ERR_SEEN)))
                _ERR_SEEN[head] = [1, hdr, hdr]             # count, базовый заголовок, заголовок в файле
                rec = hdr + "\n" + (tb_text.strip() + "\n" if tb_text.strip() else "") + "\n"
                body = rec + old
            else:
                ent[0] += 1
                new_hdr = f"{ent[1]}  ×{ent[0]}"
                body = old.replace(ent[2] + "\n", new_hdr + "\n", 1)
                ent[2] = new_hdr
                if body == old:                      # заголовок не нашёлся (кап обрезал) — пишем заново
                    body = new_hdr + "\n" + old
            enc = body.encode("utf-8")
            if len(enc) > ERR_CAP:
                body = enc[: ERR_CAP // 2].decode("utf-8", "ignore")
            ERR_FILE.write_text(body, encoding="utf-8")
        except OSError:
            pass


_ERR_SEEN = {}          # head -> [count, базовый заголовок, текущий заголовок в файле]; ≤ _ERR_SEEN_MAX


def _rotate_log(old):
    """LOG_CAP превышен (вызывается под _flush_lock): весь текущий лог — в голову архива (суммарно
    ≤ ARC_KEEP), в головном журнале остаётся свежая половина. 29.11 (аудит B.14): прежний архив
    НЕ читаем целиком в RAM (до 90 МБ) — потоково, только префикс, который ещё влезает под кап;
    срезы — строго по границе строки \\n (UTF-8 символы не рвём)."""
    half = len(old) // 2
    cut = old.find(b"\n", half)                     # граница строки, не середина UTF-8 символа
    keep = old[cut + 1:] if cut >= 0 else old[half:]
    try:
        tmp = ARC_FILE.with_name(ARC_FILE.name + ".tmp")
        truncated = False
        with open(tmp, "wb") as out:
            head = old[:ARC_KEEP]                   # как прежде: (old + arc_old)[:ARC_KEEP]
            out.write(head)
            truncated = len(old) > len(head)        # текущий лог сам не влез под кап
            left = ARC_KEEP - len(head)             # сколько прежнего архива ещё влезает под кап
            if left > 0 and ARC_FILE.exists():
                with open(ARC_FILE, "rb") as f:
                    while left > 0:
                        b = f.read(min(1 << 20, left))
                        if not b:
                            break
                        out.write(b)
                        left -= len(b)
                    truncated = truncated or bool(f.read(1))   # в прежнем архиве остался хвост
        if truncated:                               # кап разрезал строку — отступаем к последнему \n
            with open(tmp, "r+b") as f:
                sz = f.seek(0, 2)
                back = min(sz, 1 << 16)
                f.seek(sz - back)
                p = f.read().rfind(b"\n")
                if 0 <= p < back - 1:
                    f.truncate(sz - back + p + 1)
        os.replace(tmp, ARC_FILE)
    except OSError:
        pass
    try:
        LOG_FILE.write_bytes(keep)                  # хронология: режем СТАРЫЕ строки с головы
    except OSError:
        pass


def _flush_log(auto=False):
    """Записать накопленную порцию В КОНЕЦ файла (append-only, хронология — P1-9).
    Под _log_lock буфер меняется на свежий пустой список (записи, пришедшие во время
    записи chunk, НЕ теряются и не стираются), файловый I/O — вне _log_lock; всё тело
    (включая ротацию) — под _flush_lock. 29.11 (аудит B.14): auto=True (таймер из log())
    внутри лока перепроверяет _flush_t[0] — если другой поток только что сбросил буфер,
    выходим (гонка ротации исключена); явный вызов (перед выходом) пишет всегда.
    При превышении капа старые строки (голова файла) уходят в архив."""
    with _flush_lock:
        now_m = time.monotonic()
        if auto and now_m - _flush_t[0] <= _FLUSH_EVERY:
            return
        _flush_t[0] = now_m
        with _log_lock:
            if not _log_buf:
                return
            chunk = "".join(t + (f"  ×{n}" if n > 1 else "") + "\n" for t, n in _log_buf)
            _log_buf[:] = []
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(chunk)
            if LOG_FILE.stat().st_size > LOG_CAP:
                _rotate_log(LOG_FILE.read_bytes())
        except OSError:
            pass


def _flush_and_exit(code=0):
    """29.11 (предрелизный аудит A.15): os._exit обходит atexit(_flush_log) — журнал терял
    последние ~2 с записей (включая строку «выход …»). Сначала флаш, потом выход."""
    try:
        _flush_log()
    finally:
        os._exit(code)


def _log_excepthook(exc_type, exc, tb):
    import traceback
    from datetime import datetime as _dt
    _err_write(f"{_dt.now():%H:%M:%S} [ОШИБКА] {exc_type.__name__}: {exc}",
               "".join(traceback.format_exception(exc_type, exc, tb)))
    sys.__excepthook__(exc_type, exc, tb)


sys.excepthook = _log_excepthook
try:
    def _thread_excepthook(a):
        import traceback
        from datetime import datetime as _dt
        _err_write(f"{_dt.now():%H:%M:%S} [ОШИБКА] поток {a.thread.name if a.thread else '?'}: "
                   f"{a.exc_type.__name__}: {a.exc_value}",
                   "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_tb)))

    threading.excepthook = _thread_excepthook
except (AttributeError, OSError):
    pass
import atexit  # noqa: E402
atexit.register(_flush_log)


CFG_LOCK = threading.RLock()      # 29.11 (аудит A.3): все чтения/записи config.json — под одним локом
                                  # (трей, главный цикл, диалоги); запись — атомарная, через json_store


def save_cfg(cfg):
    """Атомарно сохранить конфиг на диск (json_store: temp -> fsync -> replace, старое в .bak).
    Вызывать под CFG_LOCK (внутри тоже берётся — RLock)."""
    import json_store
    with CFG_LOCK:
        json_store.save_json(CFG_FILE, cfg, log=log, indent=2)


def update_cfg(mutator):
    """Прочитать config.json (откат к .bak/default при повреждении), применить mutator(cur) к словарю
    на диске и атомарно сохранить. Потокобезопасно. -> словарь, который ушёл на диск."""
    import json_store
    with CFG_LOCK:
        cur = json_store.load_json(CFG_FILE, log=log)
        if not isinstance(cur, dict):
            cur = {}
        mutator(cur)
        json_store.save_json(CFG_FILE, cur, log=log, indent=2)
        return cur


def load_cfg():
    """DEFAULT_CFG + config.json. Битый JSON — откат к .bak, далее к DEFAULT_CFG с записью в журнал
    (29.11, аудит A.3): старт раньше умирал на json.loads до входа в главный цикл."""
    import json_store
    cfg = dict(DEFAULT_CFG)
    try:
        got = json_store.load_json(CFG_FILE, log=log)
    except Exception as e:
        log(f"config.json не прочитался ({e!r}) — настройки по умолчанию", ch="ОШИБКА")
        got = None
    if isinstance(got, dict):
        cfg.update(got)
    elif got is not None:
        log("config.json: содержимое не словарь — настройки по умолчанию", ch="ОШИБКА")
    if not CFG_FILE.exists():
        try:
            save_cfg(cfg)                    # первый запуск: создать файл дефолтами
        except OSError as e:
            log(f"config.json не создался: {e!r}")
    return cfg


# ---------------------------------------------------------------- telemetry
_k = ctypes.WinDLL("kernel32", use_last_error=True)
_k.OpenFileMappingW.restype = ctypes.c_void_p
_k.MapViewOfFile.restype = ctypes.c_void_p
_k.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
_k.CloseHandle.argtypes = [ctypes.c_void_p]
_k.UnmapViewOfFile.restype = ctypes.c_int
_k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]


class _MEMINFO(ctypes.Structure):
    """MEMORY_BASIC_INFORMATION (x64) — для VirtualQuery: проверяем RegionSize отображённой области."""
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", ctypes.c_uint32), ("PartitionId", ctypes.c_uint16),
                ("RegionSize", ctypes.c_size_t), ("State", ctypes.c_uint32),
                ("Protect", ctypes.c_uint32), ("Type", ctypes.c_uint32)]


_k.VirtualQuery.restype = ctypes.c_size_t
_k.VirtualQuery.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MEMINFO), ctypes.c_size_t]


def _view_size(p):
    """Размер отображённой области по указателю p (0 при сбое). 29.11 (аудит B.13): телеметрию
    читаем только в пределах реального RegionSize — иначе нативный Access Violation (C0000005),
    если в системе открыт урезанный сегмент старой копии плагина."""
    if not p:
        return 0
    i = _MEMINFO()
    try:
        if not _k.VirtualQuery(ctypes.c_void_p(p), ctypes.byref(i), ctypes.sizeof(i)):
            return 0
        return int(i.RegionSize)
    except Exception:
        return 0


class Game:
    """Is the player driving right now? Reads Local\\SimTelemetryETS2 (Funbit plugin, already installed)."""

    def __init__(self):
        self._p = None
        self._last_t = None
        self._last_change = 0.0

    def _open(self):
        h = _k.OpenFileMappingW(4, False, "Local\\SimTelemetryETS2")
        if h:
            self._p = _k.MapViewOfFile(h, 4, 0, 0, 0)
            # 29.11 (аудит A.10): handle маппинга после MapView держать не нужно — view ссылается
            # на объект сам; открытый handle течь каждый переподключением не должен
            _k.CloseHandle(h)

    def close(self):
        """29.11 (аудит A.10): отпустить view (игра закрыта дольше 10 с). При новом запуске ETS2
        state()/_open() откроет память заново — иначе держали бы мёртвый сегмент старой сессии."""
        if self._p:
            try:
                _k.UnmapViewOfFile(self._p)
            except Exception:
                pass
            self._p = None
        self._last_t = None

    def state(self, require_engine):
        if not self._p:
            self._open()
            if not self._p:
                return "no_game"
        if _view_size(self._p) < 600:            # сегмент меньше ожидаемого (чужая/старая копия) — читать нельзя
            self.close()
            return "no_game"
        b = ctypes.string_at(self._p, 600)
        t, paused = struct.unpack_from("<II", b, 0)
        now = time.monotonic()
        if t != self._last_t:
            self._last_t, self._last_change = t, now
        if paused:
            return "paused"
        if now - self._last_change > 3:      # game time frozen: closed or loading
            return "no_game"
        if require_engine and not b[585]:
            return "engine_off"
        return "driving"

    def wipers(self):
        """Your wipers are on = it rains around you (Funbit map byte 581)."""
        if not self._p or _view_size(self._p) < 600:
            return False
        return bool(ctypes.string_at(self._p, 600)[581])

    def lights_high(self):
        """Дальний свет включён (Funbit map byte 592 = lightsBeamHigh, структура Funbit 11.11;
        вживую ещё не проверен — см. prompts/report_shturman_2026-11-11.md). «Моргание» = нарастающий фронт."""
        if not self._p or _view_size(self._p) < 600:
            return False
        return bool(ctypes.string_at(self._p, 600)[592])

    def pos(self):
        """(x, z, game minutes) - truck world position and the game clock (minutes since game start)."""
        if not self._p or _view_size(self._p) < 200:
            return None
        b = ctypes.string_at(self._p, 200)
        x, _, z = struct.unpack_from("<3f", b, 40)
        return x, z, struct.unpack_from("<I", b, 160)[0]


def parse_scs_telemetry(buf):
    """Чистый разбор RenCloud scs-sdk-plugin v1.12.1 (Local\\SCSTelemetry) для /telemetry (контракт v2).
    Смещения — design_telemetry_2026-11-11.md; NaN/Inf -> 0.0; короткий буфер (<1590) -> {};
    события/прицеп читаются только при достаточной длине буфера (4304/4306/4308/4309/6081)."""
    if not buf or len(buf) < 1590:
        return {}

    def _f(off):
        v = struct.unpack_from("<f", buf, off)[0]
        return v if math.isfinite(v) else 0.0

    def _w(off):
        v = _f(off)
        return min(1.0, max(0.0, v))

    gear = struct.unpack_from("<i", buf, 504)[0]
    if gear == 0 and bool(buf[1587]):           # lightsReverse при нейтрали -> задняя (-1)
        gear = -1
    rest_stop = struct.unpack_from("<i", buf, 500)[0]
    return {
        "speed_kmh": round(abs(_f(948)) * 3.6, 1),
        "speed_limit_kmh": round(max(0.0, _f(1068) * 3.6), 1),
        "gear": gear,
        "brake": 1.0 if buf[1586] else 0.0,
        "rain": bool(buf[1577]),
        "lights_high": bool(buf[1584]),
        "blinker_left": bool(buf[1578]),
        "blinker_right": bool(buf[1579]),
        "fuel_low": bool(buf[1570]),
        "rest_low": bool(0 < rest_stop < 60),
        "rpm": max(0, int(round(_f(952)))),
        "park_brake": bool(buf[1566]),
        "cruise_on": bool(buf[1589]),
        "cruise_kmh": round(max(0.0, _f(988) * 3.6), 1),
        "lights_low": bool(buf[1583]),
        "lights_hazard": bool(buf[1588]),
        "lights_beacon": bool(buf[1585]),
        "wear_max": max(_w(1036), _w(1040), _w(1044), _w(1048), _w(1052)),
        "fuel_range_km": round(max(0.0, _f(1008)), 1),
        "cargo_mass_t": round(max(0.0, _f(748) / 1000.0), 1),
        "job_delivered": bool(buf[4303]) if len(buf) >= 4304 else False,
        "toll_ev": bool(buf[4305]) if len(buf) >= 4306 else False,
        "ferry_ev": bool(buf[4306] or buf[4307]) if len(buf) >= 4308 else False,
        "refuel_ev": bool(buf[4308]) if len(buf) >= 4309 else False,
        "trailer_attached": bool(buf[6080]) if len(buf) >= 6081 else False,
    }


class Fines:
    """Your fines from the SimHub telemetry map (Local\\SHSCSTelemetry; offsets found 2026-11-03:
    offence string @3436, amount int32 @4216, flag @4304). poll() -> offence string once per new fine."""
    def __init__(self):
        self._p, self._last = None, None

    def close(self):
        """29.11 (аудит A.10): отпустить view — при новом запуске ETS2 poll() откроет память заново."""
        if self._p:
            try:
                _k.UnmapViewOfFile(self._p)
            except Exception:
                pass
            self._p = None

    def dest(self):
        """Destination city id of your job (offset found 2026-11-04 with tools/probe_job.py), "" = no job."""
        if not self._p or _view_size(self._p) < 2748:      # 2684 + 64 (аудит B.13: не читаем за границей)
            return ""
        return ctypes.string_at(self._p + 2684, 64).split(b"\0")[0].decode("ascii", "replace")

    def poll(self):
        if not self._p:
            # 1.26: our own RenCloud plugin first (ships with the radio), SimHub's renamed copy as a fallback
            for name in ("Local\\SCSTelemetry", "Local\\SHSCSTelemetry"):
                h = _k.OpenFileMappingW(4, False, name)
                if h:
                    self._p = _k.MapViewOfFile(h, 4, 0, 0, 0)
                    _k.CloseHandle(h)     # 29.11 (аудит A.10): handle после MapView закрываем сразу
                    log("штрафы и заказ: читаю " + name.split(chr(92))[-1])
                    break
            if not self._p:
                return None
        if _view_size(self._p) < 4400:                      # урезанный сегмент старого плагина — читать нельзя
            self.close()
            return None
        b = ctypes.string_at(self._p, 4400)
        offence = b[3436:3500].split(b"\0")[0].decode("ascii", "replace")
        sig = (offence, struct.unpack_from("<i", b, 4216)[0], struct.unpack_from("<i", b, 4304)[0])
        if self._last is None:
            self._last = sig                 # whatever was there before we started is old news
            return None
        if sig != self._last and offence:
            self._last = sig
            return offence
        self._last = sig
        return None

    def truck_telemetry(self):
        """Телеметрия грузовика (RenCloud Local\\SCSTelemetry) для /telemetry; сбой/короткий view -> {}.
        Сегмент 1590..4399 НЕ закрываем здесь (его размер разберёт штатный poll())."""
        try:
            if not self._p:
                for name in ("Local\\SCSTelemetry", "Local\\SHSCSTelemetry"):
                    h = _k.OpenFileMappingW(4, False, name)
                    if h:
                        self._p = _k.MapViewOfFile(h, 4, 0, 0, 0)
                        _k.CloseHandle(h)     # handle после MapView закрываем сразу
                        break
                if not self._p:
                    return {}
            sz = _view_size(self._p)
            if sz < 1590:
                return {}
            b = ctypes.string_at(self._p, min(sz, 6084))
            return parse_scs_telemetry(b)
        except Exception:
            return {}


def bus_match(vid, bus_ids):
    """23.11: True, если vehicle id (vehicle.volvo.9700_23 и т.п.) содержит любой паттерн из bus_ids.
    Чистая функция — стенд и моки гоняют без телеметрии."""
    return any(p and p in vid for p in (bus_ids or ()))


class Bus:
    """23.11: детектор автобусного DLC ETS2. Vehicle id игрока — из RenCloud Local\\SCSTelemetry @2428
    (64-байтовый null-terminated слот; замер вживую на Volvo 9700, разметка RenCloud не менялась).
    is_bus(bus_ids) -> True, если игрок сейчас за рулём автобуса. Паттерны id — в cfg["bus_ids"]."""
    def __init__(self):
        self._p = None

    def close(self):
        """29.11 (аудит A.10): отпустить view — при новом запуске ETS2 _attach() откроет память заново."""
        if self._p:
            try:
                _k.UnmapViewOfFile(self._p)
            except Exception:
                pass
            self._p = None

    def _attach(self):
        if self._p:
            return True
        for name in ("Local\\SCSTelemetry", "Local\\SHSCSTelemetry"):   # тот же файл, что читает Fines
            h = _k.OpenFileMappingW(4, False, name)
            if h:
                self._p = _k.MapViewOfFile(h, 4, 0, 0, 0)
                _k.CloseHandle(h)         # 29.11 (аудит A.10): handle после MapView закрываем сразу
                log("автобусный DLC: читаю " + name.split(chr(92))[-1])
                return True
        return False

    def is_bus(self, bus_ids):
        if not self._attach():
            return False
        if _view_size(self._p) < 2492:                          # 2428 + 64 (аудит B.13: не читаем за границей)
            self.close()
            return False
        vid = ctypes.string_at(self._p + 2428, 64).split(b"\0")[0].decode("ascii", "replace")
        return bus_match(vid, bus_ids)


class GameExitWatch:
    """Стоп-кран: закрывать рацию, когда игра реально закрылась (после того как была замечена в сессии)."""

    def __init__(self):
        self.seen_game = False
        self.gone_since = None

    def step(self, now, st, proc_running, enabled, delay_s=12.0):
        if st != "no_game" or proc_running is True:
            self.seen_game = True
            self.gone_since = None
            return False
        if not enabled or not self.seen_game:
            self.gone_since = None
            return False
        if proc_running is None:
            return False
        if self.gone_since is None:
            self.gone_since = now
            return False
        return (now - self.gone_since) >= max(1.0, float(delay_s))


# ---------------------------------------------------------------- push-to-talk
class _JOYCAPSW(ctypes.Structure):
    _fields_ = ([("wMid", ctypes.c_uint16), ("wPid", ctypes.c_uint16), ("szPname", ctypes.c_wchar * 32)]
                + [(n, ctypes.c_uint) for n in ("wXmin", "wXmax", "wYmin", "wYmax", "wZmin", "wZmax", "wNumButtons",
                                               "wPeriodMin", "wPeriodMax", "wRmin", "wRmax", "wUmin", "wUmax", "wVmin",
                                               "wVmax", "wCaps", "wMaxAxes", "wNumAxes", "wMaxButtons")]
                + [("szRegKey", ctypes.c_wchar * 32), ("szOEMVxD", ctypes.c_wchar * 260)])


class _JOYINFOEX(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint32) for n in ("dwSize", "dwFlags", "dwXpos", "dwYpos", "dwZpos", "dwRpos", "dwUpos",
                                               "dwVpos", "dwButtons", "dwButtonNumber", "dwPOV", "dwR1", "dwR2")]


def _oem_name(vid, pid):
    """Device name Windows shows in joy.cpl ("R5 Base") - winmm itself only says "PC joystick"."""
    import winreg
    key = rf"System\CurrentControlSet\Control\MediaProperties\PrivateProperties\Joystick\OEM\VID_{vid:04X}&PID_{pid:04X}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, key) as k:
                return winreg.QueryValueEx(k, "OEMName")[0]
        except OSError:
            pass
    return ""


def _input_name(key):
    """pynput key/button -> the name config.json stores (one rule for PTT and the rebind dialog)."""
    return key.name if hasattr(key, "name") else (key.char if getattr(key, "char", None) else str(key))


# 29.11 (аудит, регрессия русской раскладки PTT): русская ЙЦУКЕН -> физический VK латинской клавиши
# (Windows даёт клавишам один и тот же VK независимо от раскладки: «м» и «v» — это 86 = ord("V")).
# Без таблицы _vk_of_name('м') давал ord('М') == 1052 — GetAsyncKeyState(1052) всегда 0, привязки «м» мертвы.
_RU_VK = {
    "Й": 0x51, "Ц": 0x57, "У": 0x45, "К": 0x52, "Е": 0x54, "Н": 0x59,
    "Г": 0x55, "Ш": 0x49, "Щ": 0x4F, "З": 0x50, "Х": 0xDB, "Ъ": 0xDD,
    "Ф": 0x41, "Ы": 0x53, "В": 0x44, "А": 0x46, "П": 0x47, "Р": 0x48,
    "О": 0x4A, "Л": 0x4B, "Д": 0x4C, "Ж": 0xBA, "Э": 0xDE,
    "Я": 0x5A, "Ч": 0x58, "С": 0x43, "М": 0x56, "И": 0x42, "Т": 0x4E,
    "Ь": 0x4D, "Б": 0xBC, "Ю": 0xBE, "Ё": 0xC0,
}


def _vk_of_name(name):
    """29.11 (аудит B.10): virtual-key code для односимвольного имени клавиши (физическая клавиша —
    не зависит от раскладки/Shift: «v» и русское «м» — это один vk). Не вычислим -> None,
    тогда сравнение fallback'ится на имена."""
    if isinstance(name, str) and len(name) == 1:
        ch = name.upper()
        if ch.isascii() and ch.isalnum():
            return ord(ch)
        return _RU_VK.get(ch)      # русская буква -> VK физической клавиши; прочий не-ASCII -> None (fallback на имя)
    return None


def _key_vk(key):
    """vk события pynput: у KeyCode — .vk, у enum-клавиш (Key.enter и т.п.) — .value.vk."""
    vk = getattr(key, "vk", None)
    if vk is None:
        vk = getattr(getattr(key, "value", None), "vk", None)
    return vk


_WINMM_LOCK = threading.RLock()    # все вызовы winmm из любого потока — только через него (crash.log 08.11.2026);
                                   # RLock: _scan_winmm лочит и вызывает _winmm_buttons
_WINMM_DLL = None                  # 06.12: единый хэндл winmm с явными сигнатурами (heap corruption 0xc0000374)


def _winmm_dll():
    """Единая точка загрузки winmm: один хэндл на процесс и ЯВНЫЕ сигнатуры ctypes для всех вызовов
    (PTT._start_backend, ptt_test, ptt_rebind_dialog). 06.12 (crash.log: 3x 0xc0000374 в joyGetDevCapsW):
    без argtypes ctypes считает аргументы c_int, а на x64 uJoyID — UINT_PTR (c_size_t), указатели на
    структуры шли без проверки типов. Сигнатуры — по mmsystem.h; sizeof(_JOYCAPSW) == 728 проверен на
    x64 (wMid/wPid WORD, szPname[32] @4, 19 UINT @68, szRegKey[32] @144, szOEMVxD[260] @208 —
    естественное выравнивание совпадает с Win32 JOYCAPSW, _pack_ не нужен)."""
    global _WINMM_DLL
    if _WINMM_DLL is None:
        mm = ctypes.WinDLL("winmm")
        mm.joyGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_uint]  # uJoyID — UINT_PTR на x64
        mm.joyGetDevCapsW.restype = ctypes.c_uint
        mm.joyGetPosEx.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        mm.joyGetPosEx.restype = ctypes.c_uint
        mm.joyConfigChanged.argtypes = [ctypes.c_uint]
        mm.joyConfigChanged.restype = ctypes.c_uint
        mm.joyGetNumDevs.argtypes = []
        mm.joyGetNumDevs.restype = ctypes.c_uint
        _WINMM_DLL = mm
    return _WINMM_DLL


def _winmm_buttons(mm, ids=None):
    """{id: (device name, pressed-buttons bitmask)} of winmm joysticks - shared by PTT and the rebind dialog.
    ctypes отпускает GIL на время нативного вызова, а winmm не потокобезопасен: PTT.poll (main) и опрос
    диалога переназначения (поток pystray, каждые 40 мс) попадали в DLL одновременно и роняли процесс
    heap corruption 0xc0000374 внутри winmm при USB-шторме. Лочим всё перечисление целиком.
    06.12 (crash.log: все 3 падения — именно joyGetDevCapsW по ПУСТЫМ слотам, руль отвалился): сначала
    joyGetPosEx — слот без устройства (rc != 0) пропускаем, joyGetDevCapsW по нему вообще не вызываем;
    перебор ограничен joyGetNumDevs, если ids не заданы явно (старые вызовы (mm, ids) работают как раньше)."""
    if ids is None:
        try:
            with _WINMM_LOCK:
                n = mm.joyGetNumDevs()
        except Exception:
            n = 0
        ids = range(min(16, max(0, n))) if n > 0 else range(16)
    out = {}
    for i in ids:
        caps = _JOYCAPSW()
        ji = _JOYINFOEX()
        ji.dwSize, ji.dwFlags = ctypes.sizeof(ji), 0x80        # JOY_RETURNBUTTONS
        try:
            with _WINMM_LOCK:
                if mm.joyGetPosEx(i, ctypes.byref(ji)) != 0:
                    continue                              # слот пуст — joyGetDevCapsW не дёргаем (краш 0xc0000374)
                if mm.joyGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) != 0:
                    continue
        except Exception:
            continue                                  # winmm отказал — устройство пропускаем, эфир не падает
        out[i] = (_oem_name(caps.wMid, caps.wPid) or f"{caps.wMid:04X}:{caps.wPid:04X}", ji.dwButtons)
    return out


class PTT:
    """Push-to-talk = a wheel button, a keyboard key (1.27) or a mouse button (1.28). Read straight from Windows
    (winmm joyGetPosEx for wheel buttons 0-31, pynput listeners for keyboard/mouse): ~1.5 % of a core. pygame/SDL
    opened all 5 controllers with its own thread and cost 7-20 % (measured 2026-11-03) - it stays only as a fallback
    (button >= 32, winmm can't see the device, or "backend": "pygame" in config ptt). Survives the wheel
    reconnecting (Pit House re-plugs the R5 base when a game starts). 1.28: the tray «переназначить кнопку» applies
    the new button right away - want_rebind is picked up by poll(), in the one thread that touches pynput/SDL."""
    RESCAN_S = 2.0
    MAX_HOLD_S = 45.0    # 29.11 (аудит B.10): удержание дольше — авто-сброс (защита от залипшей тангенты)

    def __init__(self, cfg):
        import queue
        self.down, self.t_down, self.presses = False, 0.0, []
        self._ptt_lock = threading.Lock()    # 29.11 (аудит A.7): down/presses/was_playing — между poll и слушателями
        self._ev_q = queue.Queue()           # события клавиатуры/мыши из потоков pynput — исполняет только poll()
        self.was_playing, self.cut = False, None
        self._ears = None        # set in main() через property ears: microphone + speech recognition
        self._gate_down = False  # 04.12 (mic_gate): состояние USB-тангенты по сигналу микрофона
        self._gate_quiet = 0     # 04.12 (mic_gate): счётчик тихих блоков подряд (дебаунс отпускания)
        self.on_rebind = None    # set in main(): called after rebind() (the mic may need to wake up)
        self.device = cfg.get("device")
        # your own key-up / key-release sounds ("ptt_sounds" in config.json)
        s = cfg.get("ptt_sounds") or {}
        self.snd = {}
        for edge, kind in (("press", s.get("press")), ("release", s.get("release"))):
            f = snd(FX / f"ptt_{edge}_{kind}.wav") if kind else None
            if f and f.exists():
                data, sr = sf.read(f, dtype="float32")
                self.snd[edge] = (data * float(s.get("volume", 0.5)) * float(cfg.get("volume", 0.8)), sr)
        self.want_rebind = None
        self._start_backend(cfg.get("ptt") or {})

    @property
    def ears(self):
        return self._ears

    @ears.setter
    def ears(self, val):
        # 04.12 (mic_gate): смена ушей — старые отцепляем от гейта, новые синхронизируем с бэкендом
        if self._ears is not None and self._ears is not val:
            self._ears.on_block = None
            self._ears.mic_gate = False
        self._ears = val
        self._sync_ears_gate()

    def _sync_ears_gate(self):
        """04.12 (USB-тангента mic_gate): при backend mic_gate кнопки нет — нажатие видно по сигналу
        микрофона, поэтому уши сами шлют блоки в feed_mic_block; при другом бэкенде отцепляем."""
        if self._ears is not None:
            if self.backend == "mic_gate":
                self._ears.mic_gate = True
                self._ears.on_block = self.feed_mic_block
            else:
                self._ears.mic_gate = False
                self._ears.on_block = None

    def _start_backend(self, c):
        """keyboard / mouse / winmm / pygame, in this order; re-runnable at any moment (tray «переназначить кнопку»)."""
        self._gate_down, self._gate_quiet = False, 0     # 04.12 (mic_gate): смена бэкенда — гейт с чистого листа
        self.dev, self.btn = str(c.get("device", "")).lower(), c.get("button")
        self.btn_vk = _vk_of_name(self.btn) if self.dev == "keyboard" else None   # 29.11 (аудит B.10): сравнение по vk
        self.ok = False
        self.backend = None
        self.jid, self.js = None, {}
        self._next_scan, self._names = 0.0, None
        self.listener, self.mm, self.pg = None, None, None
        self.kb_down = False
        if c.get("backend") == "mic_gate" or self.dev == "mic_gate":
            # 04.12: USB-тангента (FamousAudio Usb Audio Device, VID_1B3F&PID_2008) — кнопка в цепи
            # микрофона, ни HID, ни клавиатурных событий нет (замеры: hid_events=0, kb_events=0);
            # нажатие определяем по сигналу микрофона в feed_mic_block (блоки шлют уши Ears)
            self.backend, self.ok = "mic_gate", True
            self._sync_ears_gate()
            log("тангента: USB-тангента (mic_gate — по сигналу микрофона)")
            return
        if self.btn is None:
            return
        if self.dev in ("keyboard", "mouse") and isinstance(self.btn, str):
            # 1.27: keyboard PTT for players without a wheel; 1.28: any mouse button too
            # 29.11 (аудит A.7/B.10): callback'и pynput ТОЛЬКО ставят заявку в очередь — sd.play/sd.stop,
            # ears и PLAYER трогает poll() в единственном потоке опроса; сравнение клавиш — по vk
            # (физическая клавиша, не зависит от раскладки/Shift), fallback — по имени
            try:
                from pynput import keyboard, mouse
                src = keyboard if self.dev == "keyboard" else mouse
                def on_press(key):
                    try:
                        if self._kb_match(key) and not self.kb_down:
                            self.kb_down = True
                            self._ev_q.put("down")
                    except Exception:
                        pass
                def on_release(key):
                    try:
                        if self._kb_match(key) and self.kb_down:
                            self.kb_down = False
                            self._ev_q.put("up")
                    except Exception:
                        pass
                self.listener = src.Listener(on_press=on_press, on_release=on_release)
                self.listener.start()
                self.backend, self.ok = self.dev, True
                log(f"тангента: {self.dev} «{self.btn}»")
                return
            except Exception as e:
                log(f"тангента через pynput не вышла ({e!r})")
        if not isinstance(self.btn, int) or self.btn < 0:
            log(f"тангента: непонятная кнопка {self.btn!r} для устройства «{self.dev}»")
            return
        if self.btn < 32 and c.get("backend", "winmm") == "winmm":
            try:
                self.mm = _winmm_dll()
                self.ji = _JOYINFOEX()
                self.ji.dwSize, self.ji.dwFlags = ctypes.sizeof(self.ji), 0x80        # JOY_RETURNBUTTONS
                self.backend, self.ok = "winmm", True
                self._scan_winmm()
                return
            except Exception as e:
                log(f"тангента через winmm не вышла ({e!r}) — пробую pygame")
        try:
            import pygame
            self.pg = pygame
            pygame.init()
            pygame.joystick.init()
            self._rescan()
            self.backend, self.ok = "pygame", True
        except Exception as e:
            log(f"тангента не работает: {e!r}")

    def rebind(self, c):
        """1.28: switch the button at once (tray «переназначить кнопку рации»): same object, new backend, no restart."""
        if self.down:
            self._release()
        if self.listener:
            try:
                self.listener.stop()
            except Exception:
                pass
        if self.pg:
            try:
                self.pg.quit()        # closes its joysticks; _start_backend inits pygame again if still needed
            except Exception:
                pass
        self.down = False
        self._start_backend(c)
        self._sync_ears_gate()      # 04.12 (mic_gate): уши перецепляются под новый бэкенд без перезапуска
        log(f"тангента: новая кнопка применена ({c.get('device')}, {c.get('button')})")
        if self.on_rebind:
            try:
                self.on_rebind()
            except Exception as e:
                log(f"тангента: после переназначения {e!r}")

    def describe(self):
        """The current button, human-readable — tray menu line and the rebind dialog («Кнопка рации: …»)."""
        if self.backend == "mic_gate":
            return "USB-тангента (по микрофону)"     # 04.12: кнопки как таковой нет — btn тут 0/None
        if not self.ok or self.btn is None:
            return "не найдена"
        if self.dev == "keyboard":
            return f"клавиша {self.btn}"
        if self.dev == "mouse":
            return f"мышь: {self.btn}"
        return f"{self.dev}, кнопка {self.btn}"

    def _scan_winmm(self):
        # 06.12 (crash.log: 3x heap corruption 0xc0000374 внутри winmm): joyConfigChanged из цикла УБРАН
        # совсем — это известный триггер 0xc0000374 при USB-шторме (04.11 16:45, 05.11 10:46, 04.12 16:26).
        # На Win10/11 winmm сам отслеживает приход/уход HID-устройств: переподключение руля ловится
        # опросом joyGetPosEx/joyGetDevCapsW без переинициализации (poll(): err != 0 -> пауза 3 с -> скан).
        try:
            with _WINMM_LOCK:
                devs = _winmm_buttons(self.mm)
        except Exception:
            devs = {}
        found = None
        for i, (name, _) in devs.items():
            if self.jid is None and self.dev and self.dev in name.lower():
                try:
                    with _WINMM_LOCK:
                        ok = self.mm.joyGetPosEx(i, ctypes.byref(self.ji)) == 0
                except Exception:
                    ok = False
                if ok:
                    self.jid, found = i, name
        names = [n for n, _ in devs.values()]
        if names != self._names:
            self._names = names
            log(f"тангента: {'найдена на ' + found if found else 'устройство не найдено'} "
                f"(кнопка {self.btn}, winmm); устройства: {', '.join(names)}")
        self._next_scan = time.monotonic() + self.RESCAN_S

    def _rescan(self):
        self.js = {}
        for i in range(self.pg.joystick.get_count()):
            j = self.pg.joystick.Joystick(i)
            self.js[j.get_instance_id()] = j
        names = [j.get_name() for j in self.js.values()]
        if names == self._names:
            return
        self._names = names
        found = [n for n in names if self.dev in n.lower()]
        log(f"тангента: {'найдена на ' + found[0] if found else 'устройство не найдено'} "
            f"(кнопка {self.btn}, pygame); устройства: {', '.join(names)}")

    def _kb_match(self, key):
        """29.11 (аудит B.10): клавиша — та, что привязана? По vk (физическая клавиша: «v»/«м» — одно),
        fallback на имя, если vk нет ни у привязки, ни у события."""
        if self.btn_vk is not None:
            vk = _key_vk(key)
            if vk is not None:
                return vk == self.btn_vk
        return _input_name(key) == self.btn

    def feed_mic_block(self, block, sr):
        """04.12 (USB-тангента mic_gate): блок микрофона из Ears._cb — кнопка в цепи микрофона, поэтому
        нажатие/отпускание определяем по сигналу. Замер 06.12 (Микрофон (Usb Audio Device), FamousAudio,
        44100 Гц): покой rms ~1.5e-5 / peak 3.1e-5..6e-5; удержание кнопки в тишине rms 0.00009..0.00016 /
        peak 0.00040..0.00073; щелчок нажатия peak 0.101..0.474, отпускания 0.54..0.91 (04.12).
        Порог покоя quiet = (rms < 0.000045) and (peak < 0.00015): >=2.5x запас над покоем и >=2x под
        тихим удержанием. Со старым (rms < 0.0002 / peak < 0.001) тихое удержание проваливалось в quiet
        за 3 блока (~150 мс) — ложный "up", а щелчок отпускания при уже поднятом гейте давал новый
        "down"+"up" (двойное срабатывание звуков тангенты 06.12). Отпускание = 3 тихих блока подряд
        (~150 мс дебаунса): в тишине удержания гейт НЕ отпускается, отпускает только провал в покой.
        Из аудио-потока сюда приходят только пороги и очередь — sd.play/PLAYER трогает poll(), как и
        заявки pynput (аудит A.7)."""
        if self.backend != "mic_gate" or block is None or len(block) == 0:
            return
        rms = float(np.sqrt(np.mean(block * block)))
        peak = float(np.max(np.abs(block)))
        active = (rms >= 0.0004) or (peak >= 0.003)
        quiet = (rms < 0.000045) and (peak < 0.00015)
        if not self._gate_down:
            if active:
                self._gate_down = True
                self._gate_quiet = 0
                self._ev_q.put("down")
        else:
            if quiet:
                self._gate_quiet += 1
                if self._gate_quiet >= 3:
                    self._gate_down = False
                    self._gate_quiet = 0
                    self._ev_q.put("up")
            else:
                self._gate_quiet = 0

    def _sound(self, edge):
        if edge in self.snd:
            try:
                sd.play(*self.snd[edge], device=self.device)   # non-blocking, nothing else plays now
            except Exception as e:
                if self.device:
                    # 29.11 (аудит A.8): устройство из конфига не отвечает — одна попытка с device=None
                    try:
                        sd.play(*self.snd[edge])
                        return
                    except Exception:
                        pass
                log(f"звук тангенты: {e!r}")

    def _press(self):
        # 29.11 (аудит A.7): идемпотентно и под локом — заявки из pynput и опрос winmm/pygame сходятся здесь
        with self._ptt_lock:
            if self.down:
                return
            self.down = True
            self.t_down = time.monotonic()
            self.was_playing, self.cut = PLAYER.playing, PLAYER.speaker
        if PLAYER.playing:
            sd.stop()        # you can't hear the channel while you transmit
        if (PLAYER.cfg or {}).get("ads_pilot") or (PLAYER.cfg or {}).get("stream_chat_reply_pilot"):
            # 29.11 (аудит B.10): реклама ads играет мимо PLAYER (sd.play напрямую) — тангентой глушим и её
            # 02.12 (ревью чат-пилота): «!реклама» из чата играет при ads_pilot=False — глушим и тогда
            try:
                import ads
                ads.stop()
            except Exception:
                pass
        if GUEST_HOOK:                       # онлайн-конвой: вторая рация глушит свой эфир
            GUEST_HOOK("down")
        self._sound("press")
        if self.ears:
            self.ears.start()

    def _release(self):
        with self._ptt_lock:
            if not self.down:
                return
            self.down = False
            dur = time.monotonic() - self.t_down
            was_playing, cut = self.was_playing, self.cut
        job = self.ears.stop() if self.ears else None
        if GUEST_HOOK:                       # онлайн-конвой: эфир у обеих раций снова открыт
            GUEST_HOOK("up")
        with self._ptt_lock:
            self.presses.append((dur, was_playing, cut, job))
        self._sound("release")

    def poll(self):
        if self.want_rebind is not None:      # 1.28: tray «переназначить кнопку» — applied here so pynput/SDL
            c, self.want_rebind = self.want_rebind, None      # calls stay in the one thread that polls
            self.rebind(c)
        # 29.11 (аудит A.7/B.10): заявки клавиатуры/мыши из потоков pynput — исполняем только здесь,
        # в единственном потоке опроса (sd.stop/sd.play напрямую из callback'ов больше не зовём)
        import queue
        try:
            while True:
                ev = self._ev_q.get_nowait()
                if ev == "down":
                    self._press()
                else:
                    self._release()
        except queue.Empty:
            pass
        # 29.11 (аудит B.10): залипшая тангента — авто-сброс по таймауту удержания
        if self.down and time.monotonic() - self.t_down > self.MAX_HOLD_S:
            log(f"тангента: удержание дольше {self.MAX_HOLD_S:.0f} с — авто-сброс (защита от залипания)")
            self.kb_down = False
            self._gate_down, self._gate_quiet = False, 0     # 04.12 (mic_gate): и гейт сбрасываем
            self._release()
        # 29.11 (аудит B.10): клавиатурная тангента — on_release мог быть съеден (UIPI/права администратора/
        # оверлей Steam): сверяемся с физическим состоянием клавиши и сбрасываем залипший kb_down
        if self.backend == "keyboard" and self.btn_vk is not None and (self.kb_down or self.down):
            try:
                if not (ctypes.windll.user32.GetAsyncKeyState(self.btn_vk) & 0x8000):
                    self.kb_down = False
                    if self.down:
                        log("тангента: отпускание потерялось (права/оверлей) — сброс по GetAsyncKeyState")
                        self._release()
            except Exception:
                pass
        if not self.ok:
            return
        try:
            if self.backend in ("keyboard", "mouse", "mic_gate"):
                return                        # pynput/mic_gate только ставят заявки в очередь (разобраны выше)
            if self.backend == "winmm":
                if self.jid is None:
                    if time.monotonic() >= self._next_scan:
                        self._scan_winmm()
                    if self.jid is None:
                        return
                try:
                    with _WINMM_LOCK:
                        err = self.mm.joyGetPosEx(self.jid, ctypes.byref(self.ji))
                except Exception:
                    err = -1
                if err != 0:                                    # unplugged / re-plugged
                    self.jid = None
                    self._next_scan = time.monotonic() + 3.0     # let USB settle before asking winmm again
                    if self.down:
                        self._release()
                    return
                pressed = bool(self.ji.dwButtons >> self.btn & 1)
                if pressed and not self.down:
                    self._press()
                elif not pressed and self.down:
                    self._release()
                return
            for e in self.pg.event.get():
                if e.type in (self.pg.JOYDEVICEADDED, self.pg.JOYDEVICEREMOVED):
                    self._rescan()
                elif e.type in (self.pg.JOYBUTTONDOWN, self.pg.JOYBUTTONUP) and e.button == self.btn:
                    j = self.js.get(e.instance_id)
                    if not j or self.dev not in j.get_name().lower():
                        continue
                    if e.type == self.pg.JOYBUTTONDOWN and not self.down:
                        self._press()
                    elif e.type == self.pg.JOYBUTTONUP and self.down:
                        self._release()
        except Exception as e:
            log(f"тангента: {e!r}")


# ---------------------------------------------------------------- deck
# deck items: "<actor>/NN" (single phrase) or "scene/<id>" (several transmissions in a row)
def all_phrases():
    singles = [f"{p.parent.name}/{p.stem}" for p in snd_glob(AUDIO, "*/*.wav")]
    scenes = [f"scene/{d.name}" for d in SCENES.glob("*") if (d / "scene.json").exists()
              and all(variant_of(snd(f)) is not None for f in snd_glob(d, "[0-9][0-9].wav"))]
    return sorted(singles + scenes)


def load_roles():
    """{actor: {"greet": {"actor/NN"}, "signoff": {...}}} from the phrases file."""
    roles = {}
    try:
        data = load_phrases()
        for key, a in data["actors"].items():
            roles[key] = {r: {f"{key}/{n:02d}" for n in a.get(r, [])} for r in ("greet", "signoff")}
    except (OSError, ValueError, KeyError):
        pass
    return roles


_JSON_CACHE = {}


def _json(path):
    """Parsed JSON file, re-read only when the file changed (the deck asks for the same files many times)."""
    try:
        mt = path.stat().st_mtime_ns
    except OSError:
        return None
    hit = _JSON_CACHE.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    _JSON_CACHE[path] = (mt, data)
    return data


class _LazyActors(dict):
    """actors-словарь phrases json, лениво (02.12, stream_chat_reply_pilot: подпись адресата
    чат-ответа в оверлее). На импорте файла фраз может ещё не быть — читаем при первом обращении."""

    def get(self, key, default=None):
        if not self:
            self.update((_json(PHRASES_JSON) or {}).get("actors", {}) or {})
        return dict.get(self, key, default)


ACTORS = _LazyActors()


def actors_of(item):
    """Speakers of a deck item in order."""
    if item.startswith("scene/"):
        return list((_json(SCENES / item[6:] / "scene.json") or {}).get("actors", []))
    return [item.split("/")[0]]


import collections  # noqa: E402

RECENT = collections.deque(maxlen=20)   # reaction files heard lately: one driver must not repeat himself
# 26.11 (стрим #17, 21:46 — заметка Шефа «Студент противоречит сам себе»): одна шутка — «задом
# с N-го раза» — живёт сразу в нескольких пулах с разными числами (news: «со второго!»,
# how_are_you: «сегодня с первого… ну со второго», stream_greet: «с первого. Ну, с третьего»).
# fresh_first тут бессилен: пулы разные. Сыграна любая вариация — остальные блокируем до конца сессии.
_CONTRA_BLOCKED = set()


def _contra_groups():
    """Группы взаимоисключающих реплик (пути wav одной шутки из разных пулов). Кэш на сессию."""
    if not hasattr(_contra_groups, "_g"):
        grp = []
        for g, k in (("player", "news"), ("intent", "how_are_you"), ("stream_greet", "student")):
            grp += [str(w) for a, w in reaction_pool(g, k) if a == "student"]
        _contra_groups._g = [grp] if len(grp) > 1 else []
    return _contra_groups._g
FOREIGN = {p.name for p in (ROOT / "audio" / "reactions" / "foreign").glob("*") if p.is_dir()}
FOREIGN_LAST = [None, -1e9, 0]   # (language, monotonic end of his last line, replies so far) of the passing foreigner
FOREIGN_HEARS_S = 20          # small talk right after him is for him
FOREIGN_MAX_REPLIES = 2       # 07.11 Kirill: 8 «не понял, брат» in a row — after two he drives on
FOREIGN_SMALLTALK = (None, "greet", "how_are_you", "praise", "thanks", "bye", "joke", "mock", "rude", "bot")
FOREIGN_WORD_S = 600          # «амиго», «хеллоу»… reach him for 10 min (he is still somewhere on the channel)
_FOREIGN_WORDS = re.compile(
    r"\b(амиго|амигос|хеллоу?|хелло|хэллоу?|хай|бонжур|бонжюр|мерси|гутен|гутн|данке|данкешон|чао|грацие?|грация|"
    r"сеньор|синьор|мучачо|ола|хола|буэнос|камрад|ахой|добры день|дзень добры|сава|бонжорно|буонджорно|ауфидерзейн|"
    r"hello|hi|amigo|bonjour|merci|guten|danke|ciao|grazie|hola|ahoj)\b", re.I)


def foreign_word(text):
    return bool(_FOREIGN_WORDS.search((text or "").lower().replace("ё", "е")))

# 22.11 (foreign80): наши отвечают проезжим, если знают язык и сейчас в зоне. Кулдаун и шанс —
# не болтать непрерывно: проезжий проносится мимо, отклик — редкость, которую ждут.
LANG_SPEAKERS = {"pl": ("yanek",), "en": ("yanek", "professor"), "de": ("professor",),
                 "fr": ("sova",), "tr": ("rustam", "bahti")}
FOREIGN_ANS_TYPES = ("warn", "radio", "thanks", "bye", "rant", "steam")
FOREIGN_ANS = [0.0, None]        # [последний ответ monotonic, (due monotonic, lang, тип филлера|None)]
FOREIGN_ANS_P = 0.4              # шанс отклика после филлера
FOREIGN_ANS_COOLDOWN = 480       # не чаще раза в 8 минут
_FOREIGN_T = None                # {(lang, номер строки): тип} из json — лениво


def foreign_type(lang, wav):
    """Тип филлера («t» в json) по имени его файла: NN.wav -> строка NN пула foreign/<lang>."""
    global _FOREIGN_T
    if _FOREIGN_T is None:
        _FOREIGN_T = {}
        try:                       # 29.11 (аудит A.3): битый файл фраз не должен ронять главный цикл
            for lg, lines in ((load_phrases().get("reactions") or {}).get("foreign") or {}).items():
                if isinstance(lines, list):
                    for i, e in enumerate(lines, 1):
                        if isinstance(e, dict):
                            _FOREIGN_T[(lg, i)] = e.get("t")
        except (OSError, ValueError) as e:
            log(f"файл фраз не прочитался ({e!r})", ch="ОШИБКА")
    n = Path(wav).stem
    return _FOREIGN_T.get((lang, int(n))) if str(n).isdigit() else None
BUH_KIND = {"speeding": "speeding", "speeding_camera": "speeding", "red_signal": "red_signal", "crash": "crash",
            "no_lights": "no_lights", "avoid_sleeping": "avoid_sleeping", "wrong_way": "wrong_way"}
COUNTRY_LANG = {"germany": "de", "austria": "de", "switzerland": "de", "poland": "pl", "france": "fr",
                "belgium": "fr", "luxembourg": "fr", "spain": "es", "italy": "it", "netherlands": "nl",
                "czech": "cs", "slovakia": "cs",
                "norway": "no", "sweden": "sv", "finland": "fi",   # 22.11: скандинавская четвёрка
                "uk": "en", "romania": "ro", "turkey": "tr",   # 22.11: foreign80 (brit/roum/turk)
                "russia": "ru"}                                 # 22.11: русский проезжий на карте (foreign/ru)
COUNTRY_RU = {"germany": "Германия", "austria": "Австрия", "switzerland": "Швейцария", "poland": "Польша",
              "france": "Франция", "belgium": "Бельгия", "luxembourg": "Люксембург", "spain": "Испания",
              "italy": "Италия", "netherlands": "Нидерланды", "czech": "Чехия", "slovakia": "Словакия",
              "norway": "Норвегия", "sweden": "Швеция", "finland": "Финляндия",
              "uk": "Великобритания", "romania": "Румыния", "turkey": "Турция",
              "russia": "Россия"}

# ---------------- 22.11: плавающий вентиль проезжих (ТЗ Дмитрия) ----------------
# 23.11 (стрим #14, 42 проезжих за 50 минут): вентиль переведён с игрового времени
# на РЕАЛЬНОЕ — time.monotonic(). Игровые минуты в ETS2 бегут ~19× быстрее, поэтому
# «проезжих за игровой час» давало до ~170/реальный час. foreign_per_hour теперь —
# проезжих за РЕАЛЬНЫЙ час. Распределение плавающее, не ровный таймер:
# насыщение (после проезжего следующий временно реже; при молчании плавно растёт),
# анти-какофония (не ближе 60 реальных секунд после наших голосов и не поверх ответа),
# разнообразие (недавний язык — с понижающим весом), ночью (23–05 игрового времени) реже.
foreign_valve = {"heat": 0.0, "last_s": None, "last_our_s": -1e9,
                 "last_lang": None, "prev_s": None, "force": False}
FV_IDLE_MAX = 1.0        # предел «роста при молчании» (+60% к шансу)
FV_REFRACT_S = 900.0     # рефрактерность: полное восстановление за 15 реальных минут
FV_IDLE_TAU_S = 3600.0   # рост при молчании: +60% за час реальной тишины
FV_OUR_GAP_S = 45.0      # анти-какофония: пауза после наших, реальные секунды (27.11: 60→45 — решение Дмитрия)
_fv_rng = None           # ленивый rng вентиля (numpy — нужен выбор с весами)


def _fv_random():
    global _fv_rng
    if _fv_rng is None:
        _fv_rng = np.random.default_rng()
    return _fv_rng


def foreign_valve_tick(fv, cfg, now, game_min, rng):
    """Один шаг вентиля. -> (p, ok_to_play). Чистая функция — стенд и моки гоняют её сами;
    главный цикл только бросает rng.random() < p.

    now — НАСТОЯЩИЕ секунды (time.monotonic; в стенде подменены виртуальными), dnow —
    реальные секунды с прошлого тика. game_min — игровые минуты, нужны ТОЛЬКО для часа
    суток (ночное понижение 23–05 оценивается по игровому времени, как раньше).

    Модель: пуассоновская интенсивность rate (foreign_per_hour — за РЕАЛЬНЫЙ час) x
    рефрактерность (после проезжего шанс следующего падает до 0.25 и линейно
    восстанавливается за 15 реальных минут; 1.9 компенсирует средний рефрактерный вес
    ~0.5, чтобы стационарная плотность держалась у константы) x рост при молчании
    (до +60% за час реальной тишины). Анти-какофония — ok_to_play (`FV_OUR_GAP_S`
    (45 с; в режиме стрима 20 с) после наших голосов)."""
    if fv["prev_s"] is None:
        fv["prev_s"] = now
    dnow = max(0.0, now - fv["prev_s"])
    fv["prev_s"] = now
    if dnow <= 0 and not fv["force"]:
        return 0.0, False
    rate = float(cfg.get("foreign_per_hour", 9.0)) * float(cfg.get("air_foreign_factor", 1.0))   # проезжих за РЕАЛЬНЫЙ час; air_* — уровень «Эфир», без ключа — как раньше
    hour = None if game_min is None else (game_min % 1440) / 60.0   # 25.11: None = день (без ночного понижения)
    if hour is not None and (hour >= 23.0 or hour < 5.0):
        rate *= float(cfg.get("foreign_night_factor", 0.85))   # 25.11: ночной множитель — см. DEFAULT_CFG
    since_last = 1e9 if fv["last_s"] is None else max(0.0, now - fv["last_s"])
    refractory = 0.25 + 0.75 * min(1.0, since_last / FV_REFRACT_S)
    idle = min(FV_IDLE_MAX, since_last / FV_IDLE_TAU_S)
    lam = rate / 3600.0 * dnow * (1.0 + 0.6 * idle) * refractory * 1.9
    p = 1.0 - pow(2.718281828, -lam)
    # 04.12 (разбор стрима #23): в режиме стрима анти-какофония короче — 20 с вместо 45,
    # проезжие не выпадают из живого темпа эфира; вне стрима — прежние FV_OUR_GAP_S.
    # STREAM_ON объявлен ниже по модулю (4246) — доступ через globals(): стенды, гоняющие
    # чистую функцию до полной загрузки модуля, не упадут с NameError.
    _so = globals().get("STREAM_ON")
    our_gap_s = 20.0 if (_so and _so[0]) else FV_OUR_GAP_S
    ok_gap = (now - fv["last_our_s"]) >= our_gap_s
    return min(0.95, p), bool(ok_gap or fv["force"])


def foreign_valve_note_play(fv, now, lang):
    fv["last_s"] = now
    fv["last_lang"] = lang
    fv["force"] = False


def foreign_lang_choice(home, rng):
    """Дома 80% (вес максимальный; в России домашний = ru), 20% — гость: равномерно из любого
    озвученного пула FOREIGN минус домашний; недавний язык — с понижающим весом 0.35."""
    if home and rng.random() < 0.8:
        return home
    cands = sorted(FOREIGN - {home}) if home else sorted(FOREIGN)
    if not cands:
        return home
    weights = [0.35 if c == foreign_valve["last_lang"] else 1.0 for c in cands]
    return cands[rng.choice(len(cands), p=[w / sum(weights) for w in weights])]


try:                                       # secrets (2026-11-06, tainik.py): the kinds are known only from the tainik
    import tainik as _tainik
    SECRET_KINDS, _tainik_dir = set(), _tainik.dirname
except Exception:
    _tainik, SECRET_KINDS, _tainik_dir = None, set(), (lambda k: k)
SECRETS = {"intents": [], "texts": {}}


def secret_texts():
    """Overlay subtitles for secret lines in builds: reactions/x/<faceless>/NN -> text."""
    out = {}
    for k, ls in (SECRETS.get("texts") or {}).items():
        for i, t in enumerate(ls, 1):
            out[f"reactions/x/{_tainik_dir(k)}/{i:02d}"] = t
    return out


def fresh_first(cands):
    """From (actor, wav) candidates keep the ones not heard lately (if any are left)."""
    new = [c for c in cands if str(c[1]) not in RECENT and str(c[1]) not in _CONTRA_BLOCKED]
    return new or cands


def heard(wav):
    RECENT.append(str(wav))


_POOL_FILES = {}


def reaction_pool(group, kind):
    """[(actor, wav path)] for audio/reactions/<group>/<kind>. Secrets (tainik.py) live in a faceless folder in builds."""
    d = REACT / group / kind
    if group == "intent" and kind in SECRET_KINDS and not d.exists():
        d = REACT / "x" / _tainik_dir(kind)
    idx = _json(d / "index.json")
    if not idx or "actors" not in idx:
        return []
    key = (d, _JSON_CACHE[d / "index.json"][0])      # rebuilt when index.json changes
    if key not in _POOL_FILES:
        _POOL_FILES[key] = [(a, variant_of(snd(d / f"{i:02d}.wav"))) for i, a in enumerate(idx["actors"], 1)
                            if snd(d / f"{i:02d}.wav").exists() and variant_of(snd(d / f"{i:02d}.wav")) is not None]
    return list(_POOL_FILES[key])


class Deck:
    """No-repeat shuffle deck + on-air logic for one driving session:
    - an actor speaks only after his greeting (if the greeting is still in the deck);
    - no second greeting while he is on air; sign-off only after he spoke;
    - after a sign-off he is off air for OFFLINE_S (then may greet again);
    - the same voice never opens a transmission right after it closed the previous one."""

    def __init__(self):
        self.st = {"left": [], "last": None}
        if STATE_FILE.exists():
            try:
                self.st.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
        self.roles = load_roles()
        try:
            acts = load_phrases()["actors"]
            self.weights = {k: float(a.get("weight", 1.0)) for k, a in acts.items()}
        except (OSError, ValueError, KeyError):
            self.weights = {}
        try:                                  # 18.11: actors_off — вне ротации, не говорят даже без мира (allowed=None)
            self.off = set(json.loads(CFG_FILE.read_text(encoding="utf-8-sig")).get("actors_off") or [])
        except (OSError, ValueError, AttributeError):
            self.off = set()
        self.on_air = set()      # greeted / spoke this session
        self.spoken = {}         # actor -> transmissions this session (for balancing)
        self.allowed = None      # actors within radio range (living highway); None = everybody
        self.allowed_far = set() # beyond range but within 2x: answers only when called BY NAME (through the noise)
        self.prefer = set()      # just came into range: let them talk first
        self.off_until = {}      # actor -> monotonic time
        self.signed_off = {}     # actor -> monotonic time of his sign-off
        self.grace = None        # an actor who may still answer although he signed off (a «пока» to his «пока»)
        self.left_at = {}        # actor -> monotonic: ушёл из зоны (11.11, 3.2: окно «ещё слышит», 120 с)

    def _save(self):
        import json_store
        try:
            json_store.save_json(STATE_FILE, self.st, log=log, indent=1)   # 29.11 (аудит A.3): атомарно + .bak
        except OSError as e:
            log(f"не сохранил колоду: {e}")

    def offline(self, actor):
        if actor == self.grace:
            return False
        return self.off_until.get(actor, 0) > time.monotonic()

    def _ok(self, item, left, last_voice, strict):
        acts = actors_of(item)
        if not acts:
            return False
        if set(acts) & self.off:
            return False                               # 18.11: actor out of rotation (actors_off)
        if self.allowed is not None:
            if item.startswith("scene/"):
                # 11.11 (разбор стрима 3.1): в сценке звучат только те, кто В зоне рации.
                # Раньше второй участник мог быть дальним (2x) — игрок слышал уехавшего
                # как рядом, звал его и получал «не знаю» от постороннего
                if not set(acts) <= self.allowed:
                    return False
            elif not set(acts) <= self.allowed:
                return False                               # out of radio range
        if any(self.offline(a) for a in acts):
            return False                                   # someone in it signed off recently
        if strict and acts[0] == last_voice:
            return False
        for a in set(acts):
            r = self.roles.get(a, {"greet": set(), "signoff": set()})
            if item in r["greet"]:
                if a in self.on_air:
                    return False                           # already on air: no second hello
            elif item in r["signoff"]:
                if a not in self.on_air and a != self.grace:
                    return False                           # bye from someone we never heard (grace: 3.2 — только что уехал)
            elif (a not in self.on_air and strict and r["greet"] & left
                  and not item.startswith("scene/")):
                return False                               # should say hello first (not needed in a talk)
        return True

    def draw(self):
        have = set(all_phrases())
        if VITYOK_WEDDING_DONE[0]:
            # 1.33 свадебная арка Витьки закрыта: паничные предсвадебные реплики уходят из эфира
            have = {p for p in have
                    if not (p.startswith("vitek/") and p.split("/")[1].isdigit()
                            and int(p.split("/")[1]) in VITEK_PANIC)}
        left = [p for p in self.st["left"] if p in have]
        # phrases added since the deck was shuffled (new actor, new scene): mix them in now
        seen = set(self.st.get("history", [])) | set(left)
        for p in sorted(have - seen):
            left.insert(random.randint(0, len(left)), p)
        if not left:
            left = list(have)
            random.shuffle(left)
            log(f"колода перемешана: {len(left)} шт.")
        last_voice = (actors_of(self.st["last"]) or [None])[-1] if self.st["last"] else None
        left_set = set(left)                               # _ok() checks greetings against it per item
        # balance the channel: among allowed items take the one whose speaker has talked least this session
        # (divided by his "weight" from the phrases file), ties -> deck order (keeps it random)
        cands = [p for p in left if self._ok(p, left_set, last_voice, True)]
        fresh = [p for p in cands if set(actors_of(p)) & self.prefer]
        if fresh:
            cands = fresh                                  # who just came into range speaks first
        elif self.allowed and len(self.allowed) >= 2 and random.random() < 0.6:
            scenes = [p for p in cands if p.startswith("scene/")]
            if scenes:
                cands = scenes                             # two of them nearby: let them talk to each other
        if cands and BONDS:
            # friendship & mood: a stranger doesn't say his lines that call you by name; a line that fits the
            # speaker's mood today comes a little earlier, one against it a little later
            cands = [p for p in cands if p.startswith("scene/") or not (
                BONDS.level(actors_of(p)[0]) == 0 and BONDS.calls_by_name(p))] or cands
            # personal lines ("lv" in the phrases file) — only from that friendship level; scenes exempt
            cands = [p for p in cands if p.startswith("scene/") or BONDS.lv_ok(actors_of(p)[0], p)]
        if cands:
            pos = {p: i for i, p in enumerate(left)}

            def mood_k(p):
                if not BONDS or p.startswith("scene/"):
                    return 0.0
                w = BONDS.weight(actors_of(p)[0], p)
                a = actors_of(p)[0]
                if CARE_STAY.get(a, 0) > time.monotonic():
                    w -= 0.5        # 3.1: после честного «устал» спросивший десять минут рядом — говорит раньше
                return -0.4 if w > 1 else 0.4 if w < 1 else 0.0
            def bond_k(p):
                # 16.11 (просьба в эфире): при равной зоне недокачанные звучат раньше; сдвиг мал
                # (0..0.75 «реплики») — spoken и mood важнее, сценки не трогаем
                if not BONDS or p.startswith("scene/"):
                    return 0.0
                return BONDS.level(actors_of(p)[0]) * 0.25

            dir_on = DIRECTOR is not None and bool((PLAYER.cfg or {}).get("director_pilot"))
            dir_now = time.monotonic() if dir_on else 0.0

            def director_k(p):
                # 18.12 (director_pilot): utility-скоринг Режиссёра в [-0.6, +0.6]; DIRECTOR=None -> 0.0
                if not dir_on:
                    return 0.0
                try:
                    return DIRECTOR.score_item(p, actors_of(p), self.roles, dir_now)
                except Exception:
                    return 0.0

            pick = min(cands, key=lambda p: ((self.spoken.get(actors_of(p)[0], 0)
                                              + (8 if time.monotonic() < QUIET_UNTIL.get(actors_of(p)[0], 0) else 0))
                                             / self.weights.get(actors_of(p)[0], 1.0)
                                             + mood_k(p) + bond_k(p) + director_k(p), pos[p]))
        else:
            # 16.12 (стрим #27): fallback не должен обходить BONDS.lv_ok — как в фильтрах выше (1553)
            # и ниже (1584): личные реплики (lvm) звучат только с подходящей дружбой, сценки — всегда
            pool = ([p for p in left if p.startswith("scene/") or BONDS.lv_ok(actors_of(p)[0], p)]
                    if BONDS else list(left))
            pick = next((p for p in pool if self._ok(p, left_set, last_voice, False)), None)
        hist = [h for h in self.st.get("history", []) if h in have]
        if pick is None:
            # everything left in the deck is blocked right now (bye-phrases of absent actors,
            # scenes with someone off air): take an allowed item heard longest ago instead
            order = sorted(have, key=lambda p: hist.index(p) if p in hist else -1)
            if BONDS:
                order = [p for p in order if p.startswith("scene/") or BONDS.lv_ok(actors_of(p)[0], p)]
            pick = (next((p for p in order if self._ok(p, left_set, last_voice, True)), None)
                    or next((p for p in order if self._ok(p, left_set, last_voice, False)), None))
            if pick is None:
                return None
        if pick in left:
            left.remove(pick)
        hist = [h for h in hist if h != pick] + [pick]
        self.st["left"], self.st["last"], self.st["history"] = left, pick, hist
        self._save()
        acts = actors_of(pick)
        self.on_air.update(acts)
        self.prefer -= set(acts)
        for a in acts:
            self.spoken[a] = self.spoken.get(a, 0) + 1
        for a in set(acts):
            if pick in self.roles.get(a, {}).get("signoff", set()):
                self.on_air.discard(a)
                self.off_until[a] = time.monotonic() + OFFLINE_S
                self.signed_off[a] = time.monotonic()
        return pick

    def is_greeting(self, item):
        a = item.split("/")[0]
        return item in self.roles.get(a, {}).get("greet", set())

    def choose(self, pool, prefer=None, exclude=(), avoid=None):
        """Pick (actor, wav) from a reaction pool: not off air, not excluded, not the same file as
        last time (if there is another); prefer the given actor, then actors on air, then anyone."""
        ok = [(a, f) for a, f in pool if not self.offline(a) and a not in exclude
              and (self.allowed is None or a in self.allowed)]
        if len(ok) > 1 and avoid:
            ok = [x for x in ok if x[1] != avoid] or ok
        if not ok:
            return None
        ok = bond_filter(ok)
        for cand in ([x for x in ok if x[0] == prefer], [x for x in ok if x[0] in self.on_air], ok):
            if cand:
                pick = mood_pick(fresh_first(cand))
                heard(pick[1])
                return pick
        return None


# ---------------------------------------------------------------- friendship & mood (bonds.py, 2026-11-06)
BONDS = None
DIRECTOR = None         # 18.12: AI Director (director.py) — создаётся в main() под director_pilot/return_back_pilot
FEMALE = {"petrovna", "lastochka", "lisa", "sova", "vera", "soroka"}
PERSONAL_KINDS = ("family", "family_edge", "salary", "health")   # на lv0–1 эфир уходит в уклончивые (reactions/bond/evade)
BOND_UP = []          # (время озвучить, поставлено, актёр, новый уровень) — переходы дружбы вслух
MARK_Q = []           # (actor, mood) — маркеры настроения вслух (смена настроения, 2026-11-09)
QUIET_UNTIL = {}      # actor -> monotonic: «успокойся» (да) — 10–15 мин тише и реже (1.33)
HUSH_UNTIL = [0.0]    # monotonic: «помолчим» — общая болтовня эфира молчит до этого момента (2026-11-10)
HUSH_S = (480, 720)   # сколько длится тишина, секунд; любая реплика игрока в тангенту снимает её раньше
HUSH_BACK = [None]    # (frozenset тех, кто был рядом, monotonic начала) — кто возвращается первым (1.2, 11.11)

# ---------------- «передай» и «ты как, не спишь?» (тексты drafts_player_role_2026-11-10, утверждены 11.11)
QUEST_FILE = ROOT / "quest_state.json"     # {"errand": {from,to,day}|null, "errand_asked_day": N, "care_day": N}
ERRAND_PAIRS = {"yanek": "mihalych", "mihalych": "stas", "petrovna": "vitek", "rustam": "bahti",
                "bahti": "rustam", "ten": "student", "lastochka": "boroda", "professor": "lastochka",
                "kardan": "lisa", "lisa": "kardan", "vera": "ment", "sova": "ten"}   # только канон (2.1)
QUEST_ST = {}                  # содержимое quest_state.json, грузится в main (quest_load)
ERRAND_Q = []                  # (monotonic, from, "ask"/"late", to) — озвучка поручения
CARE_Q = []                    # (monotonic, actor) — вопрос «ты как, не спишь?»
CARE_WIN = [0.0, None]         # окно ответа: до monotonic, кто спросил
CARE_STAY = {}                 # actor -> monotonic: после честного «устал» спросивший 10 минут рядом (вес выше)
CARE_REST = [None]             # игровые минуты последнего отдыха (стоянка/выключенный двигатель)
ERRAND_DAYS = 3                # срок поручения, игровых дней
CARE_NIGHT_MIN = 180           # ночной непрерывный ход до вопроса, игровых минут (3 часа)
CARE_ASK_COOLDOWN_S = 1800.0   # 27.11 (стрим #18): «не спишь?» — не чаще раза в 30 реальных минут
                               # (смена игровых суток в полночь обнуляла старый заслон care_day —
                               # вопрос звучал дважды за 2,5 минуты); сброс при отдыхе — как у CARE_REST
CARE_LAST = [0.0]              # monotonic последней постановки вопроса (для кулдауна выше)


def quest_st_load():
    import json_store
    st = json_store.load_json(QUEST_FILE, log=log)         # 29.11 (аудит A.3): терпимое чтение, откат к .bak
    return st if isinstance(st, dict) else {}


def quest_st_save():
    """Сливает наши ключи (errand/errand_asked_day/care_day) в quest_state.json, не трогая прогресс арок."""
    import json_store
    st = quest_st_load()
    st.update({k: v for k, v in QUEST_ST.items() if k in ("errand", "errand_asked_day", "care_day")})
    try:
        json_store.save_json(QUEST_FILE, st, log=log, indent=1)
    except OSError as e:
        log(f"не сохранил quest_state: {e!r}")
LAST_OFFENDED = {}    # actor -> monotonic: кто обиделся — извинение маршрутизируется ему (1.33)
DLC_PLAYED = set()    # арка Iceland: раз за сессию (окно до 2026-12-08)
MEME_ACTOR = [None]     # 11.11: кто сказал последний мем — один актёр не говорит два мема подряд
MEET_STAMP = {}       # actor -> monotonic последнего «опять пересеклись»; остров мал, маршруты петляют — Кардан входил 4 раза за 20 мин (2026-11-10)
WTH_STAMP = {}        # (actor, weather_kind) -> monotonic; дождь дважды за 5 минут (2026-11-10)
VITYOK_WEDDING_DONE = [False]   # арка Витьки закрыта → паничные singles спрятаны, тянет в calm
VITYOK_QUEST_STATE = ROOT / "quest_state.json"      # прогресс сквозной арки (ступень 0..7)
NAME_CALL_DONE = set()          # обращение по имени-отчеству — не чаще 1 раза за встречу (сброс при выходе из зоны)

# паничные предсвадебные singles Витьки — прячутся из колоды после закрытия арки (drop-эффект в коде)
VITEK_PANIC = {1, 2, 6, 7, 9, 12, 13, 14, 15, 16, 18, 24}

_RELATIONS = [None]


def relations():
    """Граф знакомств из phrases/canon_relations_2026-11-08.md (map/actor_relations.json): 'Л' лично, 'Э' заочно."""
    if _RELATIONS[0] is None:
        try:
            _RELATIONS[0] = json.loads((ROOT / "map" / "actor_relations.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _RELATIONS[0] = {}
    return _RELATIONS[0]


def quest_state():
    import json_store
    st = json_store.load_json(VITYOK_QUEST_STATE, log=log)   # 29.11 (аудит A.3): терпимое чтение, откат к .bak
    return st if isinstance(st, dict) else {}


def quest_save(st):
    import json_store
    old = quest_state()               # 11.11: сливаем с прочими ключами («передай», «не спишь?»), не затираем
    old.update(st)
    try:
        json_store.save_json(VITYOK_QUEST_STATE, old, log=log, indent=1)
    except OSError:
        pass


def bond_filter(cands):
    """A stranger (friendship level 0) doesn't call you by name: drop his named lines if he has others.
    A line marked "lv" in the phrases file (personal topics) needs that friendship level — strictly."""
    if not BONDS:
        return cands
    keep = [x for x in cands if not (BONDS.level(x[0]) == 0 and BONDS.calls_by_name(_rel(x[1])))]
    if not keep:
        keep = cands               # old behaviour: a stranger with only named lines still talks
    return [x for x in keep if BONDS.lv_ok(x[0], _rel(x[1]))]


def mood_pick(cands):
    """Random pick weighted by each speaker's mood today (lines whose emotion tags fit it come up more)."""
    if not BONDS or len(cands) < 2:
        return random.choice(cands)
    return random.choices(cands, weights=[BONDS.weight(a, _rel(f)) for a, f in cands])[0]


def mood_name(actor):
    """Русское название текущего настроения актёра — для строки эфира в логе (11.11)."""
    if BONDS:
        try:
            import bonds as _b
            return _b.MOODS[BONDS.mood(actor)]["name"]
        except Exception:
            pass
    return "?"


def mood_nudge(actor, d, why, announce=True):
    """Cheer a driver up (+) or spoil his mood (-); a change shows on the stream overlay and,
    1.33, queues a spoken mood marker (reactions/mood_mark/<mood>) — the player HEARS the mood.
    announce=False (03.12, разбор стрима #22): маркер в MARK_Q не ставим — обида из rude/mock
    только что прозвучала строкой «обиделся — молчит N мин», grumpy-маркер сразу после неё лишний."""
    if not BONDS or GUEST_QUIET[0]:
        return
    ch = BONDS.nudge(actor, d, why)
    if ch and announce:
        MARK_Q.append((actor, ch[1]))
    if not ch or not OVERLAY:
        return
    import bonds as _b
    before, after = ch
    try:
        nm = (_json(PHRASES_JSON) or {})["actors"][actor]["name"].split(" (")[0]
    except (KeyError, TypeError):
        nm = actor
    she = actor in FEMALE
    up = _b.Bonds.ORDER.index(after) > _b.Bonds.ORDER.index(before)
    word = ("повеселела" if she else "повеселел") if up else ("помрачнела" if she else "помрачнел")
    OVERLAY.bond(f"{nm} {word} {_b.MOODS[after]['emoji']}")


def bond_add(actor, n, why):
    """Friendship points; a level change is announced in the log and on the stream overlay."""
    if not BONDS or GUEST_QUIET[0]:
        if GUEST_QUIET[0] and VERBOSE:
            log(f"  дружба: ответ гостю — {actor} {why} не записывается (этап 1)")
        return
    ch = BONDS.add(actor, n, why)
    if not ch:
        return
    old, new = ch
    nm = actor
    try:
        nm = (_json(PHRASES_JSON) or {})["actors"][actor]["name"]
    except (KeyError, TypeError):
        pass
    nm = nm.split(" (")[0]
    she = actor in FEMALE
    if new > old:
        msg = f"{nm}: " + {1: "теперь вы знакомы ♥", 2: "теперь вы приятели ♥♥", 3: "теперь вы друзья ♥♥♥"}[new]
    else:
        msg = (f"{nm} {'обиделась' if she else 'обиделся'}: " +
               {0: "вы снова незнакомы", 1: "теперь вы просто знакомые", 2: "теперь вы просто приятели"}[new])
    log(f"ДРУЖБА: {msg}")
    if OVERLAY:
        OVERLAY.bond(msg)
    if new > old and actor not in ("buh",) and not actor.startswith("driver."):
        # переход вслух: актёр сам прокомментирует смену уровня, один переход за раз, с задержкой
        # 1.33 (Игорь): обиженный не «радуется» переходу — апгрейд во время свежей обиды молчит
        if time.monotonic() - LAST_OFFENDED.get(actor, -1e9) > 600:
            BOND_UP.append((time.monotonic() + random.uniform(8.0, 20.0), time.monotonic(), actor, new))
        else:
            log(f"  дружба: {actor} обижен — переход вслух отложен")


# ---------------------------------------------------------------- audio
# «Помехи» (2026-11-06, Kirill: the noise got in his way): how much static the radio adds on top of the voices -
# hiss and drop-outs at the edge of range, empty PTT clicks, the crackle when somebody comes into range.
# 1.0 = as it was. The light background baked into the recordings stays.
STATIC = {
    "full": {"name": "Сильные", "k": 1.0},
    "mid":  {"name": "Средние", "k": 0.5},
    "low":  {"name": "Слабые", "k": 0.2},
    "off":  {"name": "Без помех", "k": 0.0},
}
STATIC_NOW = {"k": 0.5}


def far_static_floor(d):
    """27.11 (зритель стрима #17, решение Шефа): за пределами радиуса рации (d > 1) помехи всегда
    заметные — иначе на «Помехах: Слабые» дальний ответ/прощалка звучит как ближний и рация
    кажется глючной. В зоне (d <= 1) и без дистанции настройка «Помехи» действует как раньше."""
    if d is not None and d > 1.0:
        return max(STATIC_NOW["k"], 0.7)
    return None


def degrade(x, sr, d, f=None):
    """Signal by distance: d = distance / radio range. Near: as recorded. Towards the edge: more hiss,
    weaker voice, short drop-outs ("пропадаешь"). Scaled by the «Помехи» setting.
    f=None: take the «Помехи» setting; callers may pass a floor for out-of-range transmissions."""
    if f is None:
        f = STATIC_NOW["k"]
    if d is None or d < 0.55 or f <= 0:
        return x
    k = min(2.0, (d - 0.55) / 0.45)              # 1 = edge of range, up to 2 = the far side of a talk
    y = x * max(0.3, 1.0 - 0.35 * k * f)
    noise = np.random.standard_normal(len(x)).astype(np.float32)
    noise = np.convolve(noise, np.ones(6, np.float32) / 6, mode="same")      # take the fizz off
    if getattr(y, "ndim", 1) == 2:               # 29.11 (аудит B.9): стерео (гудок horn_buffer (N, 2)) —
        noise = noise[:, None]                   # шум в оба канала, иначе ValueError на дальности > 6.6 км
    y = y + noise * (0.012 + 0.05 * k) * f
    for _ in range(int(k * 3 * f + random.random() * f)):
        n = int(random.uniform(0.08, 0.22) * sr)
        s = random.randint(0, max(0, len(y) - n))
        y[s:s + n] *= 0.15
    return np.clip(y, -1, 1).astype(np.float32)


# 01.12 (стрим #20, Вариант А): живой лай Графа «вторым актёром» под реплики Веры. Накладывается
# в Player.file() ДО degrade() — деградирует по дистанции вместе с голосом Веры, но уже
# сатурацией/нормализацией прижат к рации, поэтому компрессор сухой речи его не давит.
_GRAF_BARK_FX = [None]      # кэш дублей лая из audio/fx: [(stem, моно float32, sr)]
_GRAF_BARK_SET = [None]     # кэш rel-путей без расширения с "cab": ["bark"] (лай 100%)
_GRAF_BARK_PREV = [None]    # прошлый дубль — два раза подряд один и тот же не берём
_GRAF_BARK_CD = [None]      # monotonic последнего СЛУЧАЙНОГО лая (кулдаун 45 с; явные не трогают)


def _graf_bark_takes():
    """Дубли лая Графа (graf_bark_1..6) из audio/fx: .wav/.ogg, дедуп по stem (snd_glob) —
    работает и в исходниках, и в собранном exe. Кэш [(stem, моно float32, sr)]; нет FX — []."""
    if _GRAF_BARK_FX[0] is None:
        takes = []
        try:
            for f in snd_glob(FX, "graf_bark_*.wav"):
                try:
                    x, fsr = sf.read(f, dtype="float32")
                    if x.ndim > 1:
                        x = x.mean(axis=1)
                    if len(x):
                        takes.append((f.stem, x.astype(np.float32), int(fsr)))
                except Exception:
                    continue
        except Exception:
            takes = []
        _GRAF_BARK_FX[0] = takes
    return _GRAF_BARK_FX[0]


def _graf_bark_explicit():
    """Множество rel-путей без расширения («level3/vera/13», «reactions/graf/greet/07»…),
    которым load_phrases() даёт "cab": ["bark"] — под них лай 100% и кулдаун не блокирует.
    Собирается динамически из фраз (с оверлеем), поэтому .wav/.ogg без разницы."""
    if _GRAF_BARK_SET[0] is None:
        s = set()
        try:
            d = load_phrases()
            for key, a in (d.get("actors") or {}).items():
                for i, item in enumerate((a or {}).get("phrases") or [], 1):
                    if isinstance(item, dict) and "bark" in (item.get("cab") or []):
                        s.add(f"level3/{key}/{i:02d}")
            for sid, lines in (d.get("scenes") or {}).items():      # 01.12: и сцены (scenes/gudok/02)
                for i, ln in enumerate(lines or [], 1):
                    if isinstance(ln, dict) and "bark" in (ln.get("cab") or []):
                        s.add(f"scenes/{sid}/{i:02d}")
            for grp, kinds in (d.get("reactions") or {}).items():
                if str(grp).startswith("_") or not isinstance(kinds, dict):
                    continue
                for kind, lines in kinds.items():
                    if str(kind).startswith("_"):
                        continue
                    if isinstance(lines, dict):      # вложенные пулы -> плоские <kind>__<target>
                        pools = [(f"{kind}__{t}", sub) for t, sub in lines.items()]
                    else:
                        pools = [(kind, lines)]
                    for name, pool in pools:
                        if not isinstance(pool, list):
                            continue
                        for i, ln in enumerate(pool, 1):
                            if isinstance(ln, dict) and "bark" in (ln.get("cab") or []):
                                s.add(f"reactions/{grp}/{name}/{i:02d}")
        except Exception:
            s = set()
        _GRAF_BARK_SET[0] = s
    return _GRAF_BARK_SET[0]


def _mix_graf_bark(data, sr, rel):
    """Лай Графа вторым актёром под реплику Веры (гейт actor == "vera" и не replay — в
    Player.file). 100% — реплики с "cab": ["bark"]; прочие длительностью >= 2.2 с — 25%
    с кулдауном 45 с между случайными лаями. Под голосом самого Графа (reactions/graf/voice/*)
    лай уже вклеен до речи — не дублируем. 01.12 (стрим #20): статичная посадка «на лежанке
    позади кресла» — off-mic полоса 320..2200 Гц, мягкая сатурация, отражения кабины (как
    cab_bed.radio_chain), единая дистанция на всех дублях: активный RMS лая = активный RMS
    голоса x -6 дБ (потолок пика 0.34, без пиковой нормализации), фиксированный старт на
    щелчок тангенты (0.28 с; у короткой реплики — от конца с подрезом хвоста); пик смеси
    <= 0.88. Любой сбой — отдаём звук как был."""
    try:
        rel = rel or ""
        if "graf/voice/" in f"/{rel}":
            return data
        explicit = rel in _graf_bark_explicit()
        if not explicit:
            if len(data) < 2.2 * sr:
                return data
            now = time.monotonic()
            if _GRAF_BARK_CD[0] is not None and now - _GRAF_BARK_CD[0] < 45.0:
                return data
            if random.random() >= 0.25:
                return data
        takes = _graf_bark_takes()
        if not takes:
            return data
        pool = [t for t in takes if t[0] != _GRAF_BARK_PREV[0]] or takes
        take_name, bark, bsr = pool[random.randrange(len(pool))]
        _GRAF_BARK_PREV[0] = take_name
        if bsr != sr:
            from scipy.signal import resample_poly
            bark = resample_poly(bark, int(sr), int(bsr)).astype(np.float32)
        from scipy.signal import butter, sosfilt
        # статичная посадка «на лежанке позади кресла»: узкая off-mic полоса + сатуратор + отражения кабины
        b = sosfilt(butter(3, [320, 2200], btype="bandpass", fs=sr, output="sos"), bark)
        b = (np.tanh(b * 1.4) / np.tanh(1.4)).astype(np.float32)     # мягкий сатуратор «под рацию»
        orig = b.copy()
        d13, d29 = int(0.013 * sr), int(0.029 * sr)                  # отражения кабины (как cab_bed.radio_chain)
        if len(b) > d29:
            b[d13:] += 0.22 * orig[:-d13]
            b[d29:] += 0.13 * orig[:-d29]
        b = b.astype(np.float32)
        mono = data if getattr(data, "ndim", 1) == 1 else data.mean(axis=1)

        def _active_rms(x):                      # RMS по активным сэмплам (порог 5% от пика)
            act = x[np.abs(x) > 0.05 * np.max(np.abs(x))]
            return float(np.sqrt(np.mean(act.astype(np.float64) ** 2))) if len(act) \
                else float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))

        b_rms, b_peak = _active_rms(b), float(np.max(np.abs(b)))
        if b_rms <= 0 or b_peak <= 0:
            return data
        # единая дистанция на всех дублях: активный RMS лая = активный RMS голоса x -6 дБ,
        # потолок пика 0.34 — все graf_bark_1..6 звучат на строго одной громкости в кабине
        gain = _active_rms(mono) * 10 ** (-6.0 / 20) / b_rms
        b = (b * min(gain, 0.34 / b_peak)).astype(np.float32)
        if len(data) < len(b) + int(0.3 * sr):       # реплика короче лая с полями: лай подрезаем
            b = b[:max(0, len(data) - int(0.15 * sr))]
            if len(b) < int(0.3 * sr):
                return data
        f = int(0.015 * sr)                          # фейды 15 мс по краям (и у подрезанного хвоста)
        if len(b) > 2 * f:
            b = b.copy()
            b[:f] *= np.linspace(0.0, 1.0, f, dtype=np.float32)
            b[-f:] *= np.linspace(1.0, 0.0, f, dtype=np.float32)
        n_b = len(b)
        # фиксированная статичная позиция: старт ровно на щелчок тангенты, без скользящего окна
        start = int(0.28 * sr)
        if len(data) < start + n_b + int(0.15 * sr):
            start = max(0, len(data) - n_b - int(0.10 * sr))
        mixed = np.array(data, dtype=np.float32, copy=True)
        if mixed.ndim == 2:
            mixed[start:start + n_b, :] += b[:, None]
        else:
            mixed[start:start + n_b] += b
        peak = float(np.max(np.abs(mixed)))
        if peak > 0.88:                              # защита от клиппинга
            mixed *= 0.88 / peak
        if not explicit:
            _GRAF_BARK_CD[0] = time.monotonic()
        log(f"  граф: лай ({take_name})")
        return mixed.astype(np.float32)
    except Exception as e:
        log(f"граф: лай не наложился: {e!r}", ch="тех")
        return data


def _voice_end_s(data, sr):
    """25.11 (указание Шефа «обрыв музыки ровно с концом голоса, точно в 0 0»): длительность
    реплики по КОНЦУ РЕЧИ, не по длине файла — в хвостах wet-файлов лежит до ~1 с запечённой
    тишины (паддинг генерации), и магнитола cab_bed играла её. Радио-шум в wet держится
    ~−25…−30 дБ от пика на всём файле, поэтому порог — от пика (−20 дБ): речь держится выше,
    мёртвый хвост — ниже. Окна 10 мс; отступ 40 мс на естественное затухание последнего слова.
    Детектор не уверен (тихий/пустой файл) — старая длина по файлу."""
    try:
        x = np.asarray(data, dtype=np.float32)
        if x.ndim > 1:
            x = x.mean(axis=1)
        n = len(x)
        if n == 0:
            return 0.0
        dur = n / float(sr)
        win = max(1, int(0.01 * float(sr)))
        peak = float(np.max(np.abs(x)))
        if peak <= 0:
            return dur
        thr = peak * 10 ** (-20 / 20)
        last = 0
        for i in range(0, n - win + 1, win):
            if float(np.sqrt((x[i:i + win] ** 2).mean())) > thr:
                last = i + win
        end = last / float(sr) + 0.04
        return min(end, dur) if end > 0.2 else dur     # не уверены — не режем
    except Exception:
        try:
            return float(len(data)) / float(sr)
        except Exception:
            return 0.0


class Player:
    """Plays files one at a time (never two at once). Stops when the game pauses or you press PTT."""

    def __init__(self):
        self.cfg, self.game, self.ptt = None, None, None
        self.world = None        # living highway: distance of the speaker -> signal quality
        self.guest_dist = None   # онлайн-конвой (гость): дистанция из события play — радиоэффект без своего мира
        self.spoke = set()       # actors who talked during their current encounter (for the "пропадаю" line)
        self.spoke_at = {}       # 20.11 (стрим #11): actor -> monotonic последнего выхода в эфир (анти-наложение)
        self.playing = False
        self.speaker = None      # actor currently on air (for "don't interrupt")
        self.last_speaker, self.last_t = None, 0.0
        self.voices = 0          # transmissions with a voice so far (the silence guard watches it)
        self.said = {}           # actor -> (wav, n): his last line on air, for "повтори"
        self.said_n = 0          # every new line gets its number (repeats are counted per line)
        self.last_said = None    # actor who started a line last
        self._env = None         # 10 Гц RMS-огибающая текущей реплики (voice_level для /telemetry)
        self._env_t0 = 0.0
        self.on_tick = None      # 18.12 (/telemetry v1): колбэк (now, st|None, force=False) из циклов воспроизведения

    def _build_env(self, data, sr):
        """10 Гц RMS-огибающая в [0, 1] (нормировка к пику); звук не меняется, сбой -> _env=None."""
        try:
            x = np.asarray(data, dtype=np.float32)
            if x.ndim > 1:
                x = x.mean(axis=1)
            win = int(sr) // 10
            n = len(x) // win if win > 0 else 0
            if n <= 0:
                self._env = None
                return
            seg = x[:n * win].reshape(n, win)
            rms = np.sqrt(np.mean(seg * seg, axis=1))
            peak = float(rms.max()) if len(rms) else 0.0
            self._env = (np.clip(rms / peak, 0.0, 1.0).tolist() if peak > 1e-6 else [0.0] * n)
        except Exception:
            self._env = None

    def voice_level(self, now=None):
        """Уровень голоса [0, 1] для оверлея: 0 вне эфира, шаг 10 Гц от _env_t0 (фолбэк 0.55)."""
        if not self.playing:
            return 0.0
        try:
            if self._env is not None and len(self._env):
                i = int(((now if now is not None else time.monotonic()) - self._env_t0) * 10)
                if 0 <= i < len(self._env):
                    return min(1.0, max(0.0, float(self._env[i])))
        except Exception:
            pass
        return 0.55

    def idle(self, sec, allow_engine_off=False):
        """Wait, keep reading the wheel. False if the game stopped 'driving' meanwhile.
        allow_engine_off=True (29.11, аудит B.5): стоянка с заглушенным мотором — не помеха
        (фоновые очереди главного цикла играют и при engine_off)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < sec:
            if self.ptt:
                self.ptt.poll()
            time.sleep(0.02)
            if self.game:
                _st = self.game.state(self.cfg["require_engine_on"])
                if _st != "driving" and not (allow_engine_off and _st == "engine_off"):
                    return False
            if self.on_tick:         # 18.12: голосовой тик -> /telemetry не реже 50 мс во время пауз
                try:
                    self.on_tick(time.monotonic(), _st if self.game else None)
                except Exception:
                    pass
        return True

    def file(self, path, actor=None, replay=False, allow_engine_off=False):
        """'ok' | 'paused' | 'ptt' (you keyed up over it) | 'error'
        replay=True: he repeats an old line ("повтори") - it is not remembered as a new one.
        allow_engine_off=True (29.11, аудит B.5): фоновые очереди главного цикла играют и на
        стоянке с заглушенным мотором — реплика не обрывается через 20 мс и не сгорает."""
        if self.ptt and self.ptt.down:
            return "ptt"
        vp = variant_of(path)
        if vp is None:                       # calls the player by a name we don't have in this variant
            return "error"
        path = vp
        rel = _rel(path)                     # 29.11 (аудит B.22): один раз — voicedsp/оверлей/конвой/buh ниже
        dist = None
        if self.world and actor:
            dist = self.world.distance(actor)
        try:
            data, sr = sf.read(path, dtype="float32")
            if len(data) == 0 or sr <= 0:    # 29.11 (аудит A.19): пустой/битый файл — пропуск, не краш
                log(f"пустой/битый звук пропущен: {Path(path).name}")
                return "error"
            if actor == "vera" and not replay:
                data = _mix_graf_bark(data, sr, rel)     # 01.12 (стрим #20, Вариант А): лай Графа «вторым актёром» — до degrade(), деградирует вместе с Верой
            if self.world and actor:
                data = degrade(data, sr, dist, far_static_floor(dist))
            elif self.guest_dist is not None and actor:
                data = degrade(data, sr, self.guest_dist, far_static_floor(self.guest_dist))      # гость: эффект по дистанции хозяина
            if not actor and Path(path).name.startswith(("kerchunk_", "enter_")):
                if STATIC_NOW["k"] <= 0:                 # «Помехи: без помех» - no clicks / crackles at all
                    return "ok"
                if OVERLAY and Path(path).name.startswith("kerchunk_"):
                    OVERLAY.telemetry_event("kerchunk")
                data = data * STATIC_NOW["k"] ** 0.5     # half the static = a bit quieter clicks, not silent
            # 22.11: DSP-модуль голосов проезжих (voicedsp, ТЗ Дмитрия): только пулы проезжих,
            # только под пилотом voicedsp_pilot (дефолт выкл). Наши актёры через модуль НЕ проходят.
            if voicedsp.wants(rel, self.cfg):
                data = voicedsp.process(data, sr, rel)
            vol = 0.0 if TRAY_STATE.get("muted") else float(self.cfg["volume"])     # «Тишина в эфире» (tray)
            # 25.11 (cab_bed_pilot): непрерывный фон за говорящим — узкий вызов, никогда не роняет эфир
            # 26.11 (стрим #17, 21:23 — «в эфир вылетают обрывки, не понимаю, кто это»): гейт беда
            # открывался и под FX без говорящего (enter_*-треск при въезде в зону, phone_ping бухгалтерии)
            # — на 0.4–0.8 с в эфир рвала проезжая «магнитола» чужой кабины. Гейт — только под голоса.
            # 28.11 вечер (стрим #19, 20:45:26): голосовое бухгалтерии (не радиопередача, телефон!)
            # перехватывало owner беда на "foreign" — под конец реплики стартовала чужая «магнитола»
            # («cab_bed: switch foreign», реплика обрезана на стриме) — buh из гейта убран: телефон
            # бухгалтерии гейт не открывает (счётчик voices ниже buh считает по-прежнему).
            _nm = Path(path).name
            _wants_bed = bool((self.cfg or {}).get("cab_bed_pilot")) and \
                (bool(actor) or _nm in ("_foreign.wav", "_murmur.wav"))
            _bed_opened = False
            if _wants_bed:
                try:
                    import cab_bed
                    if not cab_bed._wd_started:
                        cab_bed.init(self, load_phrases().get("actors") or {})
                        cab_bed.start_watchdog()
                    # 01.12 (стрим #21, заметка #3): прогрев магнитолы ДО sd.play — чтение трека + radio_chain
                    # (~1–2 с) раньше шли внутри line() ПОСЛЕ старта реплики: закрытие гейта съезжало за конец
                    # голоса и музыка играла дольше тангенты (у Профессора — 10.4 с хвоста вместо голоса)
                    cab_bed.prepare(actor)
                except Exception as e:
                    log(f"cab_bed: {e!r}")
            try:
                t0 = time.monotonic()      # 01.12: опора гейта беда — момент реального старта реплики
                sd.play(data * vol, sr, device=self.cfg["device"])
            except Exception:
                # 29.11 (аудит A.8): устройство из конфига отключено/занято — одна попытка с device=None
                if not self.cfg.get("device"):
                    raise
                log(f"устройство вывода «{self.cfg['device']}» не отвечает — пробую устройство по умолчанию")
                t0 = time.monotonic()
                sd.play(data * vol, sr)
            if OVERLAY:                       # stream overlay: subtitles of what is said (overlay.py)
                OVERLAY.said(rel, actor, len(data) / sr)
            import convoy                        # онлайн-конвой: вторая рация слышит ту же реплику
            if rel:
                convoy.host_send_play(rel, actor, dist)
            if _wants_bed:
                try:
                    import cab_bed
                    cab_bed.line(actor, _voice_end_s(data, sr), started_at=t0)
                    _bed_opened = True
                except Exception as e:
                    log(f"cab_bed: {e!r}")
        except Exception as e:  # missing file, busy/unplugged device: skip, keep the radio alive
            log(f"не смог проиграть {Path(path).name}: {e}")
            return "error"
        self.playing, self.speaker = True, actor
        self._env_t0 = t0
        self._build_env(data, sr)
        if self.on_tick:             # 18.12: старт реплики — сразу speaking/voice_level в /telemetry (force, вне 10 Гц)
            try:
                self.on_tick(t0, None, force=True)
            except Exception:
                pass
        if actor and not replay:
            self.said_n += 1
            self.said[actor] = (path, self.said_n)    # even if you cut him off: "повтори" gets it whole
            self.last_said = actor
        try:
            dur = len(data) / sr            # 01.12: ждём от того же t0, что и sd.play выше (гейт беда — от него)
            while time.monotonic() - t0 < dur + 0.1:
                if self.ptt:
                    self.ptt.poll()
                    if self.ptt.down:            # poll() уже оборвал эфир и пропикал
                        # 29.11 (аудит B.10): гонка pynput/poll — без stop() реплика доигрывала поверх тангенты
                        sd.stop()
                        convoy.host_send_stop()      # онлайн-конвой: реплика оборвана — у гостя тоже
                        if (self.cfg or {}).get("cab_bed_pilot"):
                            try:
                                import cab_bed
                                cab_bed.cut()        # гейт беда закрыть: реплика оборвана, музыка не ждёт её конца
                            except Exception:
                                pass
                        return "ptt"
                time.sleep(0.02)
                if self.game:
                    _st = self.game.state(self.cfg["require_engine_on"])
                    # 29.11 (аудит B.5): allow_engine_off — стоянка с заглушенным мотором не обрывает
                    # фоновые реплики (пауза/меню/выход игры глушат по-прежнему)
                    if _st != "driving" and not (allow_engine_off and _st == "engine_off"):
                        sd.stop()
                        convoy.host_send_stop()
                        if (self.cfg or {}).get("cab_bed_pilot"):
                            try:
                                import cab_bed
                                cab_bed.cut()            # пауза игры — гейт беда закрыть
                            except Exception:
                                pass
                        return "paused"
                if self.on_tick:     # 18.12: голосовой тик -> /telemetry не реже 50 мс во время реплики
                    try:
                        self.on_tick(time.monotonic(), _st if self.game else None)
                    except Exception:
                        pass
            if actor:
                self.spoke.add(actor)
                self.spoke_at[actor] = time.monotonic()
            # 29.11 (аудит A.19): «buh» — строго по _rel (папка установки/профиля с «buh» в имени
            # больше не делает КАЖДЫЙ звук «голосом»); _rel посчитан выше один раз (B.22)
            if actor or Path(path).name in ("_foreign.wav", "_murmur.wav") or (rel and "/buh/" in f"/{rel}"):
                self.voices += 1
            for grp in _contra_groups():          # шутка сыграна — вариации с другими числами молчат
                if str(path) in grp:
                    _CONTRA_BLOCKED.update(grp)
            return "ok"
        finally:
            if _bed_opened:    # 01.12 (стрим #21, заметка #3): штатный выход — гейт беда закрыть гарантированно
                try:
                    import cab_bed
                    cab_bed.cut()
                except Exception:
                    pass
            self.playing = False
            self._env = None
            if actor:
                self.last_speaker, self.last_t = actor, time.monotonic()
            self.speaker = None
            if self.on_tick:         # 18.12: конец реплики — сразу speaking=""/voice_level=0.0 в /telemetry (force)
                try:
                    self.on_tick(time.monotonic(), None, force=True)
                except Exception:
                    pass

    def street(self, data, sr, actor=None):
        """Звук «с улицы» (гудок с дороги, пилот «мигни — бибикну»): БЕЗ радиофильтра и помех —
        он не из рации. Громкость по конфигу, «Тишина в эфире» вежливо глушит и его; ПТТ/пауза прерывают."""
        try:
            vol = 0.0 if TRAY_STATE.get("muted") else float(self.cfg["volume"])
            try:
                sd.play(np.asarray(data, dtype=np.float32) * vol, sr, device=self.cfg["device"])
            except Exception:
                # 29.11 (аудит A.8): устройство из конфига не отвечает — одна попытка с device=None
                if not self.cfg.get("device"):
                    raise
                log(f"устройство вывода «{self.cfg['device']}» не отвечает — пробую устройство по умолчанию")
                sd.play(np.asarray(data, dtype=np.float32) * vol, sr)
        except Exception as e:  # busy/unplugged device: skip, keep the radio alive
            log(f"не смог проиграть звук с дороги: {e}")
            return "error"
        self.playing = True
        try:
            t0, dur = time.monotonic(), len(data) / sr
            while time.monotonic() - t0 < dur + 0.1:
                if self.ptt:
                    self.ptt.poll()
                    if self.ptt.down:
                        sd.stop()        # 29.11 (аудит B.10): как в file() — гарантированно глушим звук
                        return "ptt"
                time.sleep(0.02)
                if self.game:
                    _st = self.game.state(self.cfg["require_engine_on"])
                    if _st != "driving":
                        sd.stop()
                        return "paused"
                if self.on_tick:         # 18.12: голосовой тик -> /telemetry не реже 50 мс во время звука
                    try:
                        self.on_tick(time.monotonic(), _st if self.game else None)
                    except Exception:
                        pass
            return "ok"
        finally:
            self.playing = False

    def item(self, name):
        if name.startswith("scene/"):
            d = SCENES / name.split("/", 1)[1]
            try:
                meta = json.loads((d / "scene.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:      # 29.11 (аудит A.19): битый scene.json — пропуск сцены, не краш
                log(f"сцена {name}: scene.json не прочитался ({e!r}) — пропуск")
                return "error"
            for i, (actor, pause) in enumerate(zip(meta["actors"], meta["pauses"]), 1):
                if i > 1 and not self.idle(pause):
                    return "paused"
                if self.ptt and self.ptt.down:
                    return "ptt"
                r = self.file(snd(d / f"{i:02d}.wav"), actor)
                if r in ("paused", "ptt"):
                    return r
            return "ok"
        return self.file(snd(AUDIO / f"{name}.wav"), name.split("/")[0])


PLAYER = Player()


def _short_path(p):
    """WinAPI GetShortPathNameW -> короткий 8.3 путь (ASCII) или None (отключён/нет/не ASCII)."""
    try:
        k32 = ctypes.windll.kernel32
        n = k32.GetShortPathNameW(str(p), None, 0)
        if not n:
            return None
        buf = ctypes.create_unicode_buffer(n)
        if not k32.GetShortPathNameW(str(p), buf, n):
            return None
        s = buf.value
        return s if s and s.isascii() else None
    except Exception:
        return None


def _native_model_path(name):
    """Путь к локальной модели для нативных C++ движков (ctranslate2 в faster-whisper).
    29.11 (аудит B.12): полный путь с кириллицей (%LOCALAPPDATA% с русским именем пользователя)
    часть сборок C++ не открывает. Когда cwd совпадает с ROOT (launcher.py выставляет os.chdir(ROOT)),
    модель внутри ROOT отдаём ОТНОСИТЕЛЬНЫМ путём; иначе — короткий 8.3 путь (GetShortPathNameW),
    если он есть. Не путь (имя модели HuggingFace) — без изменений."""
    try:
        p = Path(str(name))
        if not p.is_absolute():
            return str(name)
        try:
            rel = p.relative_to(ROOT)
            if Path.cwd() == ROOT:               # относительный путь валиден только из cwd == ROOT
                return rel.as_posix()
        except ValueError:
            pass
        short = _short_path(p)
        if short:
            return short
    except Exception:
        pass
    return str(name)


def _whisper_load(name):
    """Загрузка faster-whisper. 29.11 (аудит A.6): в frozen-сборке сеть запрещена — модель берётся
    только из локальной папки (иначе была бы попытка скачать с HuggingFace).
    29.11 (аудит B.12): путь — через _native_model_path (кириллица в %LOCALAPPDATA%)."""
    from faster_whisper import WhisperModel
    kw = {"local_files_only": True} if getattr(sys, "frozen", False) else {}
    return WhisperModel(_native_model_path(name), device="cpu", compute_type="int8", cpu_threads=4, **kw)


def _clean_mic_gate_audio(audio, sr):
    """04.12 (USB-тангента mic_gate): чистка записи, снятой по сигналу микрофона, перед ASR.
    Конденсатор тангенты (кнопка в цепи микрофона) даёт DC-смещение, щелчки включения/выключения
    и ~150 мс тишины в хвосте от дебаунса отпускания. ФВЧ 80 Гц (2-й порядок) убирает DC и
    низкочастотный толчок конденсатора; затем срезаем хвостовую тишину блоками по 25 мс, хвостовой
    щелчок выключения (120 мс) и начальный хвост щелчка включения (100 мс) — но никогда не в ноль:
    речь короче ~0.3 с после срезов не трогаем. Любой сбой (нет scipy, sr<=0, короткий буфер) —
    безопасный fallback: возвращаем буфер как есть (float32), не падаем."""
    y = np.asarray(audio, dtype=np.float32)
    if len(y) == 0:
        return y.astype(np.float32)
    try:
        from scipy.signal import butter, sosfilt
        if sr > 0 and len(y) > 3:            # короткий буфер фильтр не потянет — пропускаем
            sos = butter(2, 80, btype="highpass", fs=sr, output="sos")
            y = sosfilt(sos, y).astype(np.float32)
    except Exception:
        pass                                 # scipy недоступен/ошибка фильтра — чистим без ФВЧ
    if sr > 0:
        min_keep = int(0.30 * sr)
        # хвостовая тишина блоками по 25 мс (дебаунс отпускания ~150 мс); хотя бы один блок оставляем
        block_n = max(1, int(0.025 * sr))
        end = len(y)
        while end > block_n:
            blk = y[end - block_n:end]
            rms = float(np.sqrt(np.mean(blk * blk)))
            peak = float(np.max(np.abs(blk)))
            if rms < 0.0003 and peak < 0.0015:
                end -= block_n
            else:
                break
        y = y[:end]
        # хвостовой щелчок выключения — 120 мс с конца, если после среза останется >= 0.3 с
        tail_n = int(0.12 * sr)
        if len(y) - tail_n >= min_keep:
            y = y[:len(y) - tail_n]
        # начальный хвост щелчка включения — 100 мс с начала, если после среза останется >= 0.3 с
        head_n = int(0.10 * sr)
        if len(y) - head_n >= min_keep:
            y = y[head_n:]
    return y.astype(np.float32)


# ---------------------------------------------------------------- the player's voice (local, no network)
class Ears:
    """Microphone + local speech recognition (faster-whisper on CPU).
    The mic stream stays open; while PTT is held we keep the audio (+0.3 s before the press)."""
    HALLUCINATIONS = ("субтитр", "продолжение следует", "спасибо за просмотр", "редактор субтитров", "подпишись")
    # a hint of the channel's words: without it whisper hears «кто в эфире» as «кто вы, Хире/Сири»
    PROMPT = ("Рация, канал дальнобойщиков. Кто в эфире? Повтори. Приём. Железяка. Михалыч, Стас, Янек, Ласточка, Борода, "
              "Сорока, Студент, Профессор, Петровна, Тень, Витёк, Сова, Палыч, Кардан, Лиса, Самарканд, Ковбой, Кинолог.")
    _LATIN_RE = re.compile(r"[A-Za-z]")   # 24.11: латиница в выводе GigaAM = иностранная фраза -> фолбэк в whisper

    @staticmethod
    def _latin_dominant(text):
        """True, если латинских букв ≥50% от всех букв или кириллицы нет совсем (Испытатель, 24.11):
        «Thank you, stranger» — фолбэк; «про DLC в ETS2 расскажи» — нет."""
        n_lat = len(Ears._LATIN_RE.findall(text))
        n_cyr = len(re.findall("[А-Яа-яЁё]", text))
        n_all = n_lat + n_cyr
        return bool(n_all) and (n_lat >= 0.5 * n_all or n_cyr == 0)

    MAX_REC_S = 30           # 29.11 (аудит A.7): длиннее не пишем — зависший PTT не съест RAM
    STALE_S = 300            # 29.11 (аудит A.7): результаты/языки старше 5 минут выбрасываем

    def __init__(self, cfg):
        import collections
        import queue
        import threading
        self.ok, self.model, self.recording = False, None, False
        self._lock = threading.Lock()    # 29.11 (аудит A.7): pre/buf/recording/sr — callback аудио-потока vs start/stop/open
        self._open_lock = threading.RLock()   # 29.11 (аудит, гонка mic_set vs watchdog): open()/смена cfg["mic"]["device"]
                                              # — атомарно; RLock: reopen_from_cfg читает cfg под ним и зовёт open()
        self._rec_t0 = 0.0               # monotonic начала записи (для лимита длины)
        self.buf, self.pre = [], collections.deque(maxlen=8)     # ~0.4 s of 50 ms blocks before the press
        self.jobs, self.results = queue.Queue(), {}
        self.langs = {}                  # 29.11 (аудит A.7): job -> язык — атрибут ЭКЗЕМПЛЯРА (был атрибутом класса!)
        self.stream, self.dev_name, self.sr = None, "", 48000
        self.last_info = "ещё не нажимали"      # shown in the tray menu: what the radio heard last time
        self.on_silent = None                    # callback: pressed, but the microphone gave silence
        self.on_block = None                     # 04.12 (mic_gate): PTT.feed_mic_block — блоки микрофона наружу
        self.mic_gate = False                    # 04.12 (mic_gate): запись без pre-ролла, чистка в _worker
        # 24.11 (gigaam_pilot): GigaAM v3 первым движком; модель ищется лениво (первое нажатие), путь — из конфига
        self.gigaam_pilot = bool(cfg.get("gigaam_pilot"))
        self.gigaam_dir = cfg.get("gigaam_model_dir") or ""
        c = cfg.get("mic") or {}
        if not c.get("enabled", True):
            self.dev_name = "выключен в настройках"
            return
        if not self.open(c.get("device", "")):
            return
        self.ok = True
        self.want_model = threading.Event()
        threading.Thread(target=self._worker, args=(c.get("model", "small"),), daemon=True).start()

    def open(self, want):
        """(Re)open the microphone: by name from config / tray menu, else mic.pick (skips virtual ones)."""
        with self._open_lock:
            return self._open_locked(want)

    def reopen_from_cfg(self, cfg):
        """29.11 (аудит, гонка mic_set vs next_ears_watch): переоткрытие по устройству из конфига —
        чтение cfg и open() АТОМАРНО под _open_lock: иначе watchdog успевал прочитать СТАРОЕ имя
        устройства и откатывал выбор пользователя из трея."""
        with self._open_lock:
            return self._open_locked((cfg.get("mic") or {}).get("device", ""))

    def _open_locked(self, want):
        import mic
        dev, name, why = mic.pick(sd, want)
        if dev is None:
            log(f"микрофон не найден ({why}) — тангента работает без понимания речи")
            self.dev_name = "не найден"
            return False
        old = self.stream
        self.stream = None
        if old is not None:
            try:
                old.stop()
                old.close()
            except Exception:
                pass
        try:
            sr = int(sd.query_devices(dev)["default_samplerate"])
        except Exception as e:                   # 29.11 (аудит A.8): устройство пропало между pick и опросом
            log(f"микрофон «{name}» не опрашивается: {e!r}")
            self.dev_name = f"{name} — не опрашивается"
            return False
        try:
            # 50 ms blocks: 20 callbacks a second instead of 100 (0.8 % of a core instead of 2.2 %)
            st = sd.InputStream(device=dev, channels=1, samplerate=sr, blocksize=sr // 20,
                                dtype="float32", callback=self._cb)
            st.start()
        except Exception as e:
            log(f"микрофон «{name}» не открылся: {e!r}")
            self.dev_name = f"{name} — не открылся"
            return False
        with self._lock:
            self.sr, self.stream, self.dev_name = sr, st, name
            self.pre.clear()
        log(f"микрофон: {name} ({sr} Гц) — {why}")
        blocked = mic.privacy_blocked()
        if blocked:
            log(f"ВНИМАНИЕ: {blocked}")
        return True

    def _cb(self, indata, frames, t, status):
        block = indata[:, 0].copy()
        with self._lock:
            sr_copy = self.sr
            if self.recording:
                # 29.11 (аудит A.7): лимит длины записи — зависшая тангента не раздувает buf
                if time.monotonic() - self._rec_t0 < self.MAX_REC_S:
                    self.buf.append(block)
            else:
                self.pre.append(block)
        cb = self.on_block          # 04.12 (mic_gate): блок уходит в PTT.feed_mic_block ВНЕ лока —
        if cb is not None:          # callback аудио-потока не ждёт, пока PTT разберётся с событием
            try:
                cb(block, sr_copy)
            except Exception:
                pass

    def start(self):
        if self.ok:
            with self._lock:                 # 29.11 (аудит A.7): deque mutated during iteration больше невозможен
                # 04.12 (mic_gate): при гейте по микрофону pre-ролл — это тишина/шум ДО щелчка тангенты,
                # в ASR он не нужен (щелчки и так срезает _clean_mic_gate_audio)
                self.buf = [] if self.mic_gate else list(self.pre)
                self.recording = True
                self._rec_t0 = time.monotonic()
            self.want_model.set()        # the model loads (~1.7 s) while you speak

    def stop(self):
        """-> job id (or None). Recognition runs in the background thread.
        29.11 (аудит A.7): клик короче CLICK_S в ASR не идёт (не грузим whisper на холостые нажатия)."""
        if not self.ok:
            return None
        with self._lock:
            if not self.recording:
                return None
            self.recording = False
            dur = time.monotonic() - self._rec_t0
            audio = np.concatenate(self.buf) if self.buf else np.zeros(1, np.float32)
            sr = self.sr
        if dur < Operator.CLICK_S:
            return None
        self._sweep()                    # протухшие ключи — перед постановкой новой задачи
        job = time.monotonic()
        self.jobs.put((job, audio, sr, bool(self.mic_gate)))   # 04.12: флаг гейта — для чистки в _worker
        return job

    def _sweep(self):
        """29.11 (аудит A.7): выкидывает протухшие ключи results/langs (таймауты STT, отмены, перезаписи
        нажатий) — раньше копились весь сеанс. job = monotonic момента отпускания."""
        now = time.monotonic()
        for store in (self.results, self.langs):
            for k in tuple(store):
                if now - float(k) > self.STALE_S:
                    del store[k]

    IDLE_UNLOAD_S = 240      # the model holds ~2.2 GB of commit: keep it only while you talk

    def _worker(self, model_name):
        import queue
        local = ROOT / "models" / f"whisper-{model_name}"      # shipped with the installer: no download
        if (local / "model.bin").exists():
            model_name = str(local)
        self._whisper_name = model_name     # 24.11: для ленивой догрузки в _recognize (фолбэк под пилотом)
        try:
            from scipy.signal import resample_poly
            probe = _whisper_load(model_name)   # check it loads at all (в frozen — local_files_only, аудит A.6)
            log(f"распознавание речи готово (whisper {model_name}, грузится на нажатие тангенты)")
        except Exception as e:
            log(f"распознавание речи не загрузилось: {e!r}")
            # 29.11 (аудит A.6): whisper упал/отсутствует, но GigaAM жив — весь Ears не выключаем,
            # остаёмся на GigaAM просто без whisper-фолбэка (иначе каждое нажатие падало бы в except)
            if not self.gigaam_pilot:
                self.ok = False
                return
            log("распознавание: gigaam_pilot — остаёмся на GigaAM (whisper-фолбэк недоступен)")
            probe = None
        if probe is not None:
            if self.gigaam_pilot:
                self._bench(probe)   # базовая линия скорости STT в логе по дням; при провале бенча пилот выключается
            # 29.11 (аудит A.4): probe (WhisperModel ~0.5–2.2 ГБ) не держим в RAM весь сеанс. Удаляем
            # во ВСЕХ случаях — раньше del/gc жили внутри `if gigaam_pilot`, и при gigaam_pilot=False
            # probe висел в памяти _worker, пока в while True грузился второй WhisperModel
            del probe
            gc.collect()
        last_use = time.monotonic()
        retry_at = 0.0               # 29.11: повтор whisper после сбоя загрузки — не чаще раза в минуту (лог без спама)
        while True:
            if self.want_model.is_set():
                # 24.11: под пилотом whisper НЕ прегружаем на нажатие — он ленивый, только для фолбэка
                if self.model is None and not self.gigaam_pilot:
                    try:
                        self.model = _whisper_load(model_name)
                    except Exception as e:
                        if time.monotonic() >= retry_at:
                            retry_at = time.monotonic() + 60.0
                            log(f"распознавание: whisper не загрузился: {e!r}")
                last_use = time.monotonic()
            self.want_model.clear()
            try:
                job, audio, sr, is_gate = self.jobs.get(timeout=0.1)     # 29.11 (аудит A.7): sr снят в момент stop() —
            except queue.Empty:                                 # open() меняет self.sr асинхронно относительно jobs
                # 24.11: выгрузка по простою — общий механизм для whisper и GigaAM (не свой таймер)
                with self._lock:
                    rec = self.recording
                if not rec and time.monotonic() - last_use > self.IDLE_UNLOAD_S:
                    if self.model is not None:
                        self.model = None        # frees the memory; next press loads it again
                    if self.gigaam_pilot:
                        import asr_gigaam
                        asr_gigaam.unload()
                continue
            if self.model is None and not self.gigaam_pilot:
                try:
                    self.model = _whisper_load(model_name)
                except Exception as e:
                    # 29.11 (аудит A.4): сбой загрузки не убивает поток _worker; нажатие честно получает пустой ответ
                    if time.monotonic() >= retry_at:
                        retry_at = time.monotonic() + 60.0
                        log(f"распознавание: whisper не загрузился: {e!r}")
                    self.results[job] = ""
                    self._sweep()
                    continue
            last_use = time.monotonic()
            text = ""
            try:
                if is_gate:
                    # 04.12 (mic_gate): срезать DC, щелчки тангенты и хвостовую тишину до записи/ASR
                    audio = _clean_mic_gate_audio(audio, sr)
                sf.write(ROOT / "last_ptt.wav", audio, sr)
                peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
                rms = float(np.sqrt(np.mean(np.square(audio)))) if len(audio) else 0.0
                db = 20 * np.log10(peak + 1e-9)
                log(f"  микрофон: пик {db:.0f} дБ, средний {20 * np.log10(rms + 1e-9):.0f} дБ")
                if peak <= 0.002:
                    # a LIVE mic breathes even in a quiet room (peak -60 dB, rms -85: range ~25 dB); a dead or
                    # wrong device is a flat line (range a couple of dB). Only the flat one «молчит» (Данила 08.11)
                    if db - 20 * np.log10(rms + 1e-9) < 10:
                        self.last_info = f"тишина ({db:.0f} дБ) — микрофон молчит"
                        log(f"  микрофон «{self.dev_name}» молчит — выберите другой в меню значка (Микрофон)")
                        if self.on_silent and len(audio) >= 0.8 * sr:   # a short tap is silent anyway (Kirill 06.11)
                            self.on_silent(self.dev_name)
                    else:
                        self.last_info = f"тишина ({db:.0f} дБ) — микрофон живой, говорите громче/ближе"
                if peak > 0.002:                            # the fifine is quiet (~-45 dB peaks): normalise
                    y = resample_poly(audio / peak * 0.9, 16000, sr).astype(np.float32)
                    text, lang, _meta = self._recognize(y)
                    self.langs[job] = lang   # язык живёт в info, у Segment его нет (AttributeError 22.11); gigaam всегда ru
                    if any(h in text.lower() for h in self.HALLUCINATIONS):
                        text = ""
                    self.last_info = (f"«{text[:40]}»" if text else "звук есть, слов не разобрал") + f" ({db:.0f} дБ)"
            except Exception as e:
                log(f"распознавание: {e!r}")
            self.results[job] = text
            self._sweep()

    def _bench(self, probe_wm):
        """24.11 (gigaam_pilot): самопроверка при старте — эталонный клип через оба движка, строки
        «бенч: gigaam X.XX с» / «бенч: whisper X.XX с» — базовая линия по дням в логе. GigaAM после
        бенча выгружаем: штатная загрузка — ленивая, на первое нажатие тангенты."""
        # 24.11: предохранитель НЕ зависит от эталонного клипа — модуля или модели нет (zip/обновление без
        # модели) -> пилот выключаем сразу, рация живёт на whisper (иначе каждое нажатие падало бы в except)
        try:
            import asr_gigaam
            if asr_gigaam.find_model_dir(self.gigaam_dir) is None:
                log("бенч: модель GigaAM не найдена — пилот выключен, остаёмся на whisper")
                self.gigaam_pilot = False
                return
        except Exception as e:
            log(f"бенч: GigaAM недоступен ({e!r}) — пилот выключен, остаёмся на whisper")
            self.gigaam_pilot = False
            return
        clip = ROOT / "bench" / "stt_bench.wav"
        if not clip.exists():
            log("бенч: нет эталонного клипа cb-radio/bench/stt_bench.wav — пропускаю")
            return
        try:
            y, sr = sf.read(clip, dtype="float32")
            if y.ndim > 1:
                y = y[:, 0]
            if sr != 16000:
                from scipy.signal import resample_poly
                y = resample_poly(y, 16000, sr).astype(np.float32)
            peak = float(np.max(np.abs(y))) if len(y) else 0.0
            if peak > 0.002:
                y = (y / peak * 0.9).astype(np.float32)
            t0 = time.monotonic()
            g_txt = " ".join(asr_gigaam.heard_text(y, self.gigaam_dir).split())
            log(f"бенч: gigaam {time.monotonic() - t0:.2f} с «{g_txt[:40]}»")
            asr_gigaam.unload()
            t0 = time.monotonic()
            segs, _ = probe_wm.transcribe(y, beam_size=5, vad_filter=True, initial_prompt=self.PROMPT)
            w_txt = " ".join(s.text for s in segs).strip()
            log(f"бенч: whisper {time.monotonic() - t0:.1f} с «{w_txt[:40]}»")
        except Exception as e:
            log(f"бенч: gigaam не поднялся ({e!r}) — пилот выключен, остаёмся на whisper")
            self.gigaam_pilot = False

    def _recognize(self, y):
        """-> (text, lang). gigaam_pilot: сначала GigaAM; фолбэк в whisper ТОЛЬКО на латинице (иностранная
        фраза), пустом выводе или обрывке <3 слов без интента. Длинная связная русская фраза без интента
        в whisper НЕ уходит (правило Гемини: без холостого фолбэка) — дальше решает Operator как
        «услышал, но не понял». Без флага — ровно старый путь whisper.
        meta — для стенда/пилота: {"engine": "gigaam"|"whisper", "why": причина фолбэка|None}."""
        meta = {"engine": "whisper", "why": None}
        if self.gigaam_pilot:
            import asr_gigaam
            import intents
            t0 = time.monotonic()
            try:
                g_text = " ".join(asr_gigaam.heard_text(y, self.gigaam_dir).split())
            except Exception as e:
                # 29.11 (аудит B.12): ошибка ONNX-рантайма (нестандартно короткий клип и т.п.) —
                # не пустой ответ игроку, а честный откат на whisper (g_text пуст -> why «пусто»)
                g_text = ""
                log(f"тангента (стт): гигаам не сработал ({e!r}) — фолбэк в whisper", ch="тангента")
            t_g = time.monotonic() - t0
            try:
                g_intent, _ = intents.understand(g_text)
            except Exception:
                g_intent = None
            why = None
            # 24.11 (замечание Испытателя): фолбэк по латинице только когда она доминирует —
            # «ETS2», «DLC» по-русски фолбэка не вызывают
            if self._latin_dominant(g_text):
                why = "латиница"
            elif not g_text:
                why = "пусто"
            elif len(g_text.split()) < 3 and g_intent is None:
                why = "обрывок без интента"
            if why is None:
                meta["engine"] = "gigaam"
                log(f"тангента (стт): гигаам {t_g:.2f} с «{g_text[:50]}»" + (f" [{g_intent}]" if g_intent else ""),
                    ch="тангента")
                return g_text, "ru", meta
            meta["why"] = why
            log(f"тангента (стт): гигаам {t_g:.2f} с — фолбэк в whisper ({why}) «{g_text[:40]}»", ch="тангента")
        if self.model is None:                  # 24.11: ленивая загрузка whisper (под пилотом — только для фолбэка)
            try:
                self.model = _whisper_load(self._whisper_name)
            except Exception as e:
                # 29.11 (аудит A.4/A.6): фолбэк недоступен — не роняем поток, честный пустой ответ
                log(f"распознавание: whisper-фолбэк не загрузился: {e!r}")
                return "", "ru", meta
        segs, info = self.model.transcribe(y, beam_size=5, vad_filter=True,
                                           initial_prompt=self.PROMPT)   # 20.11: язык детектится сам
        segs = list(segs)                       # 21.11: transcribe отдаёт ГЕНЕРАТОР — segs[0] ниже
        text = " ".join(s.text for s in segs).strip()          # ронял всё TypeError'ом ×52 за стрим #12
        if self.gigaam_pilot:
            log(f"тангента (стт): виспер-фолбэк «{text[:50]}»", ch="тангента")
        return text, info.language or "ru", meta


def note_of(text):
    """27.11 (стрим #18, 12:58, прямое требование Шефа): слово «заметка» в ЛЮБОМ месте реплики
    («Э-э, заметка:…», «спасибо, что отметил. Заметка, а-а…») — вся реплика уходит в notes.log,
    в эфир НЕ идёт. -> текст заметки или None."""
    import intents
    if not text:
        return None
    if re.search(r"(?<![а-яa-z0-9])заметк[а-я]*", intents.norm(text)):
        return re.sub(r"^\s*заметка[,:.\s]*", "", text, flags=re.IGNORECASE).strip() or text
    return None


class Operator:
    """Reacts to the player's push-to-talk: recognises what was said (Ears + intents.py) and lets the right
    person answer with a pre-voiced line. Without a microphone it falls back to press length and timing."""
    CLICK_S = 0.6            # shorter press = just a click of the key
    REGREET_S = 30 * 60      # after this long without talking, people greet you again
    STT_WAIT_S = 9.0         # give up waiting for recognition after this (6 s ran out twice 2026-11-05: game + OBS)

    def __init__(self, deck, ears=None):
        self.deck, self.ears = deck, ears
        self.on_air = False
        self.last_talk = -1e9
        self.last_answer_t = -1e9      # 24.11 (спека Дмитрия): момент последнего ответа игроку в эфир — для «человечной» паузы
        self.repeat_until = 0.0      # someone asked "повтори" -> next press gets an answer
        self.pending = None          # (time, group, kind, prefer, addressee)
        self.waiting = None          # (job, release time, interrupted, prefer, overlay_line_id)
        self.last_file = None
        self.rollcalled = {}         # actor -> time until which he ignores another "кто в эфире?"
        self.repeats = {}            # line number (Player.said) -> times repeated; 2 max, then silence
        self.asked = {}              # (actor, intent) -> time: the same question twice -> «я ж уже говорил»
        self.last_topic = {}         # 1.33: actor -> intent последней темы (смена темы сбрасывает «уже говорил»)
        self.guest_pending = False   # «онлайн-конвой»: отвечаем гостю — дружба и настроение не меняются
        self.multi = False           # в реплике несколько вопросов — после ответа играем отбивку «по одному»
        self.viewer_text = None      # 04.12: текст подкола зрителя для выбора отбивки troll (answer читает и обнуляет)
        self.chat_intro_actor = None # 04.12: чей ответ из чата открыть подводкой viewer/intro (answer_op читает и обнуляет)
        self.chat_intro_kind = "intro" # 06.12 (стрим #24): пул подводки — intro (обычный интент) или reply (заглушка dunno/ack/…)
        self._hooked = set()         # hooks_pilot: зацепка — не чаще одной на актёра за сессию (ревью 15.11)
        self._paused = None          # 27.11 (стрим #18): нажатие на паузе — (job, monotonic) до конца STT
        self._note_watch = []        # 18.12 (#29): вытесненные (job, t_rel, lid) — не терять диктовку заметки
    REPEAT_MAX = 2

    def press(self, dur, interrupted, cut_speaker, job=None):
        now = time.monotonic()
        prefer = cut_speaker or (PLAYER.last_speaker if now - PLAYER.last_t < 120 else None)
        if dur < self.CLICK_S:
            kind = "click" if random.random() < 0.3 else None
            log(f"тангента {dur:.1f} с -> {kind or 'тишина'}")
            self.pending = (now + random.uniform(1.2, 3.2), "player", kind, prefer, None) if kind else None
            return
        self.stale = now - self.last_talk > self.REGREET_S   # long silence -> they greet you again
        self.last_talk = now
        if job is not None:                              # wait for the words
            if self.waiting is not None:
                old_job, old_t_rel, _, _, old_lid = self.waiting
                if old_job != job:
                    self.watch_note(old_job, old_t_rel, old_lid)
            # 22.11 (стрим #13): нажатие видно СРАЗУ при отпускании — приглушённая «Ты: …» в журнале/оверлее;
            # you_done() в poll_ears заменит её на распознанный текст (или «(не расслышано)» при таймауте)
            lid = OVERLAY.you_pending() if OVERLAY else None
            self.waiting = (job, now, interrupted, prefer, lid)
            self.pending = None
            return
        self._decide("", interrupted, prefer, now, heard=False)

    def watch_note(self, job, t_rel=None, lid=None):
        if job is not None and self.ears:
            ts = time.monotonic() if t_rel is None else t_rel
            self._note_watch = [x for x in self._note_watch if x[0] != job]
            self._note_watch = (self._note_watch + [(job, ts, lid)])[-6:]
            self._flush_orphan_notes()

    def drop_waiting(self):
        if self.waiting is not None:
            old_job, old_t_rel, _, _, old_lid = self.waiting
            self.waiting = None
            self.watch_note(old_job, old_t_rel, old_lid)

    def _flush_orphan_notes(self):
        if not self._note_watch:
            return
        now = time.monotonic()
        keep = []
        for job, t_rel, lid in self._note_watch:
            if GUEST_QUIET[0]:
                keep.append((job, t_rel, lid))
                continue
            if self.ears and job in self.ears.results:
                text = self.ears.results.pop(job)
                (getattr(self.ears, "langs", None) or {}).pop(job, None)
                note = note_of(text)
                if note is not None:
                    self._write_note(note, text, t_rel, lid)
                elif OVERLAY and lid is not None:
                    OVERLAY.you_done(lid, text, time.time() - (now - t_rel))
            elif now - t_rel <= self.STT_WAIT_S + 5.0:
                keep.append((job, t_rel, lid))
            elif OVERLAY and lid is not None:
                OVERLAY.you_done(lid, "", time.time() - (now - t_rel))
        self._note_watch = keep[-6:]

    def poll_ears(self):
        self._flush_orphan_notes()
        if not self.waiting:
            return
        job, t_rel, interrupted, prefer, lid = self.waiting
        if job in self.ears.results:
            self.waiting = None
            self._decide(self.ears.results.pop(job), interrupted, prefer, t_rel, heard=True,
                     lang=(getattr(self.ears, "langs", None) or {}).pop(job, None), lid=lid)
        elif time.monotonic() - t_rel > self.STT_WAIT_S:
            self.waiting = None
            log("распознавание не успело — отвечаю как без микрофона")
            # 22.11: нажатие остаётся в журнале — строка честно меняется на «(не расслышано)»
            if OVERLAY and lid is not None:
                OVERLAY.you_done(lid, "", time.time() - (time.monotonic() - t_rel))
            self._decide("", interrupted, prefer, t_rel, heard=False)

    def _you_final(self, lid, text, t_rel):
        """22.11: финальный текст нажатия — в pending-строку (не новую), fallback без оверлея/без pending."""
        if OVERLAY and lid is not None:
            OVERLAY.you_done(lid, text, time.time() - (time.monotonic() - t_rel))
        elif OVERLAY:
            OVERLAY.you(text, time.time() - (time.monotonic() - t_rel))

    def _write_note(self, note, text, t_rel=None, lid=None):
        """Запись заметки в notes.log (в эфир не идёт). 27.11 (стрим #18): общая точка для _decide
        и нажатия на паузе."""
        try:
            with open(ROOT / "notes.log", "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {note}\n")
        except OSError:
            pass
        log(f"заметка записана (не в эфир): «{note}»")
        if OVERLAY:
            OVERLAY.sys(f"заметка записана: «{note}»")     # 22.11: системное событие — в /journal
            self._you_final(lid, text, t_rel)

    def paused(self, job):
        """27.11 (стрим #18, 12:14): нажатие на паузе — в эфир не отвечаем, но STT дожидаемся:
        заметка всё равно пишется в notes.log, остальное честно выбрасывается."""
        if self._paused is not None:
            old_job, old_t0 = self._paused
            if old_job != job:
                self.watch_note(old_job, old_t0, None)
        self._paused = (job, time.monotonic()) if (job is not None and self.ears) else None

    def poll_paused(self):
        self._flush_orphan_notes()
        if not self._paused:
            return
        job, t0 = self._paused
        if job in self.ears.results:
            self._paused = None
            text = self.ears.results.pop(job)
            (getattr(self.ears, "langs", None) or {}).pop(job, None)
            note = note_of(text)
            if note is not None:
                self._write_note(note, text)
            else:
                log(f"тангента (стт) на паузе — «{text[:50]}» выброшено (не в эфир)")
        elif time.monotonic() - t0 > self.STT_WAIT_S:
            self._paused = None

    def _decide(self, text, interrupted, prefer, t_rel, heard, lang=None, lid=None):
        import intents
        now = time.monotonic()
        self.heard_text = text
        # 15.11 (user): «Заметка: …» — служебная диктовка себе: пишется в notes.log, в эфир НЕ идёт,
        # дружбу не трогает (случай 15.11: надиктованные задачи ушли Сове и дали +2 дружбы).
        # 27.11 (стрим #18): детект — по слову «заметка» в любом месте реплики, не только в начале
        # 02.12 (ревью чат-пилота): гость/чат (GUEST_QUIET) в личный notes.log НЕ пишет
        note = None if GUEST_QUIET[0] else note_of(text)
        if note is not None:
            self._write_note(note, text, t_rel, lid)
            self.multi = False
            self.support = False
            return
        intent, who = intents.understand(text) if text else (None, None)
        # 18.12 (semantic_intent_pilot): Ступень 2 — строго fallback при промахе стемов, только для игрока
        # (гость/чат GUEST_QUIET не трогаем: у зрителей NONE — легальный viewer/reply). Адресат who сохраняется.
        if (intent is None and text and not GUEST_QUIET[0]
                and (PLAYER.cfg or {}).get("semantic_intent_pilot")):
            try:
                import intent_semantic
                res = intent_semantic.semantic_intent(
                    text, context_flags=(DIRECTOR.context_flags() if DIRECTOR else ()))
                if res.get("accepted"):
                    intent = res["intent"]
                    log(f"тангента: семантический fallback «{text[:60]}» -> {intent} "
                        f"(score={res['score']:.3f}, margin={res['margin']:.3f})")
            except Exception as e:
                log(f"semantic_intent: {e!r}")
        self.reply_attached = False     # 22.11 (решение Дмитрия, экзамен-2): True — адресат приклеен
                                        # по «ответ ему» (последний говоривший), а НЕ распознан в тексте
        # 2026-11-11: несколько вопросов одной репликой («как дела, куда едешь, как погода?») — отвечаем
        # на ПЕРВЫЙ сказанный, остальные отбиваем (раньше срабатывал приоритетный интент, не первый).
        # Грубость в связке не переупорядочиваем: обида важнее порядка.
        if intent and not intent.startswith("graf_") and intent not in ("handle", "name_call", "knows"):
            multi = intents.intent_all(text)
            # 17.11 (стрим #8): ОДНА пасхалка. Старый секретный интент «stream» из тайника при включённом
            # пилоте = включение режима стрима: отдельного ответа нет, в мульти-разборе не дублируется.
            # (без пилота — ниже, в answer(): честное «не понял», как чужая тема)
            if (PLAYER.cfg or {}).get("stream_mode_pilot"):
                if intent == "stream":
                    intent = "stream_on"
                if "stream" in multi:
                    multi = list(dict.fromkeys("stream_on" if m == "stream" else m for m in multi))
            if len(multi) > 1 and intent in multi and "rude" not in multi:
                # 11.11 (разбор стрима 3.4): «пока» в СЕРЕДИНЕ фразы — это «покамест», не прощание:
                # «а чё пока дай? Вер, как дела?» разобралось как bye, Лиса попрощалась (+4 дружбы).
                # Вопрос + «пока» не в начале и не в конце -> bye из связки убираем.
                # «Пока, Михалыч» / «Давай пока» — настоящие прощания, не трогаем.
                if "bye" in multi and intents.is_question(text):
                    words = text.lower().replace("?", " ").replace(",", " ").replace(".", " ").split()
                    if "пока" in words and 0 < words.index("пока") < len(words) - 1:
                        multi.remove("bye")
                # отбивка «по одному» — только при 2+ ВОПРОСАХ в реплике, а не при 2 интентах:
                # «Сорок, привет, как дела» — один вопрос (стрим 14.11: отбивка на каждое приветствие с вопросом)
                # 29.11 (экзамен-800 v4): q_count считаем ДО переупорядочивания — на первый сказанный
                # интент переходим ТОЛЬКО при 2+ вопросах; при одном приоритетный intent от understand() стоит
                q_count = text.count("?") or (1 if intents.is_question(text) else 0)
                if q_count >= 2 and multi[0] != intent:
                    intent = multi[0]
                if "musya" in multi and "handle" in multi:
                    # 22.11: «Борода, кто такая Муся?» — handle («кто такая») матчится раньше по позиции,
                    # но рассказ о кошке (закрытая тема) важнее истории позывного
                    intent = "musya"
                if intent == "greet" and len(multi) > 1:
                    # 15.11 (стрим): «привет + вопрос» — отвечаем на вопрос, приветствие уже в самом ответе
                    # («Привет, Тень. Как дела?» -> greet, вопрос съеден; «Привет, кто в эфире?» -> greet, переклички нет)
                    intent = multi[1]
                self.multi = q_count >= 2
                log(f"тангента: вопросов несколько ({', '.join(multi)}) — отвечаю на первый: {intent}")
        self.knows_target = intents.knows_target(text) if intent == "knows" else None
        if intent == "knows" and self.knows_target == who:
            who = None            # «ты знаешь Бороду?» — вопрос ПРО него, отвечают другие
        # 2026-11-07 (user): a passing foreigner. Your words right after him (and no Russian driver spoke since),
        # or «амиго / хеллоу / бонжур…» within 10 min -> HE answers in his language, laughing («не понял, брат,
        # но хорошей дороги»). Foreign words with no foreigner around -> nobody of ours answers them.
        if heard and text and not who and intent not in ("who", "repeat"):
            fl, ft, fn = FOREIGN_LAST
            fw = foreign_word(text)
            # only small talk goes to him; a real question («где заправиться?», «кто в эфире?») is for our drivers
            right_after = t_rel - ft < FOREIGN_HEARS_S and PLAYER.last_t < ft and intent in FOREIGN_SMALLTALK
            # 05.12 (журнал Сергея, shturman v1.45): в ответ проезжему входим только при РЕАЛЬНОМ пуле
            # ответов. У «ru» есть audio/reactions/foreign/ru (проезжий звучит), но НЕТ пулов
            # foreign_warm/ru и foreign_reply/ru — старое условие перехватывало тангенту, foreign_reply()
            # логировал «ответить нечем — реплики не озвучены» и выходил, проглатывая реплику игрока.
            has_foreign_reply = bool(fl and (reaction_pool("foreign_warm", fl) or reaction_pool("foreign_reply", fl)))
            if has_foreign_reply and fn < FOREIGN_MAX_REPLIES and (right_after or (fw and t_rel - ft < FOREIGN_WORD_S)):
                if OVERLAY:
                    self._you_final(lid, text, t_rel)
                log(f"тангента: «{text}» -> проезжему иностранцу ({fl})")
                self.multi = False             # отвечает иностранец — отбивку «по одному» не играем
                # 20.11 (drafts_stream11): ответил на ЕГО языке -> тёплый пул foreign_warm/<lang>, не отбивка
                self.pending_warm = bool(lang and lang == fl)
                if self.pending_warm:
                    log(f"тангента: язык фразы ({lang}) = языку иностранца — тёплый ответ")
                self.pending = (max(now, t_rel + random.uniform(1.0, 2.2)), "foreign_reply", fl, None, None)
                return
            if fw:
                if OVERLAY:
                    self._you_final(lid, text, t_rel)
                log(f"тангента: «{text}» -> иностранное слово, иностранца рядом нет — наши молчат")
                self.multi = False
                self.pending = None
                return
        self.support = intent == "support"
        if self.support and not reaction_pool("intent", "support"):
            intent = "praise"            # no own lines for support yet: they answer as to praise («спасибо, сынок»)
        group = "player"
        about = None
        # 01.12 (стрим #21, заметка #1, 20:54:45): «А тебе чё, Галя суп не завернула?» — вопрос Михалычу
        # (Галя — его жена), Совы в зоне нет. Голая «галя» из NAMES["sova"] переводила who на sova ->
        # player/absent от Витька. Совы нет (не в зоне и не в 120-с окне left_at), других имён Совы
        # («сова», «совушк», «сава», «галин», «ковтун») в фразе нет, а Михалыч в зоне и на связи — он и отвечает
        if (who == "sova" and self.deck.allowed is not None
                and "sova" not in (self.deck.allowed | self.deck.allowed_far)
                and time.monotonic() - self.deck.left_at.get("sova", -1e9) >= 120
                and re.search(r"(^| )галя( |$)", intents.norm(text or ""))
                and not re.search(r"сова|совушк|сава|галин|ковтун", intents.norm(text or ""))
                and "mihalych" in self.deck.allowed
                and not self.deck.offline("mihalych")):
            log("тангента: «Галя» при Михалыче в зоне (Совы нет) -> mihalych")
            who = "mihalych"
        if who and who != "buh" and self.deck.allowed is not None and who not in (self.deck.allowed | self.deck.allowed_far):
            if time.monotonic() - self.deck.left_at.get(who, -1e9) < 120:
                # 11.11 (разбор стрима 3.2): уехал из зоны секунды назад — ещё слышит.
                # Не «вопрос ПРО него»: он отвечает САМ через помехи (дальний), а не «не знаю» от постороннего
                pass
            else:
                # a name of somebody NOT in range: a question ABOUT him ("Сороку никто не видел?"), not to him -
                # those in range answer; with no recorded line on that, "не знаю / не видел"
                if intent == "ten_name":
                    # 15.11 (разбор 2 Клода): Тень не в зоне — «Серёга» просто неизвестное имя.
                    # absent («его нет в эфире») подтвердил бы, что Серёга — это Тень: тайна раскрыта. Молчим/«не знаю».
                    intent, who = None, None
                else:
                    about, who = who, None
        reply = False
        # 30.11 (стрим #20, «Показент.»): прощание/благодарность уехавшему — окно шире (45 с вместо 25)
        # и льгота left_at < 120 с: «пока» через полминуты после отъезда Студента — это Студенту,
        # а не ближнему (баг: bye уехавшему student ушло Ковбою, и тот подписался с эфира)
        reply_win = 45 if intent in ("bye", "thanks") else 25
        if (not who and not about and heard and PLAYER.last_speaker and t_rel - PLAYER.last_t < reply_win
                and intent not in ("who", "repeat") and not (intent or "").startswith("graf_")):
            # 2026-11-06 (user): a driver has just finished, you answer right away without a name -> you are
            # talking to HIM (before, 40% of the time somebody else answered). Only if he is still in range.
            a = PLAYER.last_speaker
            near = self.deck.allowed is None or a in self.deck.allowed
            if intent in ("bye", "thanks") and not near:
                # уехал из зоны <120 с назад — ещё слышит прощание (3.2); ответит дальним через grace
                near = time.monotonic() - self.deck.left_at.get(a, -1e9) < 120
            if not self.deck.offline(a) and near:
                who, reply = a, True
                self.reply_attached = True   # 22.11: адресат приклеен, не распознан в тексте (экзамен-2)
        question = intents.is_question(text) if text else False
        if intent == "repeat":
            group, kind = "special", "repeat"             # he says his last line again (or keeps quiet)
        elif about:
            # 2026-11-11: «Профессор, как дела?» когда его нет в зоне — это вопрос ПРО него:
            # ближние отвечают «не знаю / не видел его», а не за него (баг: Ласточка отвечала за Профессора)
            # 2026-11-12: пул absent — «его нет в эфире, далеко ушёл» (основной ответ), dunno — для разнообразия
            if random.random() < 0.75 and reaction_pool("player", "absent"):
                group, kind = "player", "absent"
            else:
                group, kind = "player", "dunno"
        elif interrupted and not intent and random.random() < 0.7:     # a clear question is answered anyway
            kind = "interrupt"
        elif heard and not text:
            kind = "not_heard" if random.random() < 0.7 else None      # pressed, but said nothing clear
        elif intent == "who":
            group, kind = "special", "who"                # roll call: everybody in range answers once
        elif intent in ("dist", "eta", "meet", "horn") or intent in SECRET_KINDS:
            # horn сюда же: иначе «бибикни» падало в player/ack и сцена «мигни — бибикну» никогда не вызывалась
            # (стрим 14.11: 5 просьб «бибикни» -> player/ack, гудок не звучал ни разу)
            group, kind = "intent", intent                # «живые ответы»: picked by distance / route / friendship
        elif intent == "knows":
            group, kind = "intent", "knows"               # «ты знаешь <X>?» — по графу canon_relations (1.33)
        elif intent == "name_call":
            group, kind = "intent", "name_call"           # обращение по имени-отчеству/фамилии (1.34)
        elif intent == "news" and reaction_pool("player", "news"):
            group, kind = "player", "news"                # «какие новости» (2026-11-12): событие, не самочувствие
        elif intent == "its_me" and reaction_pool("player", "its_me"):
            group, kind = "player", "its_me"              # «это ты?» (2026-11-12): подтверждает сам адресат
        elif intent == "calm_down":
            group, kind = "intent", "calm_down"           # «успокойся» — да/нет по настроению, с последствием
        elif intent == "hush":
            group, kind = "intent", "hush"                # «помолчим» — один отвечает, эфир стихает
        elif intent in ("music_down", "music_up"):
            # 26.11 (стрим #16, 21:38, идея Дмитрия): «убавь музыку» — cab_bed duck личной
            # магнитолы адресата; ответ-подтверждение — _music_down_answer (фолбэк на player/ack)
            group, kind = "intent", intent
        elif intent == "sorry":
            group, kind = "intent", "sorry"               # извинение — обидевшемуся, не случайному адресату
        elif intent == "swear":
            # 15.11 (ревью Клода, стенд seed 7/21): мат в эфире БЕЗ адресата (анекдот «медведь на мине»)
            # — не обида. Добродушная отбивка (своего пула пока нет — player/ack), дружбу не трогает.
            # 2-й круг: на ВОПРОС («Иди ты! Серьёзно?») «принял» не годится — честное «не знаю».
            # 28.11 (решение Шефа, экзамен-800 v3): пул intent/swear («какой мудак придумал сужение» —
            # эфир добродушно подхватывает возмущение, реплики чистые). Пула ещё нет в озвучке —
            # прежний маршрут player/dunno|swear. swear_q (сочувствие на мат-вопрос) не трогаем.
            if reaction_pool("intent", "swear"):
                group, kind = "intent", "swear"
            else:
                group, kind = "player", ("dunno" if question else "swear")
        elif intent and intent.startswith("graf_") and reaction_pool("graf", intent[5:]):
            group, kind = "graf", intent[5:]              # the dog: only Vera answers (who = vera)
        elif intent in ("stream_on", "stream_off"):
            group, kind = "intent", intent                # пасхалка «мы на стриме» (16.11) — обработка в answer()
        elif intent == "musya":
            # 22.11 (drafts_arcs_forward §5): «кто такая Муся» — рассказ Бороды (story/musya);
            # пула intent/musya НАМЕРЕННО нет — обработка в answer() -> _musya_answer
            group, kind = "intent", intent
        elif intent and intent != "greet" and reaction_pool("intent", intent):
            group, kind = "intent", intent                # a clear question gets a real answer, even first
        elif intent == "football":
            group, kind = "player", "dunno"               # пула intent/football пока нет: честное «не знаю», не «принял» на вопрос (ревью 15.11)
        elif intent == "greet" or not self.on_air or getattr(self, "stale", False):
            # 14.11: мусорная ASR-реплика С именем («Сорока, Расскажений, Гдот.») — не приветствие,
            # а неудавшийся вызов: честное «не понял», а не «привет» из тишины
            kind = "greet" if (intent == "greet" or question or not who) else "not_heard"
        elif now < self.repeat_until:
            # 15.11 (пакет стенда): в окне «не расслышал, повтори» на явный ВОПРОС нельзя «принял»
            kind = ("dunno" if random.random() < 0.5 else "not_heard") if question else "ack"
        elif heard and not intent:
            # words heard but nothing we know. A question (or about someone not here) -> "не знаю / не видел"
            # or "не понял"; a statement / warning from you -> "принял"
            r = random.random()
            if about:
                kind = "dunno"
            elif question:
                kind = "dunno" if r < 0.65 else "not_heard"
            else:
                kind = "ack" if r < 0.8 else "not_heard"
        elif who:
            # 15.11 (стрим, 4 случая): «принял» на ВОПРОС запрещён (правило 04.11) — честное «не знаю/не расслышал»
            r = random.random()
            kind = ("dunno" if r < 0.65 else "not_heard") if question else "ack"
        else:
            r = random.random()
            if question:                         # 15.11: и без адресата на вопрос не «принял»
                kind = "dunno" if r < 0.65 else "not_heard"
            else:
                kind = "ack" if r < 0.7 else "not_heard" if r < 0.9 else None
        if group == "intent" and who and kind not in ("thanks", "bye", "radio_check", "help", "repeat", "praise", "rude",
                                                       "mock", "bot", "support", "stream_on", "stream_off", "musya",
                                                       "flare"):
            # step 2 of «вариативность» (2026-11-05): asked him the same within 10 min -> he notices
            # 17.11 (стрим #8): stream_on/stream_off — НЕ повтор: повторная фраза сама по себе значима
            # (stream_ack «уже вкл» / тихое выключение), ремап «stream»->«stream_on» сюда попадать не должен
            # 2026-11-08: «как дела» и «как настроение» — один интент how_are_you, но разные вопросы:
            # ключ повтора считаем по формулировке, иначе «как настроение» после «как дела» = ложный повтор
            ask_kind = "how_are_you:mood" if kind == "how_are_you" and "настро" in text else kind
            # 1.33 (Игорь): новая тема у того же адресата сбрасывает «уже рассказывал» —
            # повторный вопрос считается повтором только ВНУТРИ одной темы
            if self.last_topic.get(who) not in (None, ask_kind):
                for k_ in [k for k in self.asked if k[0] == who]:
                    del self.asked[k_]
            self.last_topic[who] = ask_kind
            last = self.asked.get((who, ask_kind))
            self.asked[(who, ask_kind)] = now
            if last and now - last < 600 and random.random() < 0.7 and any(x[0] == who for x in reaction_pool("player", "already")):
                group, kind = "player", "already"
        if who:
            prefer = who
        if OVERLAY and heard:
            self._you_final(lid, text, t_rel)
        log(f"тангента: «{text}» -> {intent or '?'}{' для ' + who if who else ''}{' (ответ ему)' if reply else ''}"
            f"{' про ' + about if about else ''}"
            f"{' (вопрос)' if question else ''} => {group}/{kind or 'тишина'}"
            if heard else f"тангента{' (перебил)' if interrupted else ''} -> {kind or 'тишина'}")
        # 24.11 (спека Дмитрия): пауза «как человек» — от момента последнего ответа, а не от распознавания.
        # Давно молчали (>=10 с) — «потянулся, взял тангенту»; недавно отвечали — «тангента в руке».
        # Обе ветки (heard и без микрофона) — это про хват, не про STT; max(now, t_rel + delay) не тронут.
        delay = random.uniform(1.8, 2.2) if now - self.last_answer_t >= 10 else random.uniform(1.65, 1.95)
        if heard and text and intent != "hush" and not GUEST_QUIET[0] \
                and time.monotonic() < HUSH_UNTIL[0]:
            HUSH_UNTIL[0] = 0.0                          # сам заговорил — тишина кончилась
            HUSH_BACK[0] = None                          # «кто возвращается первым» больше не играет
            log("тишина снята: игрок заговорил")
        self.said_text = text                            # для «передай»: «привет от…» ловим по форме реплики
        if heard and text and not GUEST_QUIET[0] and time.monotonic() < CARE_WIN[0] \
                and self._care_answer(text):             # гость/чат личное окно CARE_WIN не закрывает
            self.pending = None                          # ответ на «ты как, не спишь?» обработан — двойного ответа нет
            return
        self.pending = (max(now, t_rel + delay), group, kind, prefer, who) if kind else None
        if intent == "bye" and not GUEST_QUIET[0]:
            # 02.12 (ревью чат-пилота): «пока» из чата/от гостя не закрывает эфир игрока
            self.on_air = False                          # you left the channel: next time they greet you again

    def due(self):
        return self.pending and time.monotonic() >= self.pending[0]

    def _lane_answer(self, who, prefer):
        """«Куда едешь?» -> his own city on the way he is going (world.goal). True if somebody answered.
        Asked by name: only he (near, or just out of range through the noise); else somebody in range."""
        w = getattr(self, "world", None)
        if not w or self.deck.allowed is None:
            return False
        here = [a for a in self.deck.allowed if not self.deck.offline(a)]
        far = [a for a in (self.deck.allowed_far or ()) if not self.deck.offline(a)]
        if who:
            order = [who] if who in here or who in far else []
        else:
            order = ([prefer] if prefer in here else []) + random.sample(here, len(here))
        for a in order:
            g = w.goal(a, has_pool=lambda c: any(x[0] == a for x in reaction_pool("lane", c)))
            pool = [x for x in reaction_pool("lane", g) if x[0] == a] if g else []
            if pool:
                actor, wav = pool[0]
                heard(wav)
                log(f"ответ: куда едет — {actor} на {g}")
                if PLAYER.file(wav, actor) == "ok":
                    bond_add(actor, 2 if who == actor else 1, "куда едет")
                    self.deck.on_air.add(actor)
                    self.on_air = True
                    self._maybe_cross(actor, "intent")
                return True
            # 1.33 Исландия: нет своего города-направления — исландские маршруты («хрен выговоришь»)
            isl = line_of("intent", "route", a) if random.random() < 0.6 else None
            if isl:
                log(f"ответ: куда едет — {a} (исландский маршрут)")
                if PLAYER.file(isl[1], a) == "ok":
                    bond_add(a, 2 if who == a else 1, "куда едет")
                    self.deck.on_air.add(a)
                    self.on_air = True
                return True
        return False

    def _honest(self, kind, who):
        """Police / weather questions: an answer the speaker can actually know. -> (actor, wav) or None."""
        w = getattr(self, "world", None)
        if not w or self.deck.allowed is None:
            return None
        here = [a for a in self.deck.allowed if not self.deck.offline(a)]
        if kind == "police":
            # only somebody who comes from where you're going can tell; the one you called first
            knowers = [a for a in here if w.knowledge(a) is not None]
            if who:
                order = [who] if who in knowers else []   # 15.11: спросили по имени — отвечает только он
            else:                                          #    (не знает — дальше честный police_unknown/dunno)
                order = random.sample(knowers, len(knowers))
            for a in order:
                k = w.knowledge(a)
                pick = line_of("world", "police_yes" if k in ("camera", "police") else "police_no", a)
                if pick:
                    log(f"  {a} знает дорогу впереди: {k}")
                    return pick
            return None
        if kind == "road":
            # like police: only somebody coming from your way ahead knows the road there
            knowers = [a for a in here if w.knowledge(a) is not None]
            if who:
                order = [who] if who in knowers else []   # 15.11: спросили по имени — отвечает только он
            else:
                order = random.sample(knowers, len(knowers))
            for a in order:
                k = w.knowledge(a)
                pick = line_of("world", "police_yes" if k in ("camera", "police") else "clear", a)
                if pick:
                    log(f"  {a} знает дорогу впереди: {k}")
                    return pick
            return None
        if kind == "weather":
            wk = weather_kind(getattr(self, "game", None), w)
            pool = [x for x in reaction_pool("weather", wk) if x[0] in here]
            mine = [x for x in pool if x[0] == who]
            if not pool and who:
                # nobody near has a word on it: the one you called by name answers from further out,
                # barely heard (without a name nobody far answers - 2026-11-06)
                far = [a for a in self.deck.allowed_far if a == who and not self.deck.offline(a)]
                pool = [x for x in reaction_pool("weather", wk) if x[0] in far]
                if pool:
                    log("  про погоду отвечает дальний")
            if not pool:
                return None
            mine = [x for x in pool if x[0] == who]     # 15.11: пересчёт после подмешивания дальнего
            if who and not mine:
                return None                     # 15.11: спросили по имени, а у него про погоду слова нет — честный dunno ниже
            pick = random.choice(fresh_first(mine or pool))
            heard(pick[1])
            return pick
        return None

    def _police_ack(self, who, prefer):
        """22.11 (стрим #13): игрок ПРЕДУПРЕДИЛ эфир про полицию (утверждение, не вопрос) — ближний подтверждает
        приём и предупреждение уходит на народную карту (world.add_tip): встречные потом честно ответят
        police_yes / warn_police. Реплики: пул intent/police_ack («принял, спасибо»); пока его нет на диске —
        грейсфул-деградация на player/ack, тишины в ответ на предупреждение нет."""
        w = getattr(self, "world", None)
        if w and getattr(w, "px", None) is not None:
            try:
                import math
                h = w.add_tip()
                log(f"народная карта: предупреждение о полиции принято (пост в {h and round(math.hypot(h['x'] - w.px, h['z'] - w.pz))} м впереди)")
            except Exception as e:
                log(f"народная карта: не записал предупреждение: {e!r}")
        if self.deck.allowed is None:
            return True
        here = [a for a in self.deck.allowed if not self.deck.offline(a)]
        pool = [x for x in reaction_pool("intent", "police_ack") if x[0] in here]
        if not pool:
            pool = [x for x in reaction_pool("player", "ack") if x[0] in here]
        if who:
            mine = [x for x in pool if x[0] == who]
            pool = mine or pool                     # предупредил по имени — подтверждает он сам
        pick = self.deck.choose(pool, prefer=prefer) if pool else None
        if not pick:
            log("ответ: предупреждение о полиции приняли молча (некому подтвердить)")
            return True
        log(f"ответ: предупреждение о полиции принято ({pick[0]})")
        if PLAYER.file(pick[1], pick[0]) == "ok":
            bond_add(pick[0], 2 if who == pick[0] else 1, "предупреждение о полиции")
            self.deck.on_air.add(pick[0])
            self.on_air = True
        return True

    # ---------------- 22.11: пакет «арки вперёд» ----------------

    def _kofe_on_support(self):
        """Арка «Ковбой зовёт Сову на кофе» (drafts_arcs_forward §1): каждый intent support, пока арка
        открыта, копит счётчик; 1–4 = kofe_support[N] сразу после обычного ответа; на 4-й — сцена
        (однократно, окно 22:00–01:00, оба в эфире; иначе ждёт — счётчик не сгорает)."""
        w = self.world
        arcs = _arcs(w)
        k = arcs.setdefault("kofe", {"n": 0, "scene": False, "after_day": -1, "after_done": False})
        if k.get("scene"):
            return
        k["n"] = min(int(k.get("n", 0)) + 1, 4)
        _arcs_save(w)
        i = k["n"] - 1
        if reaction_pool("quest", "kofe_support") and i < 4:
            KOFE_Q.append((time.monotonic() + random.uniform(2.0, 4.0), "bahti", "kofe_support", i))
            log(f"арка кофе: поддержка {k['n']}/4")
        if k["n"] >= 4:
            self._kofe_try_scene()

    def _kofe_try_scene(self):
        w = self.world
        k = (_arcs(w).get("kofe") or {})
        if k.get("scene") or w is None or self.deck.allowed is None:
            return
        here = {a for a in self.deck.allowed if not self.deck.offline(a)}
        if not {"bahti", "sova"} <= here:
            log("арка кофе: сцена ждёт — не оба в эфире")
            return
        if w.game_min is None:                       # 25.11: время неизвестно — ночную сцену не ставим
            log("арка кофе: сцена ждёт — игровое время ещё неизвестно")
            return
        hour = (w.game_min % 1440) / 60
        if not (hour >= 22.0 or hour < 1.0):
            log("арка кофе: сцена ждёт — не ночное окно 22:00–01:00")
            return
        pool = reaction_pool("quest", "kofe_scene")
        if len(pool) < 4:
            return
        t = time.monotonic() + random.uniform(2.0, 4.0)
        for i, (a, _) in enumerate(pool[:4]):
            KOFE_Q.append((t, a, "kofe_scene", i))
            t += 4.5
        _arcs(w)["kofe"]["scene"] = True
        _arcs(w)["kofe"]["after_day"] = int(w.game_min // 1440)
        _arcs_save(w)
        self.deck.on_air.update(("bahti", "sova"))
        self.on_air = True
        log("арка кофе: СЦЕНА «зовёт Сову на кофе»")

    def _musya_answer(self, who):
        """«Кто такая Муся» (drafts_arcs_forward §5): рассказывает ТОЛЬКО Борода, и только когда в эфире
        (иначе честная тишина, рассказ НЕ флагуется). Варианты 1–3 без повторов до исчерпания; повторный
        вопрос в той же сессии → добивки по порядку; обе сыграны — обычный путь (не «уже говорил»)."""
        if who and who != "boroda":
            return False          # спросили не у Бороды — честный dunno дальше по коду
        if self.deck.allowed is None or "boroda" not in self.deck.allowed or self.deck.offline("boroda"):
            log("Муся: Бороды нет в эфире — рассказ не флаговать")
            return True           # молчим, но рассказ остаётся «не рассказанным»
        arcs = _arcs(self.world)
        if not arcs.get("musya_told"):
            pool = reaction_pool("story", "musya")
            used = arcs.setdefault("musya_used", [])
            avail = [i for i in range(len(pool)) if i not in used]
            if not avail:                      # исчерпаны — новый круг ротации
                used.clear()
                avail = list(range(len(pool)))
            i = random.choice(avail)
            used.append(i)
            arcs["musya_told"] = True
            _arcs_save(self.world)
            log(f"ответ: Борода рассказывает про Мусю (вариант {i + 1})")
            if _pool_say("story", "musya", idx=i):
                self.deck.on_air.add("boroda")
                self.on_air = True
            return True
        more = reaction_pool("story", "musya_more")
        n = int(arcs.get("musya_more_n", 0))
        if n >= len(more):
            return False           # добивки кончились — обычный ответ пулами
        arcs["musya_more_n"] = n + 1
        _arcs_save(self.world)
        log(f"ответ: Борода про Мусю — добивка {n + 1}")
        if _pool_say("story", "musya_more", idx=n):
            self.deck.on_air.add("boroda")
            self.on_air = True
        return True

    def _news_heard(self, actor):
        """Новость актёра прозвучала (ответ на «какие новости») — день для news_followup (drafts §3)."""
        w = self.world
        if not w or w.game_min is None:   # 25.11: день для news_followup не фиксируем, пока время неизвестно
            return
        arcs = _arcs(w)
        arcs.setdefault("news_day", {})[actor] = int(w.game_min // 1440)
        _arcs_save(w)

    def rollcall(self):
        """"Кто в эфире?" - everybody in range answers with his handle, one after another; whoever answered
        stays quiet on the same question for 2-3 minutes."""
        now = time.monotonic()
        t0 = now                                       # льготное окно: PTT в первые секунды не рвёт перекличку
        here = list(self.deck.allowed) if self.deck.allowed is not None else list(self.deck.on_air)
        random.shuffle(here)
        done, cut = 0, None
        for a in here:
            if self.rollcalled.get(a, 0) > now or self.deck.offline(a):
                continue
            # 28.11 (экзамен-800 v3): пул intent/who («Я тут, в хвосте твоём») дополняет перекличку —
            # чередуем с world/rollcall, старое поведение (greet-фолбэк) не ломается
            pick = (line_of("intent", "who", a) if random.random() < 0.5 else None) \
                or line_of("world", "rollcall", a) or line_of("intent", "who", a) \
                or line_of("player", "greet", a)
            if not pick:
                continue
            if done and not PLAYER.idle(random.uniform(0.6, 1.5)):
                break
            r = PLAYER.file(pick[1], a)
            if r == "ptt" and time.monotonic() - t0 < ROLLCALL_GRACE_S:
                # льготные секунды после «кто в эфире?» (решение 14.11): нажатие НЕ рвёт перекличку —
                # ждём отпускания, реплика игрока стоит в ptt.presses и будет обработана main loop'ом
                # сразу после окончания переклички. Отвечающий оборван на полуслове — повторим его реплику.
                log(f"перекличка: тангента в льготные {ROLLCALL_GRACE_S:.0f} с — не прерываю, "
                    f"твою реплику обработаю после")
                if not self._ptt_grace_wait():         # игра ушла в паузу — как обычный обрыв
                    cut = "paused"
                    break
                continue
            if r != "ok":
                cut = r
                break
            self.rollcalled[a] = time.monotonic() + random.uniform(120, 180)
            self.deck.on_air.add(a)
            bond_add(a, 1, "перекличка")
            done += 1
        if cut in ("ptt", "paused"):
            # 07.11 Kirill's log said «никого в зоне», but he had just keyed up again over the first answer
            log(f"перекличка прервана ({'ты нажал тангенту' if cut == 'ptt' else 'пауза'}), ответили {done}")
            return
        if not done:
            # 2026-11-06, Kirill: «Кто в эфире?» is how he says hello — 15 times in a row into dead air.
            # Somebody near who already answered says a short «тут я»; nobody near -> the channel just hisses.
            near = [a for a in here if not self.deck.offline(a)]
            random.shuffle(near)
            for a in near:
                pick = line_of("intent", "radio_check", a)
                if not pick:
                    continue
                r = PLAYER.file(pick[1], a)
                if r in ("ptt", "paused"):
                    # 03.12 (разбор стрима #22): обрыв фолбэка тангентой/паузой — это НЕ «ответили 0»:
                    # без kerchunk и без строки «никого в зоне» (как обрыв основного цикла выше)
                    log(f"перекличка прервана ({'ты нажал тангенту' if r == 'ptt' else 'пауза'}), ответили {done}")
                    return
                if r == "ok":
                    self.rollcalled[a] = time.monotonic() + random.uniform(120, 180)
                    self.deck.on_air.add(a)
                    self.on_air = True
                    log(f"перекличка: все уже отвечали — {a} коротко: тут я")
                    return
            fx = snd_glob(FX, "kerchunk_*.wav")
            if fx:
                PLAYER.file(random.choice(fx))
        log(f"перекличка: ответили {done}" + ("" if done else " (никого в зоне — в эфире только шипение)"))
        if not done and self.deck.allowed is not None and not self.deck.allowed:
            hint("nobody", "Рядом сейчас никого нет, поэтому никто не ответил. Водители-персонажи появятся по дороге.")
        if done:
            self.on_air = True

    def _ptt_grace_wait(self):
        """Ожидание отпускания тангенты внутри льготного окна переклички. False — игра встала (пауза):
        дальше rollcall обрывается как раньше."""
        while PLAYER.ptt and PLAYER.ptt.down:
            PLAYER.ptt.poll()
            time.sleep(0.02)
            if PLAYER.game and PLAYER.game.state(PLAYER.cfg["require_engine_on"]) != "driving":
                return False
        return True

    def repeat(self, who):
        """"Повтори": the one you named (else whoever spoke last) says his last line again, word for word.
        The same line is repeated twice at most; the third "повтори" gets silence. Out of range = silence."""
        a = who or PLAYER.last_said
        if not a or a not in PLAYER.said:
            # 28.11 (экзамен-800 v3): пул intent/repeat («не расслышал, повтори») — вместо тишины
            # водитель сам просит повторить. Пула ещё нет в озвучке — прежняя тишина.
            pool = reaction_pool("intent", "repeat")
            if self.deck.allowed is not None:
                pool = [x for x in pool if x[0] in self.deck.allowed]
            pool = [x for x in pool if not self.deck.offline(x[0])]
            if pool:
                actor, wav = random.choice(fresh_first(pool))
                heard(wav)
                log(f"повтори: нечего повторять — {actor} просит повторить сам")
                if PLAYER.file(wav, actor) == "ok":
                    self.deck.on_air.add(actor)
                    self.on_air = True
            else:
                log(f"повтори: {'у ' + a + ' ' if a else ''}нечего повторять")
            return
        if self.deck.offline(a) or (self.deck.allowed is not None
                                    and a not in (self.deck.allowed | self.deck.allowed_far)):
            log(f"повтори: {a} уже вне связи — тишина")
            return
        wav, n = PLAYER.said[a]
        if "hooks" in Path(wav).parts:
            # 29.11 (экзамен-800 v4): последняя реплика актёра — зацепка (reactions/hooks/<actor>).
            # Повтор её же звучал бы как ВТОРАЯ зацепка за сессию (нарушение правила 5 стенда) —
            # «повтори» сразу после зацепки честно молчит, как и третий подряд повтор
            log(f"повтори: последнее у {a} — зацепка, не повторяем")
            return
        done = self.repeats.get(n, 0)
        if done >= self.REPEAT_MAX:
            log(f"повтори: {a} уже повторял {done} раза — молчит")
            return
        cur = {m for _, m in PLAYER.said.values()}
        self.repeats = {k: v for k, v in self.repeats.items() if k in cur}   # lines nobody can repeat now
        self.repeats[n] = done + 1
        log(f"повтори: {a} повторяет ({done + 1}-й раз) {Path(wav).name}")
        if PLAYER.file(wav, a, replay=True) == "ok":
            self.deck.on_air.add(a)
            self.on_air = True

    def _live(self, kind, who, prefer):
        """«Где ты?» / «сколько ещё ехать?» / «встретимся?» — the answer is chosen by the game: his real distance,
        what is left of his route, your friendship (2026-11-06). True if somebody answered."""
        w = getattr(self, "world", None)
        here = ([a for a in self.deck.allowed if not self.deck.offline(a)] if self.deck.allowed is not None
                else list(self.deck.on_air))
        far = [a for a in (self.deck.allowed_far or ()) if not self.deck.offline(a)]
        if who:
            order = [who] if who in here or who in far else []
        else:
            order = ([prefer] if prefer in here else []) + random.sample(here, len(here))
        for a in order:
            if kind == "dist":
                dd = w.distance(a) if w else None
                v = "dist_near" if dd is not None and dd < 0.6 else "dist_far"
            elif kind == "eta":
                km = w.remaining_km(a) if w else None
                v = "eta_soon" if km is not None and km < 30 else "eta_long"
            else:
                v = "meet_yes" if BONDS and BONDS.level(a) >= 2 else "meet_no"
            pick = line_of("intent", v, a)
            if not pick:
                continue
            log(f"ответ: {kind} -> {v} ({a})")
            if PLAYER.file(pick[1], a) == "ok":
                self.deck.on_air.add(a)
                self.on_air = True
                bond_add(a, 2 if who == a else 1, kind)
                if v == "meet_yes":
                    mood_nudge(a, 1, "позвали встретиться")
            return True
        return False

    def _name_call_answer(self, who):
        """Обращение по имени-отчеству/фамилии (1.34, тексты drafts_names на одобрении):
        lv2+ (после самопредставления) → тёплый names_address; lv1 → 50/50 «выстрел вдогонку»
        (тёплый или names_suspicious); lv0 → всегда suspicious «откуда знаешь?». Пустые пулы —
        молчаливый fallback (dunno), эфир не ломается. Не чаще 1 раза за встречу. True = обработано."""
        if not who or not BONDS:
            return bool(who)          # без дружбы имена не работают — обычный ответ
        if who in NAME_CALL_DONE:
            return False
        NAME_CALL_DONE.add(who)
        ok_here = who in (self.deck.allowed or ()) and not self.deck.offline(who)
        ok_far = who in (self.deck.allowed_far or ()) and not self.deck.offline(who)
        if not ok_here and not ok_far:
            log(f"имя-отчество: {who} вне зоны рации — молчит")
            return True
        lv = BONDS.level(who)
        warm = None
        if lv >= 2 and BONDS.introduced(who):
            warm = reaction_pool("bond", f"names_address__{who}")
        elif lv == 1 and BONDS.introduced(who):
            warm = (reaction_pool("bond", f"names_address__{who}") if random.random() < 0.5
                    else None)
        pool = warm or reaction_pool("bond", "names_suspicious")
        kind_txt = "тёпло" if warm else "настороженно"
        if not pool:
            # тексты ещё не одобрены/не озвучены — безопасный fallback, как на незнакомый вопрос
            pick = line_of("player", "dunno", who) or self.deck.choose(
                [x for x in reaction_pool("player", "ack") if x[0] == who])
            if pick:
                log(f"имя-отчество {who}: пул пуст (тексты на одобрении) — fallback ({kind_txt})")
                PLAYER.file(pick[1], pick[0])
                self.deck.on_air.add(pick[0])
                self.on_air = True
            return True
        pick = self.deck.choose([x for x in pool if x[0] == who] or pool, prefer=who)
        if not pick:
            return True
        log(f"имя-отчество {who} — {kind_txt} (lv{lv})")
        if PLAYER.file(pick[1], pick[0]) == "ok":
            self.deck.on_air.add(pick[0])
            self.on_air = True
            if warm:
                bond_add(who, 1, "имя")           # вежливое обращение; повтор темы за день — 0
        return True

    def _knows_answer(self, who, prefer):
        """«ты знаешь <X>?» — отвечает по графу canon_relations (1.33): Л/Э → реплика про знакомого,
        «—» или цель неясна → честное «не знаю такого». Кто отвечает: названный, иначе кто в зоне."""
        target = getattr(self, "knows_target", None)
        here = [a for a in (self.deck.allowed or ()) if not self.deck.offline(a)]
        far = [a for a in (self.deck.allowed_far or ()) if not self.deck.offline(a)]
        order = ([who] if who in here or who in far else []) + \
                ([prefer] if prefer in here else []) + random.sample(here, len(here))
        rel = relations()
        for a in order:
            edge = (rel.get(a, {}) or {}).get(target) if target else None
            pool = (reaction_pool("knows", f"{a}__{target}") if edge
                    else reaction_pool("knows", f"{a}__knows_none"))
            if edge and not pool:
                pool = reaction_pool("knows", f"{a}__knows_none")   # реплики под пару ещё нет — честное «не знаю»
            if not pool:
                continue
            pick = self.deck.choose(pool, prefer=a)
            if not pick:
                continue
            actor, wav = pick
            what = "лично" if edge == "Л" else ("заочно" if edge == "Э" else "не знакомы")
            log(f"ответ: knows {target or '?'} ({actor}: {what})")
            if PLAYER.file(wav, actor) == "ok":
                self.deck.on_air.add(actor)
                self.on_air = True
                bond_add(actor, 2 if who == actor else 1, "knows")
            return
        log(f"на knows/{target} ответить некому")

    def _hush_answer(self, who, prefer):
        """«помолчим» — один из тех, кто рядом, коротко отвечает, и общая болтовня стихает на HUSH_S секунд.
        Свои реплики — reactions/intent/hush; пока их нет (тексты на одобрении) — обычное «принял».
        В тишине звучат только ответы на реплики игрока и доклады бухгалтерии (11.11, решение пользователя)."""
        here = [a for a in (self.deck.allowed or ()) if not self.deck.offline(a)]
        pool = [x for x in reaction_pool("intent", "hush") if x[0] in here] or                [x for x in reaction_pool("player", "ack") if x[0] in here]
        if BONDS and pool and not who:                   # отвечает тот, кто ближе по дружбе: он и поймёт
            best = max(BONDS.level(x[0]) for x in pool)
            pool = [x for x in pool if BONDS.level(x[0]) == best]
        pick = self.deck.choose([x for x in pool if x[0] == who] or pool, prefer=who or prefer) if pool else None
        HUSH_UNTIL[0] = time.monotonic() + random.uniform(*HUSH_S)
        HUSH_BACK[0] = (frozenset(here), time.monotonic())     # 1.2: кто возвращается первым после тишины
        log(f"ответ: hush -> тишина на {int(HUSH_UNTIL[0] - time.monotonic())} с"
            f" ({pick[0] if pick else 'ответить некому'})")
        if pick and PLAYER.file(pick[1], pick[0]) == "ok":
            self.deck.on_air.add(pick[0])
            self.on_air = True

    def _music_down_answer(self, who, prefer, up=False):
        """26.11 (стрим #16, 21:38): «Петровна, убавь музыку» — cab_bed приглушает магнитолу
        адресата (duck на 15 минут или до «вруби обратно»), актёр подтверждает голосом.
        Свой пул reactions/intent/music_down пока не озвучен (черновики phrases/drafts_music_down_*
        на одобрении) — фолбэк на player/ack, тишины в ответ на просьбу нет.
        Без cab_bed_pilot duck — тихий no-op: подтверждение звучит, эфир не роняем."""
        here = [a for a in (self.deck.allowed or ()) if not self.deck.offline(a)]
        if who and who not in here and self.deck.allowed is not None:
            log(f"{who} не в зоне — {'врубить' if up else 'убавить'} музыку некому")
            return
        try:
            import cab_bed
            target = who or cab_bed.owner()          # без имени — у кого магнитола сейчас слышна
            cab_bed.unduck(target) if up else cab_bed.duck(target)
        except Exception as e:
            log(f"cab_bed duck не вышел: {e!r}")
        pool = [x for x in reaction_pool("intent", "music_down" if not up else "music_up") if x[0] in here] \
            or [x for x in reaction_pool("player", "ack") if x[0] in here]
        pick = self.deck.choose([x for x in pool if x[0] == who] or pool, prefer=who or prefer) if pool else None
        log(f"ответ: музыку {'врубил обратно' if up else 'убавил'} ({pick[0] if pick else 'молча'})")
        if pick and PLAYER.file(pick[1], pick[0]) == "ok":
            self.deck.on_air.add(pick[0])
            self.on_air = True

    def _care_answer(self, text):
        """Ответ на «ты как, не спишь?» (3.1): любой честный ответ +2 дружбы; «устал» — спросивший
        десять минут остаётся рядом (вес в болтовне выше). Реплика не про сон — False, обычный разбор."""
        a = CARE_WIN[1]
        t = (text or "").lower()
        tired = any(w in t for w in ("устал", "засыпаю", "тяжело", "не сплю", "хочу спать", "выдохся", "нет сил"))
        ok = not tired and any(w in t for w in ("норм", "держусь", "бодрый", "всё ок", "все ок",
                                                "отлично", "хорошо", "справляюсь"))
        if not (tired or ok):
            return False
        kind = "tired" if tired else "ok"
        CARE_WIN[0] = 0.0
        log(f"ответ: «не спишь?» -> {kind} ({a})")
        pick = line_of("care", kind, a)
        if pick and PLAYER.file(pick[1], a) == "ok":
            self.deck.on_air.add(a)
            self.on_air = True
        bond_add(a, 2, f"честный ответ ({kind})")
        if tired:
            CARE_STAY[a] = time.monotonic() + 600
        return True

    def _errand_deliver(self, who, kind):
        """«передай» (2.1): адресат в зоне, игрок здоровается с ним или просит передать ->
        ответ адресата, обоим +2 дружбы, поручение закрыто."""
        e = QUEST_ST.get("errand")
        if not e or GUEST_QUIET[0]:
            return False                     # гость/чат личное поручение игрока не закрывает
        to = e["to"]
        if self.deck.allowed is not None and to not in self.deck.allowed:
            return False
        if self.deck.offline(to):
            return False
        t = (getattr(self, "said_text", "") or "").lower()
        passed = bool(re.search(r"переда(й|вай|л|ли|ют)|привет от|просил передать|тебе передают", t))
        if not (who == to and kind in ("greet", "ack") or passed):
            return False
        pool = reaction_pool("errand", f"reply__{e['from']}__{to}")
        pick = self.deck.choose(pool, prefer=to)
        log(f"ответ: поручение доставлено ({e['from']} -> {to})")
        if pick and PLAYER.file(pick[1], pick[0]) == "ok":
            self.deck.on_air.add(pick[0])
            self.on_air = True
        bond_add(to, 2, "передал слово")
        bond_add(e["from"], 2, "передали его слово")
        mood_nudge(to, 1, "передали слово")
        del QUEST_ST["errand"]
        quest_st_save()
        return True

    def _calm_down_answer(self, who, prefer):
        """«успокойся» — да/нет по внутреннему настроению; «да» успокаивает по-настоящему:
        настроение вверх и 10–15 минут тише (инцидент: Витёк соглашался и сразу снова бешеный)."""
        here = [a for a in (self.deck.allowed or ()) if not self.deck.offline(a)]
        far = [a for a in (self.deck.allowed_far or ()) if not self.deck.offline(a)]
        order = ([who] if who in here or who in far else []) + \
                ([prefer] if prefer in here else []) + random.sample(here, len(here)) if here else []
        for a in order:
            mood = BONDS.mood(a) if BONDS else "calm"
            p_no = {"grumpy": 0.45, "tired": 0.1, "calm": 0.15, "cheerful": 0.05}.get(mood, 0.2)
            say_yes = random.random() >= p_no
            pool = reaction_pool("calm_down", "yes" if say_yes else "no")
            pick = self.deck.choose([x for x in pool if x[0] == a] or pool, prefer=a)
            if not pick:
                continue
            actor, wav = pick
            log(f"ответ: calm_down -> {'да' if say_yes else 'нет'} ({actor}, настроение {mood})")
            if PLAYER.file(wav, actor) == "ok":
                self.deck.on_air.add(actor)
                self.on_air = True
                if say_yes:
                    mood_nudge(actor, 2, "успокоился")
                    QUIET_UNTIL[actor] = time.monotonic() + random.uniform(600, 900)
                    bond_add(actor, 1, "успокоился")
            return
        log("на «успокойся» ответить некому")

    def _sorry_answer(self, who, prefer):
        """Извинение маршрутизируется тому, кто обиделся в последние 10 минут (инцидент 09.11:
        извинение ушло Бороде, а обиделся Профессор). Снимает обиду, возвращает в эфир."""
        now = time.monotonic()
        offended = [a for a, t in LAST_OFFENDED.items() if now - t < 600]
        order = ([who] if who in offended else []) + [a for a in offended if a != who]
        if not order:
            order = ([who] if who else []) + ([prefer] if prefer else [])
        for a in order:
            pool = reaction_pool("intent", "sorry") or reaction_pool("player", "ack")
            # 15.11 (стенд, сценарий «обида->извинение»): обиженный в off_until -> offline -> choose его
            # отфильтровывал, извинение НИКОГДА не доходило. Он молчит в эфире, но извинение слышит.
            if a in LAST_OFFENDED:
                self.deck.grace = a
            try:
                pick = self.deck.choose([x for x in pool if x[0] == a] or pool, prefer=a)
            finally:
                self.deck.grace = None
            if not pick:
                continue
            actor, wav = pick
            log(f"ответ: извинение -> {actor}")
            if PLAYER.file(wav, actor) == "ok":
                self.deck.on_air.add(actor)
                self.on_air = True
                if actor in LAST_OFFENDED:
                    self.deck.off_until[actor] = 0.0        # обида снята, возвращается в эфир
                    bond_add(actor, 5, "извинение")
                    del LAST_OFFENDED[actor]
            return
        log("извинение: ответить некому")

    def all_answer(self, who, kind):
        """A secret (tainik.py): everybody in range answers, one after another (2026-11-06)."""
        here = ([a for a in self.deck.allowed if not self.deck.offline(a)] if self.deck.allowed is not None
                else list(self.deck.on_air))
        random.shuffle(here)
        if who in here:
            here.remove(who)
            here.insert(0, who)
        done = 0
        for a in here:
            pick = line_of("intent", kind, a)
            if not pick:
                continue
            if done and not PLAYER.idle(random.uniform(0.6, 1.4)):
                break
            if PLAYER.file(pick[1], a) != "ok":
                break
            self.deck.on_air.add(a)
            bond_add(a, 2, "секрет")
            mood_nudge(a, 1, "секрет")
            done += 1
        log(f"секрет: ответили {done}")
        if done:
            self.on_air = True

    def foreign_reply(self, lang, warm=False):
        """The passing foreigner answers you in his language. Обычно — отбивка-непонимание
        (reactions/foreign_reply/<lang>); warm=True — игрок ответил на его языке: тёплый пул
        reactions/foreign_warm/<lang> (20.11); если его ещё не озвучили — честная старая отбивка."""
        pool = reaction_pool("foreign_warm", lang) if warm else []
        if warm and not pool:
            log(f"иностранец ({lang}): тёплый ответ ещё не озвучен — обычная отбивка")
        if not pool:
            pool = reaction_pool("foreign_reply", lang)
        if not pool:
            log(f"иностранцу ({lang}) ответить нечем — реплики не озвучены")
            return
        actor, wav = random.choice(fresh_first(pool))
        heard(wav)
        try:
            x, sr = sf.read(wav, dtype="float32")
            tmp = _tmp_wav("_foreign.wav")       # 29.11 (аудит A.11): %TEMP%\kanal15, не ROOT
            # 28.11 вечер (решение Шефа по разбору стрима #19): проезжих слышно ещё лучше —
            # дистанция degrade сужена до 0.25–0.5 (голос громче, помех и выпадений меньше)
            sf.write(tmp, degrade(x, sr, random.uniform(0.25, 0.5)), sr)
        except Exception as e:
            log(f"иностранец не ответил: {e!r}")
            return
        log(f"ответ: проезжий иностранец ({lang}) — не понял, но хорошей дороги")
        if OVERLAY:
            OVERLAY.said(_rel(wav), actor, len(x) / sr if sr else None)   # subtitle = Russian translation ("ru" in the phrases)
        PLAYER.file(tmp)
        FOREIGN_LAST[1] = time.monotonic()      # one more word to him is still his...
        FOREIGN_LAST[2] += 1                    # ...but after FOREIGN_MAX_REPLIES he is gone
        if FOREIGN_LAST[2] >= FOREIGN_MAX_REPLIES:
            log(f"проезжий иностранец ({lang}) уехал дальше")

    def answer(self):
        import intents
        _, group, kind, prefer, who = self.pending
        self.pending = None
        if (kind == "swear" and group == "player") or (kind in ("rude", "mock") and getattr(self, "reply_attached", False)):
            # 22.11 (решение Дмитрия, экзамен-2 «Мат/дружба»): брань/мат БЕЗ распознанного адресата —
            # это крик в эфир, не персональное оскорбление: дружбу не трогаем, ответа нет, тихий игнор.
            # Адресная брань (позывной в тексте, reply_attached=False) и flare-перепалки не меняются.
            log("брань без адресата — тихий игнор (решение 22.11)")
            return
        self.last_answer_t = time.monotonic()   # 24.11: pending сработал — ответ реально идёт в эфир
        multi, self.multi = self.multi, False     # отбивку играем один раз и только вместе с реальным ответом
        if group == "foreign_reply":
            warm = getattr(self, "pending_warm", False)
            self.pending_warm = False
            return self.foreign_reply(kind, warm=warm)
        if group == "viewer":
            # 02.12 (stream_chat_reply_pilot): озвученный пул reactions.viewer — ответ зрителю
            # чата (reply), подкол стримера (roast_driver), четвёртая стена (fourth_wall),
            # 04.12: отбивка на подкол самого водителя (troll — по теме вопроса, _troll_pick).
            # Чистая ветка: bond_add/mood_nudge/_maybe_cross/_maybe_hook НЕ выполняются (return).
            if who != "buh" and (self.deck.allowed is None or who not in self.deck.allowed
                                 or self.deck.offline(who)):
                return
            if who == "buh":
                pool = [x for x in reaction_pool("viewer", kind) if x[0] == "buh"]
                if not pool:
                    return
                pick = random.choice(fresh_first(pool))
                if PLAYER.file(pick[1], "buh") == "ok":
                    heard(pick[1])
                    log(f"ответ: viewer/{kind} (buh)")
                return
            if kind == "troll":
                # 04.12: тема подкола — из текста зрителя (кладёт stream_chat_reply_pilot);
                # прочитали и сразу обнулили, чтобы не уехало в следующий ответ
                vtxt = getattr(self, "viewer_text", None)
                self.viewer_text = None
                pick = _troll_pick(who, vtxt)
            else:
                pick = line_of("viewer", kind, who)
            if pick is None:
                return
            if PLAYER.file(pick[1], who) == "ok":
                self.deck.on_air.add(who)
                self.on_air = True
                log(f"ответ: viewer/{kind} ({who})")
            return
        if group == "intent" and kind in SECRET_KINDS:
            if kind == "stream":
                # 17.11: старая пасхалка «stream» слита с режимом стрима. Пилот вкл (сюда обычно не
                # доходит — интент ремапится раньше) — включение режима; выкл — «не понял», как чужая тема.
                if (PLAYER.cfg or {}).get("stream_mode_pilot"):
                    return self._stream_toggle(True, who)
                group, kind = "player", "dunno"
            else:
                return self.all_answer(who, kind)
        if group == "intent" and kind in ("dist", "horn") and horn_scene(self, who, direct=(kind == "horn")):
            return                                       # «мигни — бибикну»
        if group == "intent" and kind in ("stream_on", "stream_off"):
            if (PLAYER.cfg or {}).get("stream_mode_pilot"):
                return self._stream_toggle(kind == "stream_on", who)
            group, kind = "player", "dunno"   # пилот выключен — честное «не понял», как чужая тема
        if group == "intent" and kind == "horn":
            kind = "dist"                                # некому гудеть в пороге — честный ответ про дистанцию
        if group == "intent" and kind in ("dist", "eta", "meet"):
            if self._live(kind, who, prefer):
                return
            group, kind = "player", "dunno"
        if kind == "who":
            return self.rollcall()
        if kind == "repeat":
            return self.repeat(who)
        if who == "buh":
            # 29.11 (экзамен-800 v4): бухгалтерия — на офисной связи, вне зоны рации и BONDS:
            # отвечает сама, минуя фильтр зоны deck.allowed/offline/BONDS/who_asks (см. _decide:
            # who == "buh" не уходит в about/player/absent). Дружбу не копим, в эфир не вступает
            pool = [x for x in reaction_pool(group, kind) if x[0] == "buh"]
            if not pool:
                # своей реплики нет: greet — из player/greet, остальное — честное «не подскажу» из player/dunno
                pool = ([x for x in reaction_pool("player", "greet") if x[0] == "buh"] if kind == "greet"
                        else [x for x in reaction_pool("player", "dunno") if x[0] == "buh"])
            if pool:
                actor, wav = random.choice(fresh_first(pool))
                heard(wav)
                log(f"ответ: бухгалтерия ({group}/{kind})")
                PLAYER.file(wav, "buh")
                self.on_air = True
            else:
                log(f"бухгалтерии ответить нечем ({group}/{kind} не озвучены)")
            return
        if group == "intent" and kind == "truck":
            here = self.deck.allowed if self.deck.allowed is not None else None
            pool = [x for x in reaction_pool("intent", "truck") if here is None or x[0] in here]
            if who:
                pool = [x for x in pool if x[0] == who]   # asked by name: only he answers (or nobody)
            if not pool:
                log(f"про машину ответить некому{' (' + who + ' ещё не умеет)' if who else ''}")
                return
            actor, wav = random.choice(fresh_first(pool))
            heard(wav)
            log(f"ответ: про машину ({actor})")
            if PLAYER.file(wav, actor) == "ok":
                bond_add(actor, 2 if who == actor else 1, "про машину")
                self.deck.on_air.add(actor)
                self.on_air = True
            return
        if group == "intent" and kind == "where" and self._lane_answer(who, prefer):
            return
        if group == "intent" and kind == "musya":
            return self._musya_answer(who)
        if group == "intent" and kind == "flare":
            # 22.11 (драфт §7.7): игрок может душить эфир руганью про третьих лиц — эфир отвечает
            # подколом раз и тема схлопывается; чаще 1 раза в 10 мин не разводим
            if time.monotonic() - FLARE_COOL[0] < float((PLAYER.cfg or {}).get("flare_cooldown_s", 600.0)):
                log("flare: меньше 10 минут с прошлой перепалки — эфир не разводит")
                return True
            FLARE_COOL[0] = time.monotonic()
        if group == "intent" and kind == "police":
            # 22.11 (стрим #13): «полиция впереди» без маркера вопроса — ПРЕДУПРЕЖДЕНИЕ, не вопрос:
            # эфир подтверждает приём, метка встаёт на народную карту. Маркер вопроса у police — «?»:
            # вопросные слова без «?» вопросом не считаем, иначе честное предупреждение
            # «Полиция там, где я еду» получало противоречащий police_no (эпохи корпуса 22.11)
            # 16.12 (стрим #27): бытовые «камеры» («не будешь беспокоиться за камеры», «веб-камера») —
            # не предупреждение о полиции: метку на народную карту не ставим, эфир просто подтверждает приём
            if _police_bytovoe(self.heard_text or ""):
                log("народная карта: «камеры» в бытовом контексте — метку не ставим")
                group, kind = "player", "ack"
            elif "?" not in (self.heard_text or ""):
                # 01.12 (стрим #21, 21:11:18): «Дорога ровная, а полосатых не видел» — ОТРИЦАНИЕ наличия
                # полиции, не предупреждение: метку на народную карту не ставим, эфир просто подтверждает
                # приём (player/ack). Многословные формы («не видел», «без полици») — стемами от границы
                # слова (покрывают видела/ментов/полосатых); короткие («нет», «чисто») — только целым словом,
                # иначе «неторопливо»/«чистоплюй» дали бы ложное отрицание. «Не гони, там полиция» отрицанием
                # не считаем — предупреждение по-прежнему уходит на карту
                _police_no = re.search(
                    r"(^| )(не видел|не встречал|не заметил|не стоя|не было)"
                    r"|(^| )(нет|нету|никого|чисто|пусто)( |$)"
                    r"|(^| )(без полици|без мент|без гаи|без полосат|без дпс|без камер)",
                    intents.norm(self.heard_text or ""))
                if _police_no:
                    log("народная карта: полиции нет (отрицание) — метку не ставим")
                    group, kind = "player", "ack"
                else:
                    return self._police_ack(who, prefer)
        if group == "intent" and kind == "police" and re.search(
                r"было у тебя|в германи|в испани|в итали|во франци|в польш|в швейцар|в австри|в чехи"
                r"|за превыш|за перегруз|на месте|сколько штраф|по закону|правила",
                (self.heard_text or "").lower()):
            # 29.11 (экзамен-800 v4): общий вопрос о правилах/странах/прошлом опыте — не «что впереди»:
            # честный _honest здесь не катит, отвечает пул reactions/intent/police_rules
            kind = "police_rules"
        if group == "intent" and kind in ("police", "weather", "road"):
            heard_l = (self.heard_text or "").lower()
            general_weather = kind == "weather" and re.search(
                r"зимой|зимн|снег|мороз|гололед|гололёд|град|туман|ураган|шторм|ветер|ветр|ливень"
                r"|рассвет|ночь|ночн|альп|скандинав|норвег|швейцар|люблян|нант|обычно|бывает|переносишь|любишь",
                heard_l)
            ahead_now = kind != "road" or re.search(r"впереди|сейчас|там |сегодня|чисто|открыт|перекрыт", heard_l)
            if general_weather or not ahead_now:
                # 29.11 (экзамен-800 v4): речь про стихию/сезон/регион вообще (weather) или не про
                # обстановку прямо впереди сейчас (road) — _honest «сейчас по делу» не вызываем:
                # ниже отработает обычный пул reactions/intent/<kind>
                pass
            else:
                pick = self._honest(kind, who)
                if pick:
                    actor, wav = pick
                    log(f"ответ: {kind} по делу ({actor})")
                    if PLAYER.file(wav, actor) == "ok":
                        bond_add(actor, 2 if who == actor else 1, kind)
                        self.deck.on_air.add(actor)
                        self.on_air = True
                        self._maybe_cross(actor, group)
                    return
        # 1.33 (Игорь): перебил в эфире — если реплик interrupt нет, отвечают обычным «принял», а не тишиной
        if kind == "interrupt" and not reaction_pool("player", "interrupt"):
            kind = "ack"
        if group == "intent" and kind == "knows":
            return self._knows_answer(who, prefer)
        if group == "intent" and kind == "name_call":
            if self._name_call_answer(who):
                return
            kind = "ack"      # уже звали за эту встречу — обычная короткая отбивка, не тишина
        if group == "intent" and kind == "calm_down":
            return self._calm_down_answer(who, prefer)
        if group == "intent" and kind == "hush":
            return self._hush_answer(who, prefer)
        if group == "intent" and kind in ("music_down", "music_up"):
            return self._music_down_answer(who, prefer, up=(kind == "music_up"))
        if group == "intent" and kind == "sorry":
            return self._sorry_answer(who, prefer)
        if self._errand_deliver(who, kind):          # «передай»: встреча с адресатом закрывает поручение
            return
        if group == "intent" and kind in ("police", "road") and reaction_pool("intent", kind + "_unknown"):
            kind += "_unknown"       # nobody near could have seen it: an honest «не видел, я в ту же сторону»
        if not who and kind != "interrupt" and random.random() > 0.6:
            prefer = None                # not always the same person answering
        evaded = False               # ответ ушёл в уклончивую (bond/evade) — зацепку следом не запускать (ревью 15.11)
        pool = reaction_pool(group, kind)
        if group == "intent" and kind == "bus":
            # 23.11 (автобусный DLC): «как тебе мой автобус» — свой пул reactions/bus/ask_reply;
            # пока его нет — обычный пустой пул и честное «не знаю», поведение фуры не меняется
            bp = reaction_pool("bus", "ask_reply")
            if bp:
                pool = bp
        if kind == "swear" and not pool:
            # своих реплик на мат без адресата пока нет — добродушное «принял» (ревью Клода 15.11)
            pool = reaction_pool("player", "ack")
        question = group == "intent" and kind not in ("thanks", "bye", "praise", "rude", "mock", "bot", "support",
                                                      "ten_name") and kind not in SECRET_KINDS
        # ten_name (15.11): тёплый отказ на паспортное имя Тени важнее холодного старта «а ты кто?»
        if group == "intent" and kind in PERSONAL_KINDS and BONDS and who:
            # личная тема по имени: у адресата есть реплика, но дружбы не хватает (lv) -> он отвечает
            # своей уклончивой (reactions/bond/evade, размечены lv0–1), а не общим «не знаю»
            own = [x for x in pool if x[0] == who]
            if own and not any(BONDS.lv_ok(who, _rel(f)) for _, f in own):
                ev = [x for x in reaction_pool("bond", "evade") if x[0] == who]
                if ev:
                    log(f"  {who}: дружбы мало для личного — отвечает уклончиво")
                    pool = ev
                    evaded = True
        # 1.33 холодный старт: незнакомец (lv0) на первой встрече отвечает на вопрос встречным
        # вопросом «а ты кто?» — вместо готового ответа
        if question and BONDS and who and random.random() < 0.5:
            w = getattr(self, "world", None)
            met_n = (w.met.get(who, {}) if w else {}).get("count", 0)
            if BONDS.level(who) == 0 and not met_n and reaction_pool("who_asks", who):
                pick = self.deck.choose(reaction_pool("who_asks", who))
                if pick:
                    log(f"  {who}: незнакомец — спрашивает, кто спрашивает")
                    if PLAYER.file(pick[1], pick[0]) == "ok":
                        self.deck.on_air.add(pick[0])
                        self.on_air = True
                    return
        # 1.33 слышимое настроение: «как дела» иногда честно отражает реальное настроение
        if group == "intent" and kind == "how_are_you" and BONDS and random.random() < 0.35:
            # 15.11 (пакет стенда): пул без фильтра зоны — маркер настроения мог ответить водитель
            # за сотни км (mihalych из far на «Вер, как дела?») и обиженный (off_until). Теперь только
            # ближние и не обиженные; при адресате — только он сам.
            acts = [a for a, _ in pool if not self.deck.offline(a) and a not in self.deck.off
                    and (self.deck.allowed is None or a in self.deck.allowed)]
            if acts and (not who or who in acts):
                a = who if who in acts else (prefer if prefer in acts else random.choice(acts))
                mk = line_of("mood_mark", BONDS.mood(a), a)
                if mk:
                    log(f"ответ: как дела — честно, настроение {BONDS.mood(a)} ({a})")
                    if PLAYER.file(mk[1], a) == "ok":
                        self.deck.on_air.add(a)
                        self.on_air = True
                        bond_add(a, 1, "how_are_you")
                        return
        if who and who not in {a for a, _ in pool}:
            # called by name but he has no line on this topic: "не знаю, не слышал" (a question),
            # "принял" / hello otherwise; whatever he has
            # never "принял" to a question (user 2026-11-04: Ласточка answered «Поняла тебя» to «как дела?»)
            if kind == "greet":
                alts = ["greet"]
            elif question or kind == "dunno":
                alts = ["dunno", "not_heard"] + (["greet"] if kind == "how_are_you" else [])
            else:
                alts = ["ack"]
            for alt_kind in alts:
                alt = [x for x in reaction_pool("player", alt_kind) if x[0] == who]
                if alt and not self.deck.offline(who):
                    pool = alt
                    break
            else:
                if question or kind == "dunno":
                    # asked by name, and he has nothing that fits: he keeps quiet (others don't answer for him)
                    log(f"у {who} нет ответа на {group}/{kind} — молчит")
                    return
        mine = (lambda lst: [x for x in lst if x[0] == who]) if who else (lambda lst: lst)
        if who and kind not in ("flare", "radio_tech"):
            # asked BY NAME: only he answers (user 2026-11-04: «Борода, как дела?» was answered by Ласточка
            # because Борода had just left the range) - near, or through the noise if he's just out; else silence
            # 22.11: flare исключение — перепалка про ТРЕТЬИХ лиц, ругань не на адресата: подколоть может любой;
            # radio_tech исключение — технику отвечает тот, кто шарит (Профессор/Рустам), а не последний говоривший
            pool = mine(pool) or pool
        # 2026-11-05 (Zhenya): Самарканд said «всё, на ночёвку», the player said «давай, пока» 10 s later -> silence.
        # Somebody who has just signed off still answers a goodbye / thanks addressed to him.
        # 11.11 (3.2): то же для только что уехавших из зоны (120 с) — их «пока» не блокируем
        if who and kind in ("bye", "thanks") and (time.monotonic() - self.deck.signed_off.get(who, -1e9) < 180
                                                  or time.monotonic() - self.deck.left_at.get(who, -1e9) < 120):
            self.deck.grace = who
        try:
            if kind == "greet" and not who:
                # 22.11 (стрим #13, «как два разных человека»): личное «привет» не играем актёру, который
                # только что звучал в эфире (стримерский бантер/приветствие зрителей) — берём другого;
                # если поздороваться некому без повтора — честная тишина. Фильтр ЗДЕСЬ, а не у пула выше:
                # блок «у адресата нет реплики» иначе восстанавливал свежего актёра как «без реплики».
                # 23.11 (стрим #14): на ПРЯМОЕ обращение по имени («Привет, Сова») гейт НЕ действует —
                # позвал конкретного — он и отвечает, даже если только что звучал в эфире.
                stale = [x[0] for x in pool if _greet_recent(x[0])]
                if stale:
                    log(f"  привет: {stale} недавно в эфире — без личного приветствия")
                    pool = [x for x in pool if x[0] not in stale]
                if not pool:
                    log("  привет: некому без повтора — молчим")
                    return
            pick = self.deck.choose(pool, prefer=prefer, avoid=self.last_file)
        finally:
            self.deck.grace = None
        if not pick and (question or kind == "dunno"):
            # nobody near has a recorded answer: somebody says he doesn't know / didn't get it
            if group == "intent" and kind in PERSONAL_KINDS and BONDS and not who:
                # личная тема БЕЗ АДРЕСАТА: пока никто не приятель, ближний отвечает уклончиво (свои lv0–1).
                # 15.11 (ревью Клода): спросили ПО ИМЕНИ только что уехавшего (<120 с) — отвечает ОН САМ
                # через помехи (блок «дальний» ниже) или молчит, а не посторонний с уклончивой.
                here = {a for a in (self.deck.allowed or ()) if not self.deck.offline(a)}
                pick = self.deck.choose([x for x in reaction_pool("bond", "evade") if x[0] in here],
                                        prefer=prefer)
                if pick:
                    log(f"  на {kind} отвечают уклончиво ({pick[0]})")
                    evaded = True
            for alt_kind in ("dunno", "not_heard"):
                if pick:
                    break
                pick = self.deck.choose(mine(reaction_pool("player", alt_kind)), prefer=who or prefer)
                if pick:
                    log(f"  на {group}/{kind} ответа нет — {alt_kind}")
        # 27.11 (стрим #18, 12:48): «пока» игроку подписал актёра с эфира (OFFLINE_S) — дальний
        # за него больше НЕ отвечает (иначе «отвечает дальний» через 44 с после прощания)
        if not pick and who and not self.deck.offline(who) and self.deck.allowed is not None and (
                who in self.deck.allowed_far or time.monotonic() - self.deck.left_at.get(who, -1e9) < 120):
            # called BY NAME and he is just out of range (or left the zone seconds ago, 3.2): he answers
            # through the noise. Without a name nobody far answers (2026-11-06, Kirill: «ты ненастоящий»
            # was answered by Petrovna who had driven off)
            near, self.deck.allowed = self.deck.allowed, set(self.deck.allowed_far) | {who}
            if time.monotonic() - self.deck.left_at.get(who, -1e9) < 120:
                self.deck.grace = who        # уехавший: его «пока» легально, хотя on_air уже очищен
            try:
                pick = (self.deck.choose(pool, prefer=prefer)
                        or (self.deck.choose(mine(reaction_pool("player", "dunno"))) if question or kind == "dunno" else None)
                        or (None if question or kind == "dunno" else self.deck.choose(mine(reaction_pool("player", "ack")))))
            finally:
                self.deck.allowed = near
                self.deck.grace = None
            if pick:
                log(f"  отвечает дальний: {pick[0]}")
        if not pick and who:
            log(f"{who} " + ("ушёл из эфира (попрощался)" if self.deck.offline(who) else "вне зоны рации — не слышит")
                + ", молчит (за него никто не отвечает)")
            return
        if not pick:
            log(f"ответить некому: {group}/{kind} (у тех, кто в зоне, нет такой реплики)")
            if self.deck.allowed is not None and not self.deck.allowed and not self.deck.allowed_far:
                hint("nobody", "Рядом сейчас никого нет, поэтому никто не ответил. Водители-персонажи появятся по дороге.")
            return
        actor, wav = pick
        own = personal(group, kind, actor)
        if own:
            actor, wav = own
            log(f"  личная реплика ({BUILD_NAME})")
        if (question or kind in ("dunno", "absent")) and wav == self.last_file:
            # 15.11 (ревью Клода): player/absent тоже не звучит дважды подряд — сначала передаём другому ближнему
            if kind == "absent":
                alt = self.deck.choose([x for x in reaction_pool("player", "absent")
                                        if x[1] != wav and x[0] != actor])
                if alt:
                    log(f"  absent повтор — передаю другому ближнему: {alt[0]}")
                    actor, wav = alt
                else:
                    log(f"{actor}: тот же absent второй раз подряд, передать некому — молчит")
                    return
            else:
                log(f"{actor}: тот же ответ второй раз подряд — молчит")
                return
        self.last_file = wav
        log(f"ответ: {group}/{kind} ({actor})")
        if PLAYER.file(wav, actor) == "ok":
            self.deck.on_air.add(actor)
            if kind != "bye":
                self.on_air = True           # the channel knows you're here now
            if kind == "bye":
                # 26.11 (стрим #16, 21:41, заметка Дмитрия): ответил «пока» игроку — САМ подписался
                # с эфира (как deck signoff, OFFLINE_S). Иначе через минуту тот же голос отвечает
                # за другого («Вера, а ты откуда графа взяла?» озвучила только что попрощавшаяся
                # Петровна — «откуда ни возьмись появляется»).
                self.deck.signed_off[actor] = time.monotonic()
                self.deck.off_until[actor] = time.monotonic() + OFFLINE_S
                self.deck.on_air.discard(actor)
                log(f"  {actor} попрощался — молчит {OFFLINE_S / 60:.0f} мин")
            if multi and kind not in ("rude", "mock"):
                # 12.11 «по одному, рация не телеграф»: ответили на первый вопрос — тот же водитель добродушно
                # отбивает остальные (пул player/one_at_a_time, выбор по текущему настроению через mood_pick)
                p = line_of("player", "one_at_a_time", actor)
                if p and PLAYER.file(p[1], actor) == "ok":
                    self.deck.on_air.add(actor)
                    log(f"  отбивка «по одному» ({actor}, {mood_name(actor)})")
            if kind == "not_heard":
                self.repeat_until = time.monotonic() + 45
            if kind in ("rude", "mock"):
                # 2026-11-06 (user, after Kirill's log): an insulted driver answers back once and then leaves
                # the air for ~10 minutes - he is still on the road nearby, he just doesn't talk to you.
                # Friendship & mood: a grumpy one sulks longer, a cheerful one / a friend gets over it sooner.
                # 2026-11-09 (инцидент: Профессор обиделся на мусор STT): «мягкая грубость» — если в
                # распознанной фразе нет твёрдых маркеров оскорбления (могло распознаться с искажением),
                # штраф мягче и из эфира не уходит: сомнительное срабатывание не роняет дружбу на -25.
                said = getattr(self, "heard_text", "").lower()
                hard = any(w in said for w in ("иди", "пошел", "пошёл", "пошла", "нах", "бля", "жоп",
                                               "заткнись", "отвали", "отстань", "дурак", "дура", "дебил",
                                               "идиот", "козел", "козёл", "урод", "тупой", "тупая",
                                               "мудак", "чмо", "лох", "придур", "задолбал", "хрен тебе"))
                fresh_up = any(q[2] == actor for q in BOND_UP)   # 1.33 (Игорь): апгрейд и обида не в одну секунду
                if (kind == "rude" and not hard) or fresh_up:
                    log("  грубость без твёрдых маркеров в распознанном тексте — мягкий режим"
                        if kind == "rude" and not hard else
                        f"  {actor} только что стал ближе — обида смягчена")
                    bond_add(actor, -5, "грубость (мягкая)")
                    mood_nudge(actor, -1, "грубость (мягкая)")
                    LAST_OFFENDED[actor] = time.monotonic()
                    return
                sulk = random.uniform(540, 720) * (0.6 if kind == "mock" else 1.0)   # humiliation: shorter sulk
                if BONDS:
                    sulk = BONDS.sulk_s(actor, sulk)
                self.deck.off_until[actor] = time.monotonic() + sulk
                self.deck.on_air.discard(actor)
                LAST_OFFENDED[actor] = time.monotonic()
                log(f"  {actor} обиделся — молчит {sulk / 60:.0f} мин")
                bond_add(actor, -25 if kind == "rude" else -15, "грубость" if kind == "rude" else "унижение")
                # 03.12: без grumpy-маркера вслед — строка «обиделся — молчит» уже сказала всё
                mood_nudge(actor, -2 if kind == "rude" else -1,
                           "грубость" if kind == "rude" else "унижение", announce=False)
                return
            if group in ("intent", "player", "graf") and kind not in ("not_heard", "interrupt", "click", "already", "swear"):
                bond_add(actor, 3 if kind in ("thanks", "praise") else 2 if who == actor else 1, kind)
            if group == "intent" and (kind in ("thanks", "praise", "joke", "song", "support")
                                      or getattr(self, "support", False)):
                # support без пула уходит в praise (вид _decide) — считаем поддержку по флагу, не по kind
                sup = getattr(self, "support", False)
                low = BONDS and BONDS.mood(actor) in ("tired", "grumpy")
                mood_nudge(actor, 2 if sup and low else 1, "поддержка" if sup else kind)
                if sup and not GUEST_QUIET[0]:
                    self._kofe_on_support()          # 22.11: счётчик поддержки арки «кофе»
            if group == "player" and kind == "news" and not GUEST_QUIET[0]:
                self._news_heard(actor)              # 22.11: день новости для news_followup
            self._maybe_cross(actor, group)
            if not GUEST_QUIET[0]:
                # 02.12 (чат-пилот): зацепки из библии — только игроку; гость/чат (GUEST_QUIET)
                # счётчики арок и hooks не трогают (как bond_add/mood_nudge выше)
                self._maybe_hook(actor, group, kind, who, evaded)

    HOOK_P = 0.5
    HOOK_P_HOW = 0.25        # «как дела» — самый частый вопрос эфира, шанс ниже (ревью 15.11)

    def _maybe_hook(self, actor, group, kind, who, evaded=False):
        """Зацепка из библии (reactions/hooks/<actor>): спросили по имени про личное (или «как дела»)
        — водитель иногда сам приоткрывает свою тему сразу после ответа. Пилот 15.11,
        за флагом cfg["hooks_pilot"]; lv-гейтинг — через line_of -> bond_filter.
        Не запускается после уклончивого ответа (evade) и звучит не чаще одной на актёра за сессию."""
        if not (PLAYER.cfg or {}).get("hooks_pilot") or group != "intent" or who != actor or evaded:
            return
        if kind not in PERSONAL_KINDS + ("how_are_you",):
            return
        if random.random() > (self.HOOK_P_HOW if kind == "how_are_you" else self.HOOK_P):
            return
        if not BONDS or BONDS.level(actor) < 1 or actor in self._hooked:
            return
        p = line_of("hooks", actor, actor)
        if p and PLAYER.file(p[1], actor) == "ok":
            self._hooked.add(actor)
            log(f"  зацепка ({actor})")

    def _stream_line(self, group, who):
        """(actor, wav) из reactions/<group>/<actor>: адресат первым, иначе случайный в зоне.
        Пул пуст/нет звука -> None (режим стрима молчит, не падает)."""
        w = self.world
        if not w or self.deck.allowed is None:
            return None
        here = [a for a in self.deck.allowed if not self.deck.offline(a)]
        order = ([who] if who in here else []) + [a for a in here if a != who]
        for a in order:
            p = line_of(group, a, a)
            if p:
                if PLAYER.file(p[1], a) == "ok":
                    self.deck.on_air.add(a)
                    self.on_air = True
                    return p
                return None
        return None

    def _stream_toggle(self, on, who=None, source="voice"):
        """Вкл/выкл режима стрима (пасхалка 16.11). Флаг сессионный (STREAM_ON), не сохраняется.
        Первое включение: приветствие зрителей из stream_greet/<actor>; повторное «мы на стриме»
        при включённом режиме — короткая отбивка stream_ack/<actor>, если есть реплика, иначе молчим.
        Выключение — просто лог (прощальных строк нет, пул не требуется).
        source: «voice» (интенты) или «трей» (тумблер меню значка) — для пометки в журнале."""
        if on == STREAM_ON[0]:
            if on:
                p = self._stream_line("stream_ack", who)
                if p:
                    log(f"режим стрима: уже вкл — отбивка ({p[0]})")
            return
        STREAM_ON[0] = on
        mark = " (меню трея)" if source == "трей" else ""
        log(f"режим стрима: {'вкл' if on else 'выкл'}{mark}")
        if OVERLAY:                                     # 22.11: системное событие — в /journal
            OVERLAY.sys(f"режим стрима: {'вкл' if on else 'выкл'}{mark}")
        if on:
            # 20.11 (стрим #11): при stream_greet_pilot зрителей приветствует голосовое бухгалтерии
            # (buh/stream_greet через 1-2 мин) — актёрское приветствие тут давало двойное
            if not (PLAYER.cfg or {}).get("stream_greet_pilot"):
                p = self._stream_line("stream_greet", who)
                if p:
                    log(f"режим стрима: приветствие зрителей ({p[0]})")
            else:
                log("режим стрима: приветствие зрителей — голосовое бухгалтерии (stream_greet_pilot)")

    CROSS_P = 0.15

    def _maybe_cross(self, actor, group):
        """Step 2 of «вариативность»: now and then a third driver near you chips in on what <actor> said
        (reactions/cross/<actor>, lines by his relations). Never after a cross itself, never on «ack» noise."""
        if group in ("cross", "player", "special") or random.random() > self.CROSS_P or self.deck.allowed is None:
            return
        here = {a for a in self.deck.allowed if a != actor and not self.deck.offline(a)}
        pool = [x for x in reaction_pool("cross", actor) if x[0] in here]
        if not pool:
            return
        b = random.choice(pool)[0]
        log(f"  вклинивается: {b} (на {actor})")
        self.pending = (time.monotonic() + random.uniform(1.0, 2.5), "cross", actor, b, b)


PERSONAL_P = 0.5


def personal(group, kind, actor):
    """A line of this build's own (reactions/only_<variant>/<group>__<kind>) for this actor, half of the time:
    e.g. Ласточка flirting with Кирилл only in his build (2026-11-05). None in the user's radio and in neutral."""
    if not BUILD_NAME or random.random() > PERSONAL_P:
        return None
    pool = [x for x in reaction_pool(f"only_{BUILD_NAME}", f"{group}__{kind}") if x[0] == actor]
    if not pool:
        return None
    pick = random.choice(fresh_first(pool))
    heard(pick[1])
    return pick


def line_of(group, kind, actor):
    """(actor, wav) of this actor in reactions/<group>/<kind>, or None."""
    own = personal(group, kind, actor)
    if own:
        return own
    pool = [x for x in reaction_pool(group, kind) if x[0] == actor]
    if not pool:
        return None
    pool = bond_filter(pool)
    if not pool:
        return None               # only personal lines ("lv") and the friendship isn't there yet
    pick = mood_pick(fresh_first(pool))
    heard(pick[1])
    return pick


# 04.12 (разбор стрима #23, пул reactions.viewer.troll): выбор отбивки по ТЕМЕ подкола —
# vitek на «успеешь на свадьбу?» отвечает про сборы («Успею, успею!»), а не про трезвость.
_TROLL_TXT = None                # ленивый кэш текстов пула (индекс = номер wav - 1)
TROLL_LAST = {}                  # 16.12 (стрим #27): actor -> последняя сыгранная troll-wav (без дублей подряд)
_TROLL_STOP = frozenset(         # служебные слова вопроса — не тема подкола
    "и а но что как ты вы он она оно это тот эта все еще уже вот там тут тебя тебе вас вам "
    "для при про над под без не со во от до за по на в с у о об же ли бы ну да нет вообще "
    "правда скажи скажите расскажи расскажите честно".split())


def _troll_texts():
    """Тексты reactions.viewer.troll из level3_eleven.json (лениво, один раз).
    Привязка к wav пула — по 1-based индексу: int(Path(wav).stem) - 1."""
    global _TROLL_TXT
    if _TROLL_TXT is None:
        try:
            _TROLL_TXT = [str(x.get("text") or "") for x in
                          (load_phrases().get("reactions", {}).get("viewer", {})
                           .get("troll") or []) if isinstance(x, dict)]
        except Exception as e:
            log(f"viewer/troll: тексты пула не прочитались ({e!r}) — выбор случайный")
            _TROLL_TXT = []
    return _TROLL_TXT


def _troll_stems(text):
    """Стемы (первые 4 буквы слов от 4 букв) текста — грубые корни для тематического матча
    («успеешь»/«успею» -> «успе», «трезвый»/«трезвость» -> «трез»)."""
    return {w[:4] for w in re.findall(r"[а-яa-z]{4,}", (text or "").lower().replace("ё", "е"))
            if w not in _TROLL_STOP}


def _troll_pick(who, vtxt):
    """(who, wav) отбивки troll по теме подкола vtxt; темы не нашлось (0 совпадений) или
    текст вопроса не доехал — случайная свежая отбивка этого водителя из пула troll с чтением
    TROLL_LAST (без повтора только что звучавшей wav)."""
    pool = [x for x in reaction_pool("viewer", "troll") if x[0] == who]
    if not pool:
        return None
    want = _troll_stems(vtxt)
    best, best_score = [], 0
    if want:
        texts = _troll_texts()
        for cand in pool:
            try:
                idx = int(Path(cand[1]).stem) - 1        # wav NN.wav -> текст troll[NN-1]
            except (TypeError, ValueError):
                continue
            if not 0 <= idx < len(texts):
                continue
            score = len(want & _troll_stems(texts[idx]))
            if score > best_score:
                best, best_score = [cand], score
            elif score == best_score and score > 0:
                best.append(cand)
    if not best:
        # 16.12 (ревью gpt-6.3-astra, MINOR): раньше здесь был line_of() — он не читает TROLL_LAST
        # и мог повторить только что сыгранную wav; выбираем из пула с тем же приоритетом свежести
        last0 = TROLL_LAST.get(who)
        fresh_pool = [x for x in pool if str(x[1]) != last0] or pool
        pick = random.choice(fresh_first(fresh_pool))
        heard(pick[1])
        TROLL_LAST[who] = str(pick[1])
        return pick
    last = TROLL_LAST.get(who)
    fresh_best = [x for x in best if str(x[1]) != last]
    if fresh_best:
        pick = random.choice(fresh_first(fresh_best))      # недавно звучавшие — в хвост
    else:
        # 16.12 (стрим #27): после выкидывания последней wav best опустел — случайная свежая из пула;
        # повтор разрешён только если у актёра ровно один файл
        alt = [x for x in pool if str(x[1]) != last]
        pick = random.choice(fresh_first(alt or pool))
    heard(pick[1])
    TROLL_LAST[who] = str(pick[1])
    return pick


def weather_kind(game, world):
    """rain = your wipers are on (the drivers in range are in your area); else dry day / dry night
    (ночь — по позиции и дате, см. World.night_now; иначе в Исландии зимой в 8:00 «солнышко»)."""
    if game and game.wipers():
        return "rain"
    return "dry_night" if world and world.night_now() else "dry_day"


# ---------------------------------------------------------------- «бибикни — гудок» (16.11: только голосовой триггер)
# Сцена сигнала: просьба игрока голосом (интент horn) -> «ща/еще раз» -> двойной гудок (сжатый в рации +
# настоящий с задержкой звука м ÷ 340). Приглашения упразднены (решение 16.11): пулы ask_day/ask_night
# мёртвы, файлы остались на диске архивом. Мигание дальним и кнопка гудка упразднены. Под флагом
# cfg["horn_pilot"] (ключ не переименовываем — обратная совместимость).
# Работает для всех водителей колоды (решение 11.11 «гудок всем 18»); ритм без индивидуальной записи —
# HORN_RHYTHMS["default"]. Честность (22.11, стрим #13, решение пользователя): РАДИОГУДОК звучит на всю зону
# радиосвязи (в зоне и не offline — отвечает и гудит «в микрофон» через радиофильтр); УЛИЧНЫЙ слой (без
# фильтра, с задержкой м÷340) — только в окне 150-2500 м. «Не услышишь» (horn/far) — только когда адресат
# по имени вообще не на связи (нет в зоне / offline), а не «дальше порога».
HORN_NEAR_M, HORN_FAR_M = 150.0, 2500.0
# 22.11: потолок деградации радиогудка, метры — чтобы на 8-10 км не уходил в тишину/клип:
# гудок слышен уверенно, но «далеко»
HORN_RADIO_DEGRADE_M = 4000.0
ROLLCALL_GRACE_S = 4.0        # настоящие секунды: PTT в первые 4 с после «кто в эфире?» не рвёт перекличку
HORN_DONE = {}            # actor -> monotonic: гудок уже был за эту встречу (для строки-повтора и invite-гейтинга;
                          # прямую голосовую просьбу НЕ блокирует — решение 16.11)

# Режим стрима (пасхалка «мы на стриме», 16.11, пилот stream_mode_pilot): СЕССИОННЫЙ — при запуске
# рации всегда выключен (решение пользователя), в state.json/bonds.json не сохраняется, сбрасывается
# перезапуском. Включается/выключается только фразами интентов stream_on/stream_off.
STREAM_ON = [False]
STREAM_TRAY_REQ = [None]  # 24.11: тумблер меню трея кладёт сюда желаемое состояние; применяет ГЛАВНЫЙ ЦИКЛ
                          # через op._stream_toggle(source="трей") — тред трея сам STREAM_ON не трогает (гонки)
_STREAM_TRAY_LOCK = threading.Lock()   # честный тумблер: клик инвертирует неприменённую заявку атомарно
# 29.11 (аудит B.2): оверлей — по той же схеме: тумблер трея ставит заявку, состояние OVERLAY меняет ГЛАВНЫЙ ЦИКЛ
# через overlay_set (тред pystray в гонке с чтением OVERLAY главным циклом больше не участвует)
OVERLAY_TRAY_REQ = [None]
_OVERLAY_TRAY_LOCK = threading.Lock()


def overlay_tray_toggle():
    """Тумблер оверлея меню значка (29.11): честный тумблер — клик инвертирует последнее известное
    состояние (неприменённую заявку или сам OVERLAY). Применяет главный цикл."""
    with _OVERLAY_TRAY_LOCK:
        OVERLAY_TRAY_REQ[0] = not (OVERLAY_TRAY_REQ[0] if OVERLAY_TRAY_REQ[0] is not None else bool(OVERLAY))


def stream_tray_toggle():
    """Тумблер «Режим стримера» меню значка (24.11): callback трея кладёт заявку, применяет главный цикл.
    Честный тумблер (Испытатель): клик инвертирует ПОСЛЕДНЕЕ известное состояние — если заявка ещё лежит
    неприменённой, инвертируем её, иначе STREAM_ON (двойной клик до применения = две заявки вкл/выкл)."""
    with _STREAM_TRAY_LOCK:
        STREAM_TRAY_REQ[0] = not (STREAM_TRAY_REQ[0] if STREAM_TRAY_REQ[0] is not None else STREAM_ON[0])
STREAM_BANTER_COOL = {}   # actor -> monotonic: следующее обращение к стримеру не раньше этой метки (5-9 мин)
STREAM_GAP_K = 0.55       # «эфир живее»: паузы болтовни короче (×0.55), пресет не меняем
STREAM_NEWS_USED = set()  # 19.11 (stream_news_pilot): wav реплик stream_news, звучавших за сессию (каждая — раз)
# 01.12 (стрим #21, заметка #2): speeding/escalation/delivery звучали дважды за 41 мин — общий RECENT(maxlen=20)
# вытесняет buh за минуты. Сессионный безповторный цикл по КАЖДОМУ kind: BUH_USED — звучавшие wav,
# BUH_LAST — последняя wav kind (после сброса цикла её не повторяем первой). stream_news — по-прежнему STREAM_NEWS_USED
BUH_USED = {}   # kind -> set[str] wav голосовых бухгалтерии, звучавших за сессию
BUH_LAST = {}   # kind -> str последняя wav kind (стык цикла — не дублировать её первой)


# ---------------- 22.11: пакет «арки вперёд» (drafts_arcs_forward_2026-11-22.md, одобрено Дмитрием) ----------------
# Состояние арок/поломок/новостей живёт в world.arcs -> world_state.json («_arcs», пишет только код);
# здесь — сессионные таймеры (monotonic). Всё под флагом cfg["arcs_pilot"] (по умолчанию выключен).
KOFE_Q = []                  # [(monotonic, actor, kind, idx)] — сцена «кофе» и ответы на поддержку по очереди
_kofe_hook_at = [0.0]        # следующий крючок-рыба Ковбоя (не чаще 1 раза в ~40 мин)
_kofe_after_at = [0.0]       # кулдаун продолжения «было кофе»
BREAKDOWN = {}               # actor -> {"phase": 0..3, "until": monotonic} — активный цикл поломки
_next_break = {}             # actor -> monotonic: следующая попытка старта цикла
BREAK_ACTORS = ("mihalych", "boroda", "professor", "vitek", "yanek", "petrovna")
BREAK_PHASE_S = (1200.0, 2400.0)     # 20–40 минут на фазу (настоящие секунды, черновик 2.0)
# дефекты для чередования по циклам (черновик 2.7): Витьку — только «страшные», печку ему не даём
BREAK_DEFECTS = ("печка", "рессора", "свечи", "аккум", "резина")
BREAK_DEFECTS_VITEK = ("аккум", "свечи")
FLARE_COOL = [0.0]        # 22.11 (драфт §7.7): перепалки flare — не чаще 1 ответа в 10 мин
_next_mystic = [time.monotonic() + random.uniform(180, 360)]
# 25.11: первая попытка НЕ мгновенно при старте (game_min ещё None и окно 00:00 открывалось фальшиво) —
# штатный кулдаун от старта процесса, дальше таймер перебивается обычным random.uniform(180, 360)
# (03.12, разбор стрима #22: интервал 300–600 -> 180–360 — байки чаще в окне 00-04)
# 22.11: следующая попытка ночного мистика (night_mystic/ru, окно 00-04 игр.)
# 23.11 (автобусный DLC): вентили пулов reactions/bus (настоящие секунды); tease 40-60 мин, respect 25-45 мин
_next_bus_tease = [0.0]
_next_bus_respect = [0.0]
_next_bus_night = [time.monotonic() + random.uniform(600, 1200)]   # 25.11: то же — стартовый кулдаун
_next_followup = [0.0]       # не чаще одного продолжения новости за раз


def _arcs(world):
    """Состояние арок из world_state (терпимая загрузка: нет ключа — пустой dict)."""
    if world is None:
        return {}
    a = getattr(world, "arcs", None)
    if not isinstance(a, dict):
        a = world.arcs = {}
    return a


def _arcs_save(world):
    try:
        world.save()      # arcs редкие (поддержки/сцены/новости) — полный сейв мира тут приемлем
    except Exception as e:
        log(f"арки: не сохранилось состояние: {e!r}")


def _pool_say(group, kind, idx=None, actor=None, allow_engine_off=False):
    """Одна реплика из пула arcs-пакета по индексу (без индекса — случайная, подходящего актёра).
    True — прозвучала («ok»). allow_engine_off (29.11, аудит B.5) — только из фоновых тиков
    главного цикла (arcs_tick): kwarg в Player.file передаём лишь когда флаг поднят, чтобы
    стенд (RecPlayer в sim_drive.py) со старой сигнатурой не ломался."""
    pool = reaction_pool(group, kind)
    if idx is not None:
        pool = [pool[idx]] if idx < len(pool) else []
    if actor:
        pool = [x for x in pool if x[0] == actor] or pool
    if not pool:
        return False
    a, wav = random.choice(pool)
    if allow_engine_off:
        return PLAYER.file(wav, a, allow_engine_off=True) == "ok"
    return PLAYER.file(wav, a) == "ok"


def arcs_tick(cfg, world, deck, op, st, hush, driving_s, next_at):
    """22.11: один проход фоновой механики пакета «арки вперёд» из главного цикла (в стенд не входит —
    как и прочая болтовня из main(); answer()-часть проверяется сценариями, это — мок-тестом).
    Возвращает next_at. 29.11 (аудит B.5): все реплики — с allow_engine_off=True, тик играет и на
    стоянке с заглушенным мотором (st == "engine_off"), не обрываясь через 20 мс."""
    if not (cfg.get("arcs_pilot") and world and st in ("driving", "engine_off") and not hush):
        return next_at
    now_ = time.monotonic()
    arcs = _arcs(world)
    # очередь сцены/ответов Ковбоя: играем, когда эфир свободен; актёр ушел — отложить
    if KOFE_Q and not op.pending and not op.waiting:
        t0, a_, kind, idx = KOFE_Q[0]
        if now_ >= t0:
            if a_ in (deck.allowed or ()) and not deck.offline(a_):
                KOFE_Q.pop(0)
                if _pool_say("quest", kind, idx=idx, allow_engine_off=True):   # 29.11 (аудит B.5)
                    deck.on_air.add(a_)
                    log(f"арка кофе: {kind}[{idx + 1}] ({a_})")
                    next_at = max(next_at, driving_s + random.uniform(15, 30))
            else:
                KOFE_Q[0] = (now_ + 30.0, a_, kind, idx)     # ждём, пока вернётся в эфир
    # крючки-рыба: крутятся, пока поддержки не было (счётчик 0), не чаще 1 раза в ~40 мин
    kk = arcs.get("kofe") or {}
    if (not kk.get("scene") and int(kk.get("n", 0)) == 0 and not KOFE_Q
            and now_ >= _kofe_hook_at[0] and not op.pending and not op.waiting
            and deck.allowed is not None and "bahti" in deck.allowed
            and not deck.offline("bahti")):
        pool = reaction_pool("quest", "kofe_hook")
        hook_i = int(arcs.setdefault("kofe", {}).get("hook_i", 0))
        if pool and _pool_say("quest", "kofe_hook", idx=hook_i % len(pool), actor="bahti",
                              allow_engine_off=True):                          # 29.11 (аудит B.5)
            arcs["kofe"]["hook_i"] = hook_i + 1
            _arcs_save(world)
            deck.on_air.add("bahti")
            _kofe_hook_at[0] = now_ + random.uniform(2100, 3000)   # 35–50 мин
            next_at = max(next_at, driving_s + random.uniform(15, 30))
            log(f"арка кофе: крючок-рыба ({(hook_i % len(pool)) + 1}/{len(pool)})")
    # «было кофе»: не раньше чем через игровую смену после сцены, дальше — по кулдауну часов
    if (kk.get("scene") and not kk.get("after_done") and world.game_min is not None
            and int(world.game_min // 1440) >= int(kk.get("after_day", 0)) + 1
            and now_ >= _kofe_after_at[0] and not KOFE_Q
            and not op.pending and not op.waiting
            and deck.allowed is not None):
        pool = reaction_pool("quest", "kofe_after")
        here = [a for a in deck.allowed if not deck.offline(a)]
        pick = next((x for x in pool if x[0] in here), None)
        if pick and PLAYER.idle(1.0, allow_engine_off=True):                 # 29.11 (аудит B.5)
            if PLAYER.file(pick[1], pick[0], allow_engine_off=True) == "ok":
                deck.on_air.add(pick[0])
                kk["after_done"] = True
                _arcs_save(world)
                _kofe_after_at[0] = now_ + 3600.0
                log(f"арка кофе: «было кофе» ({pick[0]})")
                next_at = max(next_at, driving_s + random.uniform(15, 30))
                return next_at
    # поломки по времени: 4 фазы knock->stretch->service->fixed, 20–40 мин на фазу
    arcs_break = arcs.setdefault("breakdown", {})
    for a_ in BREAK_ACTORS:
        b_ = BREAKDOWN.get(a_)
        if b_ is not None:
            if now_ >= b_["until"]:
                b_["phase"] += 1
                if b_["phase"] > 3:
                    BREAKDOWN.pop(a_, None)
                    continue
                b_["until"] = now_ + random.uniform(*BREAK_PHASE_S)
                if (deck.allowed is not None and a_ in deck.allowed
                        and not deck.offline(a_) and not op.pending and not op.waiting
                        and _pool_say("breakdown", a_, idx=b_["phase"], allow_engine_off=True)):  # 29.11 (B.5)
                    deck.on_air.add(a_)
                    log(f"поломка: {a_} фаза {b_['phase'] + 1}/4")
                    next_at = max(next_at, driving_s + random.uniform(10, 20))
        elif deck.allowed is not None and a_ in deck.allowed and not deck.offline(a_):
            if a_ == "boroda" and not arcs.get("boroda_musya_news"):
                continue          # ГЕЙТ драфта §2.2: без сыгранной новости про Мусю поломки Бороды молчат
            if now_ >= _next_break.get(a_, 0.0):
                _next_break[a_] = now_ + random.uniform(1500.0, 2700.0)   # редкая попытка
                if random.random() < 0.3:
                    defect = random.choice(BREAK_DEFECTS_VITEK if a_ == "vitek" else BREAK_DEFECTS)
                    # один дефект не два цикла подряд (черновик 2.7); текст фиксирован под актёра
                    if defect != arcs_break.get(a_, {}).get("defect"):
                        arcs_break[a_] = {"defect": defect}
                        _arcs_save(world)
                    BREAKDOWN[a_] = {"phase": 0, "until": now_ + random.uniform(*BREAK_PHASE_S)}
                    if not op.pending and not op.waiting and _pool_say("breakdown", a_, idx=0,
                                                                      allow_engine_off=True):  # 29.11 (B.5)
                        deck.on_air.add(a_)
                        log(f"поломка: {a_} началась ({defect})")
                        next_at = max(next_at, driving_s + random.uniform(10, 20))
    # новости-продолжения: новость сыграна -> через смену-две актёр возвращается к ней
    if now_ >= _next_followup[0] and not op.pending and not op.waiting and deck.allowed:
        day_ = int(world.game_min // 1440) if world.game_min is not None else None
        done_ = arcs.setdefault("news_done", [])
        played_nf = False
        for a_, d_ in list((arcs.get("news_day") or {}).items()):
            if played_nf or a_ in done_ or day_ is None or day_ < int(d_) + 1:
                continue
            here = [x for x in deck.allowed if not deck.offline(x)]
            if a_ in here and random.random() < 0.5:
                played_nf = _pool_say("news_followup", a_, allow_engine_off=True)   # 29.11 (аудит B.5)
                if played_nf:
                    deck.on_air.add(a_)
                    done_.append(a_)
                    log(f"новости: продолжение ({a_})")
                    if a_ == "boroda":
                        # 22.11 (драфт §2.2, пометка «ГЕЙТ»): поломки Бороды открываются только после
                        # его новости-продолжения про Мусю — его реплики поломок завязаны на кошку в кабине
                        arcs["boroda_musya_news"] = True
            elif a_ not in here and random.random() < 0.3:
                pool = reaction_pool("news_followup", "general")
                pick = next((x for x in pool if x[0] in here), None)
                played_nf = bool(pick) and PLAYER.file(pick[1], pick[0], allow_engine_off=True) == "ok"  # 29.11 (B.5)
                if played_nf:
                    deck.on_air.add(pick[0])
                    done_.append(a_)
                    log(f"новости: продолжение (универсальное, {pick[0]})")
            if played_nf:
                _arcs_save(world)
                _next_followup[0] = now_ + 3600.0
                next_at = max(next_at, driving_s + random.uniform(15, 30))
                break
    return next_at


# --- Донаты DonationAlerts -> голосовое бухгалтерии (пилот 19.11, donation_pilot) ---
DA_URL = "https://www.donationalerts.com/api/v1/alerts/donations"
DONATIONS_STATE_F = ROOT / "donations_state.json"     # не в git, см. .gitignore (как state.json)
# тот же токен, что у receipts.py; 29.11: frozen-билд build/app_personal — токен на два уровня выше exe
DA_TOKEN_F = next(
    (p / "promo" / "donations" / "da_token.txt" for p in (ROOT.parent, ROOT.parent.parent)
     if (p / "promo" / "donations" / "da_token.txt").exists()),
    ROOT.parent / "promo" / "donations" / "da_token.txt",
)
DA_MOCK = os.environ.get("K15_DA_MOCK")   # тесты: json-файл-заглушка, без сети и платных вызовов


def _donations_state():
    """(обработанные id, init). Файл с версией, терпимая загрузка (урок 8)."""
    import json_store
    st = json_store.load_json(DONATIONS_STATE_F, log=log)    # 29.11 (аудит A.3): откат к .bak при повреждении
    if not isinstance(st, dict):
        return set(), False
    return set(st.get("ids", [])), bool(st.get("init"))


def _donations_save(ids):
    import json_store
    try:
        json_store.save_json(DONATIONS_STATE_F, {"v": 1, "init": True, "ids": sorted(ids)}, log=log)
    except OSError:
        pass


def _donations_fetch():
    """Список донатов. Мок (K15_DA_MOCK) — для тестов; иначе DA API по токену receipts.py (токен читает сам)."""
    if DA_MOCK:
        return json.loads(Path(DA_MOCK).read_text(encoding="utf-8"))
    import requests
    token = DA_TOKEN_F.read_text(encoding="utf-8").strip()
    r = requests.get(DA_URL, params={"page": 1},
                     headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"DA HTTP {r.status_code}")
    return r.json().get("data") or []


def donations_poll(log):
    """Новые донаты -> их id. Первый запуск помечает имеющиеся как обработанные (старые не зачитываем).
    Сетевые ошибки — в лог, без падения рации."""
    try:
        data = _donations_fetch()
    except Exception:
        # 20.11 (стрим #11): DA режет зарубежные IP (SSLError EOF под VPN) — не спамим лог,
        # возвращаем None, чтобы cb_radio нарастил бэкофф и сам восстановился при живой сети
        return None
    seen, init = _donations_state()
    ids = {str(d.get("id")) for d in data if d.get("id") is not None}
    if not init:
        _donations_save(ids)
        log(f"донаты: первый запуск, помечено {len(ids)} имеющихся как обработанные")
        return []
    fresh = ids - seen
    if fresh:
        _donations_save(seen | fresh)
    return sorted(fresh)


def _horn_pick(mouth, who, ignore_done=False):
    """22.11: адресат = ближайший НА СВЯЗИ (в зоне рации, не offline); прямой адресат по имени — первым.
    Дистанционное окно тут не режем: радиогудок звучит на всю зону, уличный слой отсечён в horn_scene."""
    w = getattr(mouth, "world", None)
    if not w or mouth.deck.allowed is None:
        return None
    here = [a for a in mouth.deck.allowed if not mouth.deck.offline(a)]
    for a in list(HORN_DONE):                        # ушёл из зоны — «встреча» кончилась
        if a not in here:
            HORN_DONE.pop(a, None)
    # 27.11 (стрим #18, 12:40: «Кардана бибикни» прогудел Витёк): прямая просьба с именем — гудит
    # АДРЕСАТ (если он на связи), а не ближайший к нам из зоны
    if who and who in here:
        dd = w.distance(who)
        return who, None if dd is None else dd * w.range
    best = None
    for a in dict.fromkeys(here):                    # прямой адресат ушёл выше return'ом — тут вся колода в зоне
        if a not in here or (a in HORN_DONE and not ignore_done):
            continue
        dd = w.distance(a)
        m = None if dd is None else dd * w.range
        if m is not None and (best is None or m < best[1]):
            best = (a, m)
    return best


def _stream_gap(cfg):
    """Пауза до следующей болтовни: в режиме стрима короче (×STREAM_GAP_K), пресет эфира не меняем."""
    g = random.uniform(cfg["gap_min_s"], cfg["gap_max_s"])
    return g * STREAM_GAP_K if STREAM_ON[0] else g


def _air_recent_s():
    """22.11 (стрим #13, «как два разных человека»): окно «актор недавно говорил в эфир» — личное
    приветствие ему после стримерской реплики (и наоборот) не играем. В режиме стрима окно шире:
    бантер/приветствие зрителей смотрятся одним выступлением ~2.5 мин, а не 45 с."""
    return 150.0 if STREAM_ON[0] else 45.0


def _greet_recent(actor):
    """True — актор недавно звучал в эфире (spoke_at): его личное приветствие/бантер сейчас = «второй раз»."""
    return (time.monotonic() - getattr(PLAYER, "spoke_at", {}).get(actor, -1e9)) < _air_recent_s()


STREAMBOT_USED = set()    # 06.12 (разбор стрима #24): wav streambot/ru, звучавшие за сессию
STREAMBOT_LAST = [None]   # последняя wav цикла — после сброса её не повторяем первой (стык цикла)


def _streambot_line():
    """22.11: проезжий x_ru (пул streambot/ru) реагирует на зрителей стрима — по аналогии
    со stream_banter, но голосом проезжего. Пул пуст/не вышло -> False (тик перепланируется).
    06.12 (разбор стрима #24): сессионный безповторный цикл по пулу (как BUH_USED/BUH_LAST 01.12) —
    пока не прозвучит весь пул, дублей нет; пул иссяк — сброс цикла, и последняя wav цикла
    первой в новом не звучит (стык без дубля). Сброс цикла — только после удачного
    воспроизведения: сорвалось (ptt/error) — история не стёрта, тик повторит (06.12, ревью)."""
    pool = reaction_pool("streambot", "ru")
    if not pool:
        return False
    unused = [x for x in pool if str(x[1]) not in STREAMBOT_USED]
    reset = not unused
    if reset:
        unused = [x for x in pool if str(x[1]) != STREAMBOT_LAST[0]] or pool
    pick = random.choice(fresh_first(unused))
    heard(pick[1])
    if PLAYER.file(pick[1]) == "ok":
        if reset:
            STREAMBOT_USED.clear()
        STREAMBOT_USED.add(str(pick[1]))
        STREAMBOT_LAST[0] = str(pick[1])
        # 16.12 (стрим #27): имя WAV в лог — при глитче звука искать точный файл по журналу
        log(f"режим стрима: проезжий комментирует зрителей (streambot/ru, {Path(pick[1]).name})")
        return True
    return False


def _stream_banter(world, deck):
    """Режим стрима: водитель в зоне обращается к стримеру (вопрос/подкол, пул stream_banter/<actor>).
    Кулдаун на актёра — stream_banter_cool_s (дефолт 180-360 с); пустые пулы = молчание. True — сыграло,
    False — некому (повтор через 90-150 с, тик не сгорает)."""
    if not world or deck.allowed is None:
        return False
    now = time.monotonic()
    fresh = [a for a in deck.allowed
             if not deck.offline(a) and now >= STREAM_BANTER_COOL.get(a, 0.0)
             # 22.11 (стрим #13): бантер НЕ начинается «с нуля здороваясь» сразу после его же личной
             # реплики (ответа/приветствия игроку) — только что говорил, ищем другого
             and not _greet_recent(a)]
    random.shuffle(fresh)
    for a in fresh:
        p = line_of("stream_banter", a, a)
        if p:
            cool = (PLAYER.cfg or {}).get("stream_banter_cool_s") or [300, 540]
            STREAM_BANTER_COOL[a] = now + random.uniform(float(cool[0]), float(cool[1]))
            if PLAYER.file(p[1], a) == "ok":
                deck.on_air.add(a)
                log(f"режим стрима: обращение к стримеру ({a})")
                return True
    return False


def horn_scene(mouth, who, direct=False):
    """Сцена гудка (16.11, упрощение вечера): ТОЛЬКО голосовой триггер — интент horn
    («бибикни/крякни/дунь в дудку/погуди/посигналь»). 22.11 (стрим #13): водитель в зоне рации отвечает
    строкой (seen — первый раз, again — повтор; HORN_DONE их только разделяет, сброс при уходе из зоны)
    и гудит «в микрофон» через радиофильтр на ЛЮБОЙ дистанции в зоне; настоящий гудок с дороги
    (без фильтра, задержка м÷340) — только в окне 150-2500 м. Адресат по имени не на связи (нет в зоне /
    offline) — честный horn/far «не услышишь».
    direct=False (ответ на dist) — сцена не играет: приглашения упразднены (решение 16.11),
    пулы ask_day/ask_night остались на диске архивом.
    True — сцена сыграна (обычный ответ не нужен).
    Не работает в «помолчим» (игрок сам сорвал тишину вопросом — сцена допустима; включённая тишина
    из трея молчит вместе с эфиром, уважаем её)."""
    if not direct:
        return False
    cfg = PLAYER.cfg or {}
    if not cfg.get("horn_pilot") or time.monotonic() < HUSH_UNTIL[0]:
        return False
    w = getattr(mouth, "world", None)
    pick = _horn_pick(mouth, who, ignore_done=True)
    if pick is None:
        # 22.11: «не услышишь» — только когда адресат по имени ВООБЩЕ не на связи (нет в зоне / offline);
        # если он в зоне, _horn_pick бы его нашёл и ответил радиогудком
        if (who and w and mouth.deck.allowed is not None
                and (who not in mouth.deck.allowed or mouth.deck.offline(who))
                and who not in HORN_DONE):
            p = line_of("horn", "far", who)
            if p and PLAYER.file(p[1], who) == "ok":
                mouth.deck.on_air.add(who)
                mouth.on_air = True
                bond_add(who, 2 if who else 1, "далеко — не услышишь")
                # 15.11 (стрим): «не услышишь» НЕ закрывает сцену (HORN_DONE не ставим): гудка же не было,
                # и когда он подъедет в зону, «бибикни» должен сыграть сцену, а не dist/already
                log(f"бибикни-гудок: {who} не на связи — «не услышишь»")
                return True
        return False
    import horn as horn_mod
    actor, meters = pick
    night = w.night_now()
    game = getattr(mouth, "game", None)
    rain = bool(game and game.wipers())
    hd = w.heading(w.drivers[actor])
    oncoming = hd[0] * w.hx + hd[1] * w.hz < -0.3
    log(f"бибикни-гудок: {actor} в {meters:.0f} м ({'ночь' if night else 'день'}{' + дождь' if rain else ''}"
        f", {'навстречу' if oncoming else 'за тобой'}, прямая просьба)")
    # «ща бибикну» / повтору — «не расслышал, вот ещё раз» (пул again, фолбэк seen)
    again = actor in HORN_DONE
    p2 = line_of("horn", "again", actor) if again else line_of("horn", "seen", actor)
    if p2 is None and again:
        p2 = line_of("horn", "seen", actor)
    if p2 and PLAYER.file(p2[1], actor) == "ok":
        mouth.deck.on_air.add(actor)
    HORN_DONE[actor] = time.monotonic()
    # двойной гудок (одобрено 11.11): водитель держит тангенту — сначала сжатый в рации,
    # через расстояние ÷ 340 м/с — настоящий, с дороги, без радиофильтра
    timbre, pat = horn_mod.HORN_RHYTHMS.get(actor, horn_mod.HORN_RHYTHMS["default"])
    # 22.11: в микрофон по рации — на любой дистанции в зоне. horn_buffer гаснет за ~2 км (AUDIBILITY_FLOOR),
    # поэтому для радиослоя дистанция синтеза ограничена ~1 км (гудок у микрофона громкий), а «далёкость»
    # даёт degrade с потолком HORN_RADIO_DEGRADE_M — на 8-10 км слышно уверенно, но далеко
    radio_m = min(meters, 1000.0)
    buf = horn_mod.horn_buffer(timbre, radio_m, side="left" if oncoming else "center", pattern=pat)
    dd = w.distance(actor)
    dd = min(dd, HORN_RADIO_DEGRADE_M / w.range) if dd is not None else None
    if OVERLAY:
        OVERLAY.telemetry_event("horn")      # 18.12 (Испытатель): событие — в НАЧАЛЕ гудка, а не после
    PLAYER.street(degrade(buf, horn_mod.SR_DEFAULT, dd), horn_mod.SR_DEFAULT)   # по рации
    if HORN_NEAR_M <= meters <= HORN_FAR_M and PLAYER.idle(min(meters / horn_mod.C_AIR, 5.0)):
        # уличный слой — только в окне 150-2500 м; задержка от РЕАЛЬНЫХ метров, синтез с потолком 1.5 км
        # (иначе на верхней границе окна amp < AUDIBILITY_FLOOR — тишина вместо гудка)
        street_buf = horn_mod.horn_buffer(timbre, min(meters, 1500.0),
                                          side="left" if oncoming else "center", pattern=pat)
        PLAYER.street(street_buf, horn_mod.SR_DEFAULT)                             # с дороги
        log(f"бибикни-гудок: гудок {actor}{' (повтор)' if again else ''} с задержкой {meters / horn_mod.C_AIR:.1f} с")
    return True


def play_murmur(world):
    """Far-away chatter at the edge of hearing (near a big city, nobody in range): a scrap of somebody's
    transmission, drowned in static."""
    cands = [p for p in snd_glob(AUDIO, "*/*.wav") if p.parent.name not in world.inside]
    if not cands:
        return
    x, sr = sf.read(random.choice(cands), dtype="float32")
    n = int(random.uniform(1.5, 3.5) * sr)
    s = random.randint(0, max(0, len(x) - n))
    y = x[s:s + n].copy()
    f = min(len(y) // 4, int(0.15 * sr))
    if f > 0:
        y[:f] *= np.linspace(0, 1, f)
        y[-f:] *= np.linspace(1, 0, f)
    y = degrade(y, sr, 1.45) * 0.45
    tmp = _tmp_wav("_murmur.wav")                # 29.11 (аудит A.11): %TEMP%\kanal15, не ROOT
    sf.write(tmp, y, sr)
    PLAYER.file(tmp)


ASK_P = 0.35                  # chance that a turn on air is «driver asks the channel, another answers»
ASK_ANSWER = {"road": ("intent", "road"), "food": ("intent", "food"), "joke": ("intent", "joke"),
              "how": ("intent", "how_are_you")}


def air_ask(deck):
    """Drivers talk to each other (2026-11-06, stream chat: «не хватает, чтобы они друг с другом говорили»):
    one near you asks the channel (reactions/ask/<topic>), another near you answers with his own line on that
    topic — any pair can talk this way, not only the pairs that have scenes. True if it was played."""
    here = [a for a in (deck.allowed or ()) if not deck.offline(a)]
    if len(here) < 2:
        return False
    random.shuffle(here)
    for a in here:
        topics = list(ASK_ANSWER)
        random.shuffle(topics)
        for t in topics:
            q = line_of("ask", t, a)
            if not q:
                continue
            others = [b for b in here if b != a]
            g, k = ASK_ANSWER[t]
            pool = [x for x in reaction_pool(g, k) if x[0] in others
                    and not (BONDS and BONDS.calls_by_name(_rel(x[1])))]     # not «Железяка» to another driver
            if not pool:
                continue
            ans = mood_pick(fresh_first(pool))
            heard(ans[1])
            log(f"эфир: {a} спрашивает канал ({t}) -> отвечает {ans[0]}")
            if PLAYER.file(q[1], a) != "ok":
                return True
            if PLAYER.idle(random.uniform(0.7, 1.6)):
                PLAYER.file(ans[1], ans[0])
            deck.on_air.update((a, ans[0]))
            return True
    return False


def greet_reply(deck, cfg, greeter):
    """Someone on the channel answers an actor's hello."""
    if random.random() > cfg.get("greet_reply_chance", 0.85):
        return
    pick = deck.choose(reaction_pool("greet_reply", greeter), exclude=(greeter,))
    if not pick or not PLAYER.idle(random.uniform(0.8, 2.0)):
        return
    actor, wav = pick
    log(f"  отвечает: {actor}")
    if PLAYER.file(wav, actor) == "ok":
        deck.on_air.add(actor)


QUIT_REQ = {"why": None}      # set by «Выход» in the tray, by `CB-Radio.exe --quit` or by a second launch
# «Эфир» levels (2026-11-05: Kirill's idea, the user chose 4 levels, one menu item). «Обычно» = how it was.
AIR = {
    "calm":   {"name": "Спокойно", "meet_every_s": 900, "spawn_after_quiet_s": 360, "gap": (240, 480),
               "max_inside": 2, "cooldown_factor": 1.5, "companion_chance": 0.20,
               "foreign_factor": 0.35, "max_silence_s": 600},
    "normal": {"name": "Обычно", "meet_every_s": 480, "spawn_after_quiet_s": 150, "gap": (120, 300),
               "max_inside": 3, "cooldown_factor": 1.0, "companion_chance": 0.25,
               "foreign_factor": 1.0, "max_silence_s": 240},
    "busy":   {"name": "Оживлённо", "meet_every_s": 240, "spawn_after_quiet_s": 90, "gap": (90, 180),
               "max_inside": 3, "cooldown_factor": 0.5, "companion_chance": 0.30,   # 5 = «балаган» (user)
               "foreign_factor": 1.25, "max_silence_s": 150},
    "rush":   {"name": "Час пик", "meet_every_s": 120, "spawn_after_quiet_s": 60, "gap": (60, 120),
               "max_inside": 4, "cooldown_factor": 0.25, "companion_chance": 0.35,
               "foreign_factor": 1.5, "max_silence_s": 90},
}


def apply_air(cfg, world, level):
    p = AIR.get(level) or AIR["normal"]
    cfg["air"] = level if level in AIR else "normal"
    cfg["gap_min_s"], cfg["gap_max_s"] = p["gap"]
    # 01.12: runtime-поля для вентиля проезжих и сторожа тишины — по уровню «Эфир»; в config.json НЕ пишутся,
    # чтобы переключение уровня в трее меняло пороги сразу, а явный max_silence_s в config.json сохранял приоритет
    cfg["air_foreign_factor"] = p["foreign_factor"]
    cfg["air_max_silence_s"] = p["max_silence_s"]
    if world:
        world.set_air(p)
    return p


MEET_REQ = {"keys": []}      # TEST (a queue): `meet [actor]` over the lock socket -> world.summon (a driver right next to you)


def _send_quit(port):
    """Ask the running radio to shut down (over its lock socket). True if it answered."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as c:
            c.sendall(b"quit")
            return c.recv(16) == b"ok"
    except OSError:
        return False


def single_instance(port, quit_only=False, takeover=False):
    """Hold the lock port for the process lifetime and listen there for «quit» (2026-11-05: the user could only
    close a windowless radio through Task Manager). A second launch offers to switch the running one off."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound = False
    for _ in range(40 if takeover else 1):    # 1.13: «перезапустить с правами администратора» — the old one is leaving
        try:
            s.bind(("127.0.0.1", port))
            bound = True
            break
        except OSError:
            if takeover:
                time.sleep(0.5)
    if not bound:
        windowless = WINDOWLESS         # 29.11 (аудит B.1): считано на уровне модуля — main() уже переназначил stdout
        if quit_only:
            ok = _send_quit(port)
            if not ok and windowless:
                ctypes.windll.user32.MessageBoxW(None, "Не получилось выключить «Канал 15». Закройте его через "
                                                       "диспетчер задач (CB-Radio.exe).", "Канал 15", 0x30)
            sys.exit(0)
        print("CB-рация уже запущена в другом окне.")
        if windowless:                        # no console (pythonw / windowed exe): ask in a box
            if ctypes.windll.user32.MessageBoxW(
                    None, "«Канал 15» уже работает (значок рации возле часов).\n\nВыключить его?", "Канал 15",
                    0x04 | 0x20) == 6:                    # Yes/No, question; 6 = Yes (15.11: no MB_TOPMOST — it stole the game's focus)
                _send_quit(port)
        else:
            time.sleep(3)
        sys.exit(0)
    if quit_only:                             # nothing to switch off
        s.close()
        if WINDOWLESS:                        # без консоли — иначе сообщение уходит в devnull
            ctypes.windll.user32.MessageBoxW(None, "«Канал 15» сейчас не запущен.", "Канал 15", 0x40)
        sys.exit(0)
    s.listen(2)

    def serve():
        while True:
            try:
                c, _ = s.accept()
                with c:
                    c.settimeout(3)
                    msg = c.recv(64).strip()
                    if msg.startswith(b"meet"):
                        MEET_REQ["keys"].append(msg[4:].strip().decode("ascii", "ignore") or "*")
                        c.sendall(b"ok")
                    elif msg == b"quit":
                        QUIT_REQ["why"] = "по команде выключения"
                        c.sendall(b"ok")
                        # 29.11 (аудит A.15): флаш журнала перед os._exit (atexit обходится)
                        threading.Timer(4.0, _flush_and_exit, (0,)).start()   # main loop may be busy playing a scene
            except OSError:
                time.sleep(1)
    import threading
    threading.Thread(target=serve, daemon=True).start()
    return s


def ptt_test():
    """Печатает каждое нажатие кнопки руля (диагностика тангенты). 28.11: переведено с pygame на
    winmm — в frozen-exe pygame нет (radio.spec excludes), а --ptt-test нужен именно в exe.
    Та же пара (_winmm_buttons, winmm) обслуживает и боевой PTT, и диалог переназначения."""
    mm = _winmm_dll()
    print("Нажимай кнопки на руле, Ctrl+C - выход.")
    prev, known = {}, set()
    while True:
        try:
            devs = _winmm_buttons(mm)
        except Exception as e:
            print(f"winmm: {e!r}", flush=True)
            time.sleep(1.0)
            continue
        for i, (name, mask) in devs.items():
            if name not in known:
                known.add(name)
                print("устройство:", name, flush=True)
            new = mask & ~prev.get(i, 0)
            prev[i] = mask
            for b in range(32):
                if new >> b & 1:
                    line = f"{name}: кнопка {b} (в controls.sii ETS2 это joy.b{b + 1})"
                    print(line, flush=True)
                    log("ptt-test " + line)
        time.sleep(0.01)


def selftest():
    """Build check (2026-11-04, exe): everything loads, one line is decoded, speech recognition works.
    Plays nothing, opens no device, takes no lock -> safe next to a running radio."""
    import intents
    import world as world_mod
    ph = all_phrases()
    print("фраз в колоде:", len(ph), "| приветствий игроку:", len(reaction_pool("player", "greet")))
    first = next(iter(snd_glob(AUDIO, "*/*.wav")), None)
    x, sr = sf.read(first, dtype="float32")
    print("звук читается:", first.name, sr, f"{len(x) / sr:.1f} с")
    try:                                  # 29.11 (аудит A.3): битый файл фраз — понятная строка, а не traceback-краш
        acts = load_phrases()["actors"]
        w = world_mod.World(load_cfg(), acts)
        print("мир:", len(w.cities), "городов,", len(w.drivers), "водителей")
    except Exception as e:
        print("мир:", repr(e))
    try:
        import company
        print("сохранения игры:", company.savegame.SAVES)
    except Exception as e:
        print("компания:", repr(e))
    print("распознавание:", intents.understand("Михалыч, как дела?"))
    local = ROOT / "models" / "whisper-small"
    m = _whisper_load(str(local) if (local / "model.bin").exists() else "small")   # 29.11 (аудит A.6): frozen — без сети
    from scipy.signal import resample_poly
    y = resample_poly(x, 1, 3).astype(np.float32) if sr == 48000 else x
    print("whisper:", " ".join(s.text for s in m.transcribe(y, language="ru")[0]).strip())
    print("SELFTEST OK")


TRAY_STATE = {}
OVERLAY = None                # overlay module once the stream overlay is running (cfg "overlay")
TRAY_MOD = None
BOT_URL = "https://t.me/kanal15_publisher_bot"


REPORT_URL = "https://storage.yandexcloud.net/kanal15-reports/in/"     # receive-only: anyone may put, nobody may read
NL = chr(10)
REPORT_WARN = NL.join([
    "Отправить журнал разработчикам «Канала 15»?",
    "",
    "Журнал помогает нам находить ошибки и понимать, что добавить в рацию. Его увидит только разработчик, "
    "через 30 дней он удаляется сам.",
    "",
    "В журнале есть:",
    "• ваши фразы в рацию — текстом (голос не отправляется);",
    "• события игры: города, штрафы, доставки;",
    "• настройки рации: микрофон, руль, версия Windows, путь к папке рации "
    "(в нём может быть имя пользователя Windows).",
    "Сохранения игры и файлы с компьютера не отправляются.",
    "",
    "Да — отправить журнал",
    "Нет — отправить без ваших фраз",
    "Отмена — ничего не отправлять"])


def _msgbox(text, title, flags):
    try:
        return ctypes.windll.user32.MessageBoxW(None, text, title, flags)    # 15.11: no MB_TOPMOST — it stole the game's focus
    except Exception:
        return 0


def send_report():
    """«Отправить журнал разработчикам…» (2026-11-06, user): a warning first (speech transcripts are in the log),
    then one click — the archive goes to the receive-only bucket. No keys in the radio: an anonymous PUT.
    Without internet: the old way — the archive in a folder + the bot chat.
    19.11: окно — собственное tkinter (MessageBoxW под pythonw+pystray зависал, кнопки мертвы);
    весь tk-код — в этом потоке (tray.py его уже запускает отдельно), внутри одного окна:
    вопрос -> прогресс -> финал. Ошибки любого шага — текстом в окне и в журнале."""
    log("журнал: показываю диалог")
    try:
        _report_dialog()
    except Exception:
        import traceback
        log("журнал: окно отправки не открылось:\n" + traceback.format_exc())
        try:
            _msgbox("Не получилось открыть окно отправки журнала. Подробности в cb_radio.log.",
                    "Канал 15", 0x30)
        except Exception:
            pass


def _report_dialog():
    """Окно «отправить журнал» (tkinter, 19.11). Состояния: 1) вопрос (Да/Нет/Отмена), 2) прогресс
    (архив -> отправка), 3) финал с номером отчёта или ошибкой + кнопка «Закрыть». Работа (make_report,
    PUT) — в рабочем потоке, UI обновляется через очередь и root.after, mainloop не блокируется."""
    import queue
    import secrets
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Канал 15 — отправить журнал")
    root.geometry("580x320")
    body = ttk.Frame(root, padding=12)
    body.pack(fill="both", expand=True)
    status = tk.StringVar(value="")
    q = queue.Queue()

    def clear():
        for w in body.winfo_children():
            w.destroy()

    def step(msg):
        status.set(msg)
        log(f"журнал: {msg}")

    def worker(hide_speech):
        try:
            z = make_report(show=False, hide_speech=hide_speech)
        except Exception as e:
            q.put(("fail", e, None))
            return
        q.put(("made", None, z))
        rid = f"{datetime.now():%Y%m%d-%H%M%S}_{BUILD_NAME or VARIANT or 'public'}_{secrets.token_hex(3)}"
        log(f"журнал: отправляю {rid}")
        try:
            rk = _report_key()
            if not rk:
                raise RuntimeError("нет ключа отправки")
            _s3_put_signed("kanal15-reports", f"in/{rid}.zip", z.read_bytes(), rk[0], rk[1])
        except Exception as e:
            q.put(("fail", e, z))
            return
        q.put(("sent", rid, z))
        try:
            z.unlink()      # 29.11 (аудит B.22): отправленный архив с диска убираем (не копим в reports/)
        except OSError:
            pass

    def poll():
        try:
            kind, payload, z = q.get_nowait()
        except queue.Empty:
            root.after(100, poll)
            return
        if kind == "made":
            step("Отправляю (может занять до минуты на медленной сети)…")
            root.after(100, poll)
        elif kind == "sent":
            num = payload.split("_")[-1]
            step(f"Журнал отправлен. Номер отчёта: {num}")
            log(f"журнал отправлен разработчикам: {payload}")
            ttk.Button(body, text="Закрыть", command=root.destroy).pack(pady=8)
        else:
            log(f"журнал не отправился: {payload!r}")
            if z is not None:
                step(f"Не получилось: {payload!r}"[:300] + "\n\nАрхив открыт в папке — перетащите боту @kanal15_publisher_bot.")
                try:
                    _show_report(z)
                except Exception as e2:
                    log(f"журнал: не смог показать архив: {e2!r}")
            else:
                step(f"Не получилось собрать архив: {payload!r}"[:300] +
                     "\n\nПопробуйте ещё раз или напишите боту @kanal15_publisher_bot.")
            ttk.Button(body, text="Закрыть", command=root.destroy).pack(pady=8)

    def choose(hide_speech):
        clear()
        step("Собираю архив…")
        pb = ttk.Progressbar(body, mode="indeterminate", length=520)
        pb.pack(pady=12)
        pb.start(12)
        ttk.Label(body, textvariable=status, wraplength=520).pack(anchor="w")
        threading.Thread(target=worker, args=(hide_speech,), daemon=True).start()
        root.after(100, poll)

    ttk.Label(body, text=REPORT_WARN, wraplength=540, justify="left").pack(anchor="w")
    btns = ttk.Frame(body)
    btns.pack(fill="x", pady=12)
    ttk.Button(btns, text="Да — отправить журнал", command=lambda: choose(False)).pack(side="left")
    ttk.Button(btns, text="Нет — без моих фраз", command=lambda: choose(True)).pack(side="left", padx=8)
    ttk.Button(btns, text="Отмена", command=root.destroy).pack(side="right")
    root.mainloop()

def _report_key():
    """The upload-only key (service account kanal15-reporter: may only PUT into kanal15-reports/in/, can't read,
    list or delete). In a build it sits in the tainik (phrases/x.dat), at the developer's — report_key.txt."""
    rk = (SECRETS or {}).get("rk")
    if rk:
        return rk
    try:
        ls = [x.strip() for x in (ROOT / "report_key.txt").read_text(encoding="utf-8-sig").splitlines() if x.strip()]
        return ls[:2] if len(ls) >= 2 else None
    except OSError:
        return None


def _s3_put_signed(bucket, key, data, kid, secret, ctype="application/zip"):
    """PUT one object to Yandex Object Storage, AWS Signature V4, standard library only."""
    import datetime as _dt
    import hashlib
    import hmac
    import urllib.parse
    import urllib.request
    host, region = "storage.yandexcloud.net", "ru-central1"
    now = _dt.datetime.now(_dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    ph = hashlib.sha256(data).hexdigest()
    hdr = {"host": host, "x-amz-content-sha256": ph, "x-amz-date": amz, "content-type": ctype}
    uri = "/" + bucket + "/" + urllib.parse.quote(key, safe="/~")
    signed = ";".join(sorted(hdr))
    canon = NL.join(["PUT", uri, "", "".join(f"{k}:{hdr[k]}{NL}" for k in sorted(hdr)), signed, ph])
    scope = f"{day}/{region}/s3/aws4_request"
    sts = NL.join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = hmac.new(("AWS4" + secret).encode(), day.encode(), hashlib.sha256).digest()
    for part in (region, "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    hdr["authorization"] = f"AWS4-HMAC-SHA256 Credential={kid}/{scope}, SignedHeaders={signed}, Signature={sig}"
    req = urllib.request.Request(f"https://{host}{uri}", data=data, method="PUT",
                                 headers={k2: v for k2, v in hdr.items() if k2 != "host"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status


def _show_report(z):
    import subprocess
    subprocess.Popen(["explorer", f"/select,{z}"])
    os.startfile(BOT_URL)


# 29.11 (предрелизный аудит A.14): дубль _hide_speech удалён — маскировка слов игрока («тангента: «…»»
# и «заметка записана …: «…»») живёт в report_log.py (mask_speech / pick_log_fragment), одна на всех.


# REPORT-SEC-1 (ревизия v1.41): диагностический ZIP уходил человеку в чат — config.json попадал
# целиком и тянул за собой convoy.pin и любые будущие секреты. Ключи, похожие на секретные, гасим.
_SECRET_KEY = re.compile(r"pin|token|secret|password|passwd|key", re.IGNORECASE)
_SECRET_LINE = re.compile(
    r'(?i)("(?:[^"]*?(?:pin|token|secret|password|passwd|key)[^"]*?)"\s*:\s*)"[^"]*"'
    r'|(\b[\w.-]*(?:pin|token|secret|password|passwd|key)[\w.-]*\s*[=:]\s*)([^\s,;]+)')


def _redact_json(obj):
    """-> копия obj, где значения ключей с подстроками pin/token/secret/password/key (любой регистр) —
    '<redacted>'. Структура и прочие значения не тронуты."""
    if isinstance(obj, dict):
        return {k: ("<redacted>" if _SECRET_KEY.search(str(k)) else _redact_json(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_json(v) for v in obj]
    return obj


def _redact_secrets(data, name):
    """JSON-файлы чистятся рекурсивно (читаемость структуры сохраняется); логи и прочее — построчным
    regex вида \"pin\": \"…\" / pin=… . Не-JSON / битое — без изменений."""
    if name.endswith(".json"):
        try:
            obj = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            pass
        else:
            return json.dumps(_redact_json(obj), ensure_ascii=False, indent=1).encode("utf-8")

    def _repl(m):
        if m.group(1):
            return m.group(1) + '"<redacted>"'
        return m.group(2) + "<redacted>"

    return _SECRET_LINE.sub(_repl, data.decode("utf-8", "replace")).encode("utf-8")


def make_report(show=True, hide_speech=False):
    """«Сообщить о проблеме» (2026-11-05): журналы и версия в один zip, показать его в папке и открыть чат
    с ботом. Ничего не отправляется само: человек сам перетаскивает файл в чат."""
    import platform
    import subprocess
    import zipfile
    out = ROOT / "reports"
    try:
        out.mkdir(exist_ok=True)
    except OSError:
        # установка в защищённую папку (нет прав на запись) — архив собираем в %TEMP% (19.11:
        # иначе PermissionError уходил в tray-хук молча, «Да» в диалоге ничего не делала)
        out = Path(os.environ.get("TEMP") or ".") / "kanal15-reports"
        out.mkdir(exist_ok=True)
    z = out / f"Kanal15-report-{datetime.now():%Y%m%d-%H%M%S}.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("cb_radio.log", "cb_radio_errors.log", "crash.log", "update/update.log", "update/applied.json", "version.json",
                     "config.json", "install.json"):
            p = ROOT / name
            if p.exists():
                data = p.read_bytes()
                data = _redact_secrets(data, name)               # REPORT-SEC-1: pin/token/secret/key → <redacted>
                if name == "cb_radio.log":
                    data = pick_log_fragment(data, hide_speech)     # свежий хвост в хронологии (report_log.py, P0-3)
                elif name == "cb_radio_errors.log" and hide_speech:
                    data = mask_speech(data)      # в ошибках тоже бывают слова игрока (intent, понимание речи)
                zf.writestr(name, data)
        zf.writestr("about.json", json.dumps({"version": VERSION, "date": VERSION_DATE, "build": BUILD_NAME,
                                              "speech_hidden": bool(hide_speech),
                                              "windows": platform.platform(), "created": datetime.now().isoformat()},
                                             ensure_ascii=False, indent=1))
    log(f"отчёт о проблеме собран: {z}")
    if show:
        _show_report(z)
    return z
_HINTED = set()
_HINT_NOBODY = [-1e9]      # последний показ подсказки «рядом никого» (троттлинг 3 мин, 15.11)


def hint(kind, text):
    """A Windows notification from the tray icon, once per session per kind (it does not take focus from the
    game). For «I press the key and nobody answers» (2026-11-05, Kirill): the reason is said, not guessed.
    15.11 (стрим): «рядом никого нет» уходило в оверлей трижды за 70 с — не чаще раза в 3 минуты."""
    if kind == "nobody" and time.monotonic() - _HINT_NOBODY[0] < 180:
        return
    if kind == "nobody":
        _HINT_NOBODY[0] = time.monotonic()
    log(f"подсказка: {text}")
    if kind in _HINTED or not TRAY_MOD:
        return
    _HINTED.add(kind)
    TRAY_MOD.notify(text)


try:
    _V = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
    VERSION, VERSION_DATE = _V["version"], _V["date"]
except Exception:
    VERSION, VERSION_DATE = "?", ""


def _report_prev_crash():
    """11.11 (разбор стрима 2.1а): если crash.log вырос с прошлого запуска — одна строка
    «прошлый сеанс завершился падением» в cb_radio.log и cb_radio_errors.log (канал ОШИБКА).
    Нативный краш (winmm и т.п.) молча убивал процесс — в журналах не было и следа."""
    cf = ROOT / "crash.log"
    if not cf.exists():
        return
    size = cf.stat().st_size
    marker = ROOT / "crash_seen.json"
    seen = 0
    try:
        seen = int(json.loads(marker.read_text(encoding="utf-8")).get("size", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if size < seen:                            # crash.log куда-то обрезали — считаем заново
        seen = 0
    if size > seen:
        tail = ""
        try:
            with open(cf, "rb") as f:
                f.seek(seen)
                tail = f.read().decode("utf-8", "replace")
        except OSError:
            pass
        # faulthandler при краше всегда пишет заголовок «Windows fatal exception» —
        # рост crash.log без него (обрезка, ротация) тревоги не заслуживает
        m = re.findall(r"Windows fatal exception: code 0x[0-9a-fA-F]+", tail)
        if m:
            what = m[-1].replace("Windows fatal exception: ", "")
            log(f"прошлый сеанс завершился падением ({what}) — подробности в crash.log", ch="ОШИБКА")
    try:
        marker.write_text(json.dumps({"size": size}), encoding="utf-8")
    except OSError:
        pass


def _is_stream_buh(kind):
    """03.12 (разбор стрима #22): голосовая бухгалтерия режима стрима? Чистый предикат для чистки
    buh_q/net_q при выключении режима: приветствие/новости/зрители/чат/подписчики/superchat/питчи.
    Обычные голосовые (штрафы) и «donation» (отложенный донат) — НЕ стрим-бухгалтерия, не трогаем."""
    return kind in ("stream_greet", "stream_news", "subs", "superchat") \
        or kind.startswith(("viewers__", "chat__", "donate_pitch__"))


def _net_first_polls(t0):
    """Первые слоты опросов сетевого потока ОТНОСИТЕЛЬНО t0 (monotonic). 16.12 (стрим #27): раньше
    стояли абсолютные константы 60.0/90.0/... — на Windows monotonic() = аптайм в тысячах секунд,
    и на первой же итерации chat/subs/pitch залпом били по старому viewers_state.json ДО session_start."""
    return {"viewers": t0 + 60.0, "chat": t0 + 90.0, "subs": t0 + 120.0, "sc": t0 + 150.0,
            "pitch": t0 + 200.0, "don": t0 + 60.0}


# 16.12 (стрим #27, ложный пост в 1798 м): бытовые «камеры» — «не будешь беспокоиться за камеры»,
# «веб-камера» — не предупреждение о полиции на трассе
# 16.12 (ревью gpt-6.3-astra, MINOR): тревожные стемы привязаны к «камер» и отсечены прямыми
# словами про полицию — иначе глушилось настоящее предупреждение («Не переживай, впереди полиция!»)
_POLICE_BYTOVOE_RE = re.compile(r"веб ?камер")            # веб-камера — всегда бытовой контекст
_POLICE_BYTOVOE_CARE_RE = re.compile(r"беспоко|пережива|волнуе")
_POLICE_WORDS_RE = re.compile(r"полици|мент|дпс|гаи|полосат|патрул")


def _police_bytovoe(text):
    """True — «камеры» в бытовом/тревожном контексте (забота, веб-камера), а не радары на дороге:
    метку на народную карту не ставим. Дорожные формы («впереди камеры», «понатыкано камер») и
    прямые предупреждения о полиции («не переживай, впереди полиция») — False."""
    import intents
    t = intents.norm(text or "")
    if _POLICE_BYTOVOE_RE.search(t):
        return True
    if "камер" not in t or not _POLICE_BYTOVOE_CARE_RE.search(t):
        return False
    return not _POLICE_WORDS_RE.search(t)


# 16.12 (стрим #27): реплики buh/stream_greet про толпу («вас очень много») при 0/None зрителях не звучат
_GREET_CROWD_RE = re.compile(r"вас.{0,40}много|посчитала вас|сч[её]ты задымились")


def _buh_greet_pool(pool):
    """reactions/buh/stream_greet минус реплики про «вас очень много» — для случаев streampeek
    viewers 0/None (первый опрос ещё не прошёл). Остаются другие реплики — берём их; весь пул
    про толпу — фильтр не применяем (лучше толпа, чем повтор/тишина)."""
    try:
        texts = [x for x in (load_phrases().get("reactions", {}).get("buh", {})
                             .get("stream_greet") or []) if isinstance(x, dict)]
    except Exception:
        return pool

    def crowd(x):
        try:
            t = str(texts[int(Path(x[1]).stem) - 1].get("text") or "")
        except (TypeError, ValueError, IndexError):
            return False
        return bool(_GREET_CROWD_RE.search(t))

    kept = [x for x in pool if not crowd(x)]
    return kept or pool


def _buh_pool(kind):
    """Пул голосовой бухгалтерии: свой kind, иначе generic. 16.12 (стрим #27): stream_greet при
    0/None зрителях (счётчик ещё не опрошен) — без реплик про толпу, если остаются другие."""
    if kind == "stream_greet":
        pool = reaction_pool("buh", "stream_greet")
        if pool and not streampeek.load_state().get("viewers"):
            pool = _buh_greet_pool(pool)
        return pool or reaction_pool("buh", "generic")
    return reaction_pool("buh", kind) or reaction_pool("buh", "generic")


def main(argv):
    global TRAY_STATE, OVERLAY, GUEST_HOOK, DIRECTOR
    if WINDOWLESS or sys.stderr is None:      # 20.11 (стрим #11): print в умирающую консоль ронял рацию
        try:                                  # (OSError 22 на print) — под pythonw/закрытом окне все
            sys.stdout = open(os.devnull, "w")   # print'ы глушим devnull'ом, журнал — файлом
            sys.stderr = open(os.devnull, "w")   # 29.11: признак «нет консоли» — WINDOWLESS (модульный), см. аудит B.1
        except OSError:
            pass
    try:                                      # native crashes (audio / whisper / joystick DLLs) -> crash.log
        import faulthandler
        faulthandler.enable(open(ROOT / "crash.log", "a", encoding="utf-8"), all_threads=True)
    except Exception:
        pass
    try:
        _report_prev_crash()
    except Exception:
        pass
    import ads          # 16.12 (ревью gpt-6.3-astra, CRITICAL): БЕЗУСЛОВНО — buh_q главного цикла
                         # держит ads.is_playing(); при ads_pilot=False (публичный дефолт) условные
                         # import ads внутри веток не выполнялись -> UnboundLocalError каждую секунду
    cfg = load_cfg()
    load_variant(cfg)
    if VARIANT:
        log(f"вариант обращений: {VARIANT} ({len(HANDLE_LINES)} реплик с именем)")
    PLAYER.cfg = cfg
    if "--devices" in argv:
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                print(i, d["name"])
        return
    if "--ptt-test" in argv:
        return ptt_test()
    if "--selftest" in argv:
        return selftest()
    if "--guest" in argv:                     # «онлайн-конвой»: эта рация — гость (тонкий клиент хозяина)
        import convoy
        i = argv.index("--guest")
        nxt = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else None
        ap = nxt or (convoy.convoy_cfg(load_cfg()).get("host"))   # без аргумента — convoy.host из config (pin там же)
        pin = None
        if "--pin" in argv:                                       # --pin …: однокнопочный cmd гостя без правки config
            j = argv.index("--pin")
            pin = argv[j + 1] if j + 1 < len(argv) and not argv[j + 1].startswith("--") else ""
        return convoy.guest_main(sys.modules[__name__], ap, pin=pin)
    if not all_phrases():
        sys.exit(f"нет фраз в {AUDIO} — сначала tools\\gen_eleven.py level3")
    if "--listen" in argv:
        # --listen [actor ...]: only items of these actors (scenes where they speak too)
        who = [a for a in argv if not a.startswith("--")]
        for p in all_phrases():
            if who and not set(who) & set(actors_of(p)):
                continue
            try:
                print(p)
            except (OSError, ValueError, AttributeError):   # 11.11: без консоли (pythonw/закрытый stdout) --listen не должен падать
                log(p)
            PLAYER.item(p)
            time.sleep(0.6)
        return
    # 18.12: AI Director (Ступень 1) — только под пилотами; состояние в отдельном director_state.json
    DIRECTOR = None
    return_back_pending = False
    last_director_tick = 0.0
    last_director_touch = 0.0
    if cfg.get("director_pilot") or cfg.get("return_back_pilot"):
        try:
            import director as director_mod
            DIRECTOR = director_mod.Director(ROOT, log=log)
            if cfg.get("return_back_pilot"):
                tier = DIRECTOR.check_return()
                return_back_pending = bool(tier)
                if tier:
                    log(f"режиссёр: возвращение после отсутствия ({tier}) — ждём свободный тик езды")
            log(f"режиссёр: подключён (director_pilot={bool(cfg.get('director_pilot'))}, "
                f"return_back_pilot={bool(cfg.get('return_back_pilot'))})")
        except Exception as e:
            DIRECTOR = None
            return_back_pending = False
            log(f"режиссёр не подключился: {e!r}")
    if cfg.get("semantic_intent_pilot"):
        try:
            import intent_semantic
            if intent_semantic.available():
                log("семантика: подключена (rubert-tiny2-int8)")
            else:
                log("семантика: недоступна (см. semantic_fallback.log)")
        except Exception:
            log("семантика: недоступна (см. semantic_fallback.log)")
    deck = Deck()
    if "--now" in argv:
        p = deck.draw()
        log(f"эфир: {p}")
        if p:
            PLAYER.item(p)
        return

    _lock = single_instance(cfg["lock_port"], quit_only="--quit" in argv, takeover="--takeover" in argv)  # noqa: F841 (held for the process lifetime)
    ov = cfg.get("overlay") or {}
    ov_port = int(ov.get("port", 47823))

    def overlay_set(on):
        """Stream overlay for OBS (browser source, localhost only). OFF by default; tray toggles it, choice saved.
        29.11 (аудит B.2): ветки вкл/выкл разведены — раньше при on=False оверлей никогда не выключался;
        cfg обновляем и в памяти, и на диске (атомарно). Вызывается только из главного цикла/старта."""
        global OVERLAY
        try:
            import overlay as overlay_mod
            if on:
                # subtitle journal for shorts (subs/<date>.jsonl): only the author's radio run from source,
                # never in players' builds (config "subs_journal" overrides)
                jr = ROOT / "subs" if cfg.get("subs_journal", not BUILD_NAME and not getattr(sys, "frozen", False)) else None
                OVERLAY = overlay_mod if overlay_mod.start(ov_port, PHRASES_JSON, BUILD_NAME or VARIANT, log, jr) else None
                if OVERLAY:
                    OVERLAY.add_texts(secret_texts())
                else:
                    log("оверлей для стрима: не запустился")
            else:
                OVERLAY = None
                overlay_mod.stop()
                log("оверлей для стрима: выключен")
        except Exception as e:
            OVERLAY = None
            log(f"оверлей для стрима не запустился: {e!r}")
        cfg["overlay"] = {"enabled": bool(OVERLAY), "port": ov_port}     # и в памяти, и на диске
        try:                                  # remember the choice (other settings untouched)
            update_cfg(lambda cur: cur.__setitem__("overlay", dict(cfg["overlay"])))
        except Exception as e:
            log(f"настройки не сохранились: {e!r}")

    if ov.get("enabled", False):
        overlay_set(True)
    tray = None
    if "--console" not in argv:               # the radio's icon by the clock instead of a console window
        try:
            import tray as tray_mod
            names = {k: a.get("name", k) for k, a in load_phrases()["actors"].items()}
            if tray_mod.start(cfg, CFG_FILE, LOG_FILE, ROOT, names, VERSION):
                tray, TRAY_STATE = tray_mod, tray_mod.STATE
                globals()["TRAY_MOD"] = tray_mod
                log("значок в трее: включён")
            else:
                log("значок в трее не запустился: нет pystray")
        except Exception as e:
            log(f"значок в трее не запустился: {e!r}")
        if not tray and WINDOWLESS:           # windowless and no icon: at least tell how to switch it off
            ctypes.windll.user32.MessageBoxW(
                None, "Значок рации возле часов не появился, но эфир работает.\n\nВыключить «Канал 15»: ярлык "
                      "«Выключить Канал 15» в меню «Пуск» или ещё раз ярлык «Канал 15».", "Канал 15", 0x40)
    game = Game()
    PLAYER.game = game
    import gamecheck
    GSEEN = {"next": 0.0, "since": None, "diag": None, "dir": None}
    if tray:
        def plugin_install():
            src = ROOT / "installer" / "plugins" / gamecheck.PLUGIN
            if not GSEEN["dir"]:
                ok, text = False, "Сначала запустите игру — рация найдёт её папку."
            elif not src.exists():
                ok, text = False, "Файла плагина нет в папке рации. Запустите установщик ещё раз."
            else:
                ok, text = gamecheck.fix(src, src.parent / "vc", GSEEN["dir"])
                if ok:
                    GSEEN.update(since=None, diag=None)      # look again after the game restart
            log(f"плагин из меню: {text}")
            tray.notify(text)
        tray.HOOKS.update(plugin_needed=lambda: gamecheck.needs_fix(GSEEN["dir"]), plugin_install=plugin_install)

        # 1.27: rebind PTT from the tray menu (for players without a wheel who missed the installer step)
        # 1.28: any device, any moment — mouse buttons too, and the new button works at once (no radio restart)
        # 21.11: раньше тело диалога исполнялось прямо в callback'е pystray (поток его message-loop) —
        # при ImportError tkinter в собранном exe (radio.spec его исключал) это была молчаливая смерть:
        # меню закрывалось, окна нет. По образцу 19.11 («Отправить журнал») диалог гоним в свой поток,
        # а весь body накрыт try/except: любая ошибка — в журнал и уведомление, «ничего не произошло» не бывает.
        def ptt_rebind():
            try:
                ptt_rebind_dialog()
            except Exception as e:
                import traceback
                log(f"переназначение кнопки: окно не открылось {e!r}", tb=traceback.format_exc())
                tray.notify("Окно переназначения не открылось. Подробности в журнале эфира.")

        def ptt_rebind_dialog():
            import queue
            import tkinter as tk
            from tkinter import ttk
            root = tk.Tk()
            root.title("Переназначить кнопку рации")
            root.geometry("400x240")
            root.resizable(False, False)
            tk.Label(root, text="Нажмите нужную кнопку на руле, геймпаде,\nклавиатуре или мыши.", font=("Segoe UI", 10)).pack(pady=15)
            status = tk.Label(root, text=f"Сейчас: {ptt.describe()}\nЖду нажатия…", font=("Segoe UI", 11, "bold"), fg="#333")
            status.pack(pady=10)
            result = {"ptt": None, "base": {}, "listeners": [], "stopped": False}
            ev_q = queue.Queue()     # 29.11 (аудит A.9): события из потоков pynput — только сюда, Tk трогает poll_buttons

            def cleanup():
                result["stopped"] = True
                for li in result["listeners"]:
                    try:
                        li.stop()
                    except Exception:
                        pass
                try:
                    root.destroy()
                except Exception:
                    pass

            root.protocol("WM_DELETE_WINDOW", cleanup)   # 29.11 (аудит A.9): [X] — слушатели останавливаем, не течём

            def got(value, text):
                result["ptt"] = value
                for li in result["listeners"]:        # enough: later presses must not overwrite the result
                    try:
                        li.stop()
                    except Exception:
                        pass
                status.config(text=f"✔ {text}", fg="#2e7d32")
                root.after(1200, root.destroy)        # let the user see what got assigned

            btn_frame = tk.Frame(root)
            btn_frame.pack(pady=15)
            # 04.12: USB-тангента (кнопка в цепи микрофона) не даёт событий — выбирается явной кнопкой
            ttk.Button(btn_frame, text="USB-тангента (микрофон)",
                       command=lambda: got(("mic_gate", 0), "USB-тангента (по микрофону)")).pack(side="left", padx=6)
            ttk.Button(btn_frame, text="Отмена", command=cleanup).pack(side="left", padx=6)

            def poll_buttons():
                if result["ptt"] or result["stopped"] or not root.winfo_exists():
                    return
                try:
                    now = _winmm_buttons(mm, result["base"])
                except Exception:
                    now = {}
                for j, (name, b) in now.items():
                    pressed = b & ~result["base"].get(j, (name, 0))[1]
                    if pressed:
                        num = (pressed & -pressed).bit_length() - 1
                        got((name, num), f"{name}, кнопка {num}")
                        return
                # 29.11 (аудит A.9): клавиатура/мышь — разбираем очередь событий; Tk-виджеты из потоков pynput не трогаем
                while True:
                    try:
                        kind, name, extra = ev_q.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "mouse":
                        try:
                            if root.winfo_containing(extra[0], extra[1]) is not None:
                                continue    # a click on this very dialog (e.g. «Отмена») must not become the button
                        except Exception:
                            pass
                    got((kind, name), f"клавиша {name}" if kind == "keyboard" else f"мышь: {name}")
                    return
                root.after(40, poll_buttons)

            def kb_release(key):
                if result["ptt"] or result["stopped"]:
                    return
                try:
                    name = _input_name(key)
                    # 29.11 (русская раскладка): букву любой раскладки сохраняем каноническим латинским
                    # именем физической клавиши («м»/«v» -> "v") — config.json не зависит от раскладки;
                    # старые конфиги с «м» продолжают работать через таблицу _RU_VK в _vk_of_name
                    vk = _vk_of_name(name)
                    if vk is not None and 0x41 <= vk <= 0x5A:
                        name = chr(vk).lower()
                    ev_q.put(("keyboard", name, None))
                except Exception as e:
                    import traceback
                    log(f"ошибка обработки клавиши: {e!r}", tb=traceback.format_exc())

            def ms_click(x, y, button, pressed):
                if not pressed or result["ptt"] or result["stopped"]:
                    return
                try:
                    ev_q.put(("mouse", _input_name(button), (x, y)))
                except Exception as e:
                    import traceback
                    log(f"ошибка обработки мыши: {e!r}", tb=traceback.format_exc())

            try:
                # 06.12: единый хэндл с сигнатурами; разовый joyConfigChanged(0) убран и здесь —
                # перечисление видит текущие устройства без переинициализации winmm (краш 0xc0000374)
                mm = _winmm_dll()
                result["base"] = _winmm_buttons(mm)
                log(f"переназначение кнопки: найдено устройств {len(result['base'])}")
            except Exception as e:
                mm = None
                log(f"переназначение кнопки: ошибка опроса джойстиков {e!r}")

            try:
                from pynput import keyboard, mouse
                for li in (keyboard.Listener(on_press=lambda k: None, on_release=kb_release),
                           mouse.Listener(on_click=ms_click)):
                    li.start()
                    result["listeners"].append(li)
                log("переназначение кнопки: слушатели клавиатуры и мыши запущены")
            except Exception as e:
                log(f"переназначение кнопки: pynput не работает {e!r}")

            poll_buttons()
            root.mainloop()

            if result["ptt"]:
                try:
                    if result["ptt"][0] == "mic_gate":
                        # 04.12: USB-тангента — backend mic_gate (по сигналу микрофона), кнопка условная
                        new_ptt = {"device": "mic_gate", "button": 0, "backend": "mic_gate"}
                    else:
                        new_ptt = {"device": result["ptt"][0], "button": result["ptt"][1]}
                    cfg["ptt"] = new_ptt
                    update_cfg(lambda cur: cur.__setitem__("ptt", new_ptt))   # атомарно + .bak
                    log(f"кнопка рации переназначена: {result['ptt']}")
                    ptt.want_rebind = cfg["ptt"]        # applied by the very next poll() — restart not needed
                    if result["ptt"][0] == "mic_gate":
                        tray.notify("Кнопка рации: USB-тангента (по микрофону).\nЖмите её в эфире — перезапуск не нужен.")
                    else:
                        tray.notify(f"Кнопка рации: {result['ptt'][0]}, {result['ptt'][1]}.\nЖмите её в эфире — перезапуск не нужен.")
                except Exception as e:
                    log(f"кнопка рации: не удалось сохранить {e!r}")
                    tray.notify(f"Не удалось сохранить настройку ({e})")
        tray.HOOKS["ptt_rebind"] = ptt_rebind
        tray.HOOKS["ptt_now"] = lambda: ptt.describe()        # меню значка: строка «Кнопка рации: …»

        # 1.13: the game runs as administrator (many repacks mark it so) -> Windows keeps the radio away
        def admin_fix():
            ok, text = gamecheck.clear_admin_flags()
            log(f"снять «от администратора» из меню: {text}")
            if ok:
                GSEEN.update(since=None, diag=None)
            tray.notify(text)

        def admin_restart():
            if getattr(sys, "frozen", False):
                exe, params = sys.executable, "--takeover"
            else:
                exe, params = sys.executable, f'"{Path(__file__).resolve()}" --takeover'
            ok, why = gamecheck.run_as_admin(exe, params, wait=False)
            log(f"перезапуск рации с правами администратора: {ok} {why or ''}")
            if ok:
                QUIT_REQ["why"] = "для перезапуска с правами администратора"
            else:
                tray.notify("Рация не перезапущена: Windows не дала прав администратора." if why == "cancelled"
                            else f"Рация не перезапущена ({why}).")

        def admin_state():
            if GSEEN["diag"] != "admin":
                return None
            return "flag" if gamecheck.admin_flags() else ("restart" if not gamecheck.is_admin() else None)
        tray.HOOKS.update(admin_state=admin_state, admin_fix=admin_fix, admin_restart=admin_restart)
    global SECRETS
    if _tainik:
        # 29.11 (аудит B.18): загрузка секретов и add_secrets — ДО создания Ears: фоновый _worker
        # распознавания читает INTENTS/_NAME_STEMS, и мутировать их после старта потока — гонка
        try:
            import intents as _intents
            SECRETS = _tainik.load(ROOT / "phrases")
            SECRET_KINDS.update(_tainik.kinds(SECRETS))
            _intents.add_secrets(SECRETS.get("intents"))
            if OVERLAY:
                OVERLAY.add_texts(secret_texts())
        except Exception as e:
            log(f"секреты: {e!r}")
    ptt = PTT(cfg)
    PLAYER.ptt = ptt            # poll() сам смотрит self.ok — так переназначение из меню (1.28) оживляет тангенту сразу
    op = None                   # Operator ниже; ensure_ears() дергается из главного цикла, к тому моменту op уже есть
    ears = [Ears(cfg) if ptt.ok else None]
    ptt.ears = ears[0] if ears[0] and ears[0].ok else None

    def on_silent(name):
        import mic
        hint("mic_silent", mic.privacy_blocked() or f"Рация не слышит микрофон «{name}» (полная тишина). "
             "Правый клик по значку рации → Микрофон → выберите другой.")

    def register_mic_hooks():
        if not tray:
            return
        import mic as mic_mod

        def mic_set(name):
            with ears[0]._open_lock:
                if not ears[0].open(name):
                    return
                # под _open_lock: next_ears_watch в главном цикле тоже открывает через _open_lock —
                # watchdog не успеет переоткрыть СТАРЫЙ микрофон до записи нового имени в cfg
                cfg.setdefault("mic", {})["device"] = name
            if not ears[0].ok:            # no microphone at start: the recogniser starts now
                import threading
                ears[0].ok = True
                ears[0].want_model = threading.Event()
                threading.Thread(target=ears[0]._worker, args=((cfg.get("mic") or {}).get("model", "small"),),
                                 daemon=True).start()
            ptt.ears = ears[0]
            op.ears = ears[0]
            try:
                update_cfg(lambda cur: cur.setdefault("mic", {}).__setitem__("device", name))  # 29.11: атомарно
            except Exception as e:
                log(f"настройки не сохранились: {e!r}")
            ears[0].last_info = "микрофон сменён — нажмите тангенту и скажите что-нибудь"
        tray.HOOKS.update(mics=lambda: [n for _, n in mic_mod.inputs(sd)], mic_now=lambda: ears[0].dev_name,
                          mic_info=lambda: ears[0].last_info, mic_set=mic_set)

    def ensure_ears():
        """1.28: меню «переназначить кнопку» может дать рации кнопку, которой не было на старте, — микрофон просыпается."""
        if ears[0] is None and ptt.ok:
            ears[0] = Ears(cfg)
            ears[0].on_silent = on_silent
            ptt.ears = ears[0] if ears[0].ok else None
            if op is not None:
                op.ears = ears[0]
            register_mic_hooks()
            log(f"микрофон подключён к тангенте: {ears[0].dev_name}")

    ptt.on_rebind = ensure_ears
    if ears[0]:
        ears[0].on_silent = on_silent
        register_mic_hooks()
    elif tray:
        tray.HOOKS.update(mic_now=lambda: "кнопка рации не найдена — запустите установщик ещё раз")
    op = Operator(deck, ptt.ears)
    world = None
    if (cfg.get("world") or {}).get("enabled", True):
        try:
            import world as world_mod
            acts = load_phrases()["actors"]
            world = world_mod.World(cfg, acts)
            if world.ok:
                PLAYER.world = world
                deck.allowed = set()
                try:                                     # your company + the freight market, from your save
                    import company as company_mod
                    world.company = company_mod.Company(log=log)
                except Exception as e:
                    log(f"компания: не подключилась ({e!r})")
                log(f"живая трасса: {len(world.cities)} городов, {len(world.drivers)} водителей в рейсах, "
                    f"радиус рации {world.range / 1000:.1f} км")
            else:
                world = None
                log("живая трасса выключена: нет map/cities_full.json — все говорят как раньше")
        except Exception as e:
            world = None
            log(f"живая трасса не запустилась: {e!r}")
    global BONDS
    try:                                      # 2026-11-06: friendship & mood (bonds.py)
        import bonds as bonds_mod
        BONDS = bonds_mod.Bonds(ROOT / "bonds.json", PHRASES_JSON, log)
        if world:
            BONDS.seed(world.met)
            BONDS.set_world(world.game_min, world.night_now(), False)
        lv = [BONDS.level(k) for k in BONDS.st]
        log(f"дружба: водителей {len(lv)} — знакомых {lv.count(1)}, приятелей {lv.count(2)}, друзей {lv.count(3)}")
    except Exception as e:
        BONDS = None
        log(f"дружба не подключилась: {e!r}")
    global QUEST_ST
    QUEST_ST = quest_st_load()                   # «передай»/«не спишь?»: поручение и служебные дни (11.11)
    if QUEST_ST.get("errand"):
        log(f"поручение активно: {QUEST_ST['errand']['from']} -> {QUEST_ST['errand']['to']}")
    try:                                         # 29.11 (аудит B.19): закрытая свадьба Витьки — из
        _vw_done = int(QUEST_ST.get("vityok_wedding", 0) or 0) >= 8   # quest_state.json, иначе после
    except (TypeError, ValueError):              # перезапуска паничные singles возвращались в колоду
        _vw_done = False
    if _vw_done:
        VITYOK_WEDDING_DONE[0] = True
        log("арка Витьки закрыта ранее (quest_state): паничные реплики в колоду не возвращаются")
    upd = None
    try:                                      # 2026-11-05: quiet background updates (updater.py, launcher.py)
        import updater as updater_mod
        upd = updater_mod.Updater(ROOT, cfg, VERSION, log=log, notify=(tray.notify if tray else None))
        upd.start()
        if tray:
            def upd_check():
                import threading

                def run():
                    tray.notify("Обновления: " + upd.check())
                threading.Thread(target=run, daemon=True).start()

            def upd_auto():
                upd.auto = not upd.auto
                try:
                    update_cfg(lambda cur: cur.setdefault("update", {}).__setitem__("auto", upd.auto))  # 29.11: атомарно
                except Exception:
                    pass

            def upd_install_run():
                # 21.11: «обновление в один клик» — установщик уже скачан и сверен по sha256 (updater.py)
                path = getattr(upd, "installer_file", None)
                if not path:
                    return
                log(f"обновления: запуск установщика {path.name}")
                try:
                    os.startfile(str(path))
                except OSError:
                    return
                TRAY_STATE["quit"] = True                 # как «Выключить рацию»: мир сохранится и процесс уйдёт
                QUIT_REQ["why"] = "установка обновления"
                threading.Timer(4.0, _flush_and_exit, (0,)).start()   # 29.11 (аудит A.15): флаш журнала перед выходом

            def upd_install_open():
                url = getattr(upd, "installer_url", None)
                if not url:
                    return
                try:
                    import webbrowser
                    webbrowser.open(url)
                except Exception:
                    pass
            tray.HOOKS.update(report=send_report)
            tray.HOOKS["log"] = log      # 19.11: трей пишет ошибки hook'ов в журнал рации
            tray.HOOKS.update(upd_status=lambda: upd.status, upd_check=upd_check, upd_auto=upd_auto,
                              upd_auto_on=lambda: upd.auto, upd_enabled=lambda: upd.enabled,
                              upd_inst_ready=lambda: bool(getattr(upd, "installer_file", None)),
                              upd_inst_ver=lambda: getattr(upd, "installer_ver", None) or "",
                              upd_inst_dl=lambda: bool(getattr(upd, "need_installer", False))
                              and not getattr(upd, "installer_file", None),
                              upd_inst_run=upd_install_run, upd_inst_open=upd_install_open)
            # 29.11 (аудит B.19): «Что нового…» — локальная функция tray.changelog (проверка наличия
            # CHANGELOG.md + fallback notepad.exe), hook больше не нужен
    except Exception as e:
        log(f"обновления не подключились: {e!r}")
    log(f"папка рации: {ROOT}")               # диагностика: две копии программы в логе неотличимы иначе (Данила 08.11)
    try:
        _ap = json.loads((ROOT / "update" / "applied.json").read_text(encoding="utf-8"))
        log(f"обновления: применена версия {_ap.get('version')} (ok={_ap.get('ok')}, стартов "
            f"{_ap.get('starts', 0)})")
    except (OSError, ValueError):
        pass
    upd_ok_at = time.monotonic() + 20         # healthy for 20 s -> keep the update the launcher just applied
    air = apply_air(cfg, world, cfg.get("air", "normal"))
    log(f"эфир: {air['name']}")
    STATIC_NOW["k"] = STATIC.get(cfg.get("static", "mid"), STATIC["mid"])["k"]
    log(f"помехи: {STATIC.get(cfg.get('static', 'mid'), STATIC['mid'])['name']}")
    if tray:
        def air_set(level):
            p = apply_air(cfg, world, level)
            try:
                update_cfg(lambda cur: cur.__setitem__("air", cfg["air"]))   # 29.11: атомарно + .bak
            except Exception as e:
                log(f"настройки не сохранились: {e!r}")
            log(f"эфир: {p['name']} (из меню значка)")
        # 29.11 (аудит B.2): тумблер оверлея — через заявку в главный цикл (тред трея OVERLAY сам не трогает)
        tray.HOOKS.update(overlay_on=lambda: bool(OVERLAY), overlay_toggle=overlay_tray_toggle,
                          overlay_url=lambda: f"http://127.0.0.1:{ov_port}/")
        tray.HOOKS.update(air_levels=lambda: [(k, v["name"]) for k, v in AIR.items()],
                          air_now=lambda: cfg.get("air", "normal"), air_set=air_set)

        def static_set(level):
            level = level if level in STATIC else "mid"
            cfg["static"] = level
            STATIC_NOW["k"] = STATIC[level]["k"]
            try:
                update_cfg(lambda cur: cur.__setitem__("static", level))     # 29.11: атомарно + .bak
            except Exception as e:
                log(f"настройки не сохранились: {e!r}")
            log(f"помехи: {STATIC[level]['name']} (из меню значка)")
        tray.HOOKS.update(static_levels=lambda: [(k, v["name"]) for k, v in STATIC.items()],
                          static_now=lambda: cfg.get("static", "mid"), static_set=static_set)

        # «онлайн-конвой» (этап 1): хозяин принимает гостя — пункт меню, по умолчанию ВЫКЛ
        import convoy

        def guest_toggle():
            gport = int((cfg.get("guest") or {}).get("port", convoy.GUEST_PORT))
            on = not convoy.host_on()
            if on:
                convoy.host_start(gport, log, cfg=cfg)
            else:
                convoy.host_stop(log)
            try:
                update_cfg(lambda cur: cur.__setitem__(
                    "guest", {"port": gport, "enabled": convoy.host_on()}))   # 29.11: атомарно + .bak
            except Exception as e:
                log(f"настройки не сохранились: {e!r}")

        def guest_hook(edge):
            convoy.host_send_ptt(edge == "down")     # тангента хозяина глушит эфир у гостя

        tray.HOOKS.update(guest_on=convoy.host_on, guest_toggle=guest_toggle)
        # 24.11: тумблер «Режим стримера» в меню значка — тот же сеттер, что голосовая команда, но через
        # заявку в главный цикл (тред трея сам STREAM_ON не трогает, см. stream_tray_toggle)
        tray.HOOKS.update(stream_on=lambda: STREAM_ON[0], stream_toggle=stream_tray_toggle)

        def exit_with_game_toggle():
            cfg["exit_with_game"] = not bool(cfg.get("exit_with_game", True))
            exit_watch.gone_since = None
            try:
                update_cfg(lambda cur: cur.__setitem__("exit_with_game", cfg["exit_with_game"]))
            except Exception as e:
                log(f"настройки не сохранились: {e!r}")
            log(f"закрытие с игрой: {'вкл' if cfg['exit_with_game'] else 'выкл'} (из меню значка)")

        tray.HOOKS.update(exit_with_game_on=lambda: bool(cfg.get("exit_with_game", True)),
                          exit_with_game_toggle=exit_with_game_toggle)
    else:
        import convoy

        def guest_hook(edge):
            convoy.host_send_ptt(edge == "down")
    # 25.11 (решение Дмитрия): конвой выключен до защиты канала (ревизия v1.41 CONVOY-SEC-1) —
    # автостарт по guest.enabled убран, пункт меню тоже; обратно — вместе с TLS/пином (CONVOY_GUEST.md).
    if "--guest-host" in argv:            # приёмка этапа 1: принимать гостя без правки config (dev-флаг)
        convoy.host_start(int((cfg.get("guest") or {}).get("port", convoy.GUEST_PORT)), log, cfg=cfg)
    GUEST_HOOK = guest_hook               # PTT зовёт это на нажатие/отпускание (только когда хозяин принимает гостя)
    w_acc, w_saved = 0.0, time.monotonic()
    next_ears_watch = 0.0    # 29.11 (аудит A.8): периодическая проверка живости микрофонного потока (monotonic)
    no_game_since = None     # 29.11 (аудит A.10): игра закрыта дольше 10 с — отпускаем shared-memory view
    exit_watch = GameExitWatch()
    next_exit_probe = 0.0
    next_telem_push = 0.0        # 10 Гц push телеметрии v1 в overlay.TELEMETRY (monotonic)
    prev_wear_max = None
    prev_delivered = False
    prev_refuel = False          # v2: нарастающие фронты событий (refuel/toll/ferry/flash) — по одному срабатыванию
    prev_toll = False
    prev_ferry = False
    prev_high_beam = False
    job_t = 0.0
    raw_job_dest = ""            # 03.12 (мега-сборка): сырой id города заказа из телеметрии (для ads city_id)
    hired_seen = set(deck.st.get("hired_seen") or [])   # твои водители, о которых уже докладывали;
                                                        # запоминаются в state.json между сессиями (24.11)
    hq, last_hired = [], -1e9   # hired drivers to put on air: (due, id, "loaded"|"empty", noticed)
    deliv_pending, last_deliv = [], -1e9     # their deliveries -> the accountant's report (not more than 1 per 25 min)
    last_ads_tick = 0.0                      # 29.11 (аудит B.7): ads.tick — не чаще раза в ~1.0 с (было 20 Гц)

    def push_telemetry(now, st_now=None, force=False):
        """10 Гц push телеметрии v2 в overlay.TELEMETRY; force — вне троттлинга (старт/конец реплики из Player)."""
        nonlocal next_telem_push, prev_wear_max, prev_delivered, prev_refuel, prev_toll, prev_ferry, prev_high_beam
        if not OVERLAY:
            return
        if not force and now < next_telem_push:
            return
        next_telem_push = now + 0.1
        st_val = st_now if st_now is not None else game.state(cfg["require_engine_on"])
        if st_val == "no_game":
            t = {}
            prev_wear_max = None
            prev_delivered = False
            prev_refuel = prev_toll = prev_ferry = prev_high_beam = False
            spd = 0.0
            lights_high_now = bool(game.lights_high())
        else:
            try:
                t = fines.truck_telemetry()
            except Exception:
                t = {}
            if t:       # 18.12 (Испытатель): транзиентный сбой truck_telemetry()=={} не сбрасывает prev_* и не дублирует события
                wear = t.get("wear_max")
                if prev_wear_max is not None and wear is not None and wear - prev_wear_max > 0.005:
                    OVERLAY.telemetry_event("bump")
                if prev_wear_max is not None and wear is not None and prev_wear_max - wear > 0.05:
                    OVERLAY.telemetry_event("repair")
                if wear is not None:
                    prev_wear_max = wear
                deliv = bool(t.get("job_delivered", False))
                if deliv and not prev_delivered:
                    OVERLAY.telemetry_event("delivered")
                prev_delivered = deliv
                refuel = bool(t.get("refuel_ev", False))
                if refuel and not prev_refuel:
                    OVERLAY.telemetry_event("refuel")
                prev_refuel = refuel
                toll = bool(t.get("toll_ev", False))
                if toll and not prev_toll:
                    OVERLAY.telemetry_event("toll")
                prev_toll = toll
                ferry = bool(t.get("ferry_ev", False))
                if ferry and not prev_ferry:
                    OVERLAY.telemetry_event("ferry")
                prev_ferry = ferry
            lights_high_now = bool(game.lights_high() or t.get("lights_high", False))
            if lights_high_now and not prev_high_beam:
                OVERLAY.telemetry_event("flash")
            prev_high_beam = lights_high_now
            spd = t["speed_kmh"] if "speed_kmh" in t else (round(float(world.pspeed or 0.0), 1) if world else 0.0)
            if not math.isfinite(spd):       # 18.12 (Испытатель): NaN/Inf из мира не уходят в /telemetry
                spd = 0.0
        try:
            _ad_on = bool(ads.is_playing())
        except Exception:
            _ad_on = False
        OVERLAY.telemetry_update(state=st_val, speed_kmh=spd, speed_limit_kmh=t.get("speed_limit_kmh", 0.0),
                                 gear=t.get("gear", 0), brake=t.get("brake", 0.0),
                                 rain=bool(game.wipers() or t.get("rain", False)),
                                 lights_high=lights_high_now,
                                 blinker_left=bool(t.get("blinker_left", False)),
                                 blinker_right=bool(t.get("blinker_right", False)),
                                 fuel_low=bool(t.get("fuel_low", False)),
                                 rest_low=bool(t.get("rest_low", False)),
                                 rpm=t.get("rpm", 0), park_brake=bool(t.get("park_brake", False)),
                                 cruise_on=bool(t.get("cruise_on", False)),
                                 cruise_kmh=t.get("cruise_kmh", 0.0),
                                 lights_low=bool(t.get("lights_low", False)),
                                 lights_hazard=bool(t.get("lights_hazard", False)),
                                 lights_beacon=bool(t.get("lights_beacon", False)),
                                 wear_max=t.get("wear_max", 0.0), fuel_range_km=t.get("fuel_range_km", 0.0),
                                 trailer_attached=bool(t.get("trailer_attached", False)),
                                 cargo_mass_t=t.get("cargo_mass_t", 0.0),
                                 night=bool(world.night_now()) if world else False,
                                 speaking=(PLAYER.speaker or "") if PLAYER.playing else "",
                                 speaking_active=bool(PLAYER.playing or _ad_on),
                                 voice_level=PLAYER.voice_level(now), player_ptt=bool(ptt.down),
                                 nearby=len(world.inside) if world else 0)

    op.world, op.game = world, game
    PLAYER.on_tick = push_telemetry      # 18.12: реплики и паузы толкают /telemetry сами, не дожидаясь главного цикла

    def answer_op():
        """op.answer() с учётом гостя: пока отвечаем на фразу гостя, дружба и настроение не меняются
        (решение пользователя 12.11: дружба гостю на этапе 1 не пишется).
        04.12 (разбор стрима #23): ответ зрителю чата на обычный интент открывается короткой
        подводкой «отвечаю чату» (reactions.viewer.intro, chat_intro_actor ставит
        stream_chat_reply_pilot); обёртка GUEST_QUIET накрывает и подводку, и сам ответ.
        06.12 (разбор стрима #24): chat_intro_kind выбирает пул подводки (intro/reply); buh —
        вне трассы, world.inside/deck.offline для него не проверяем (как answer(), viewer/buh)."""
        def _run():
            intro_who = getattr(op, "chat_intro_actor", None)
            intro_kind = getattr(op, "chat_intro_kind", "intro") or "intro"
            op.chat_intro_actor = None               # прочитали — сразу обнулили, чтобы подводка
            op.chat_intro_kind = "intro"             # не уехала в следующий ответ
            if intro_who == "buh":
                pool = [x for x in reaction_pool("viewer", intro_kind) if x[0] == "buh"]
                if pool:
                    pick = random.choice(fresh_first(pool))
                    res = PLAYER.file(pick[1], "buh")
                    if res == "ok":
                        heard(pick[1])
                        log(f"ответ: viewer/{intro_kind} (buh)")
                        if not PLAYER.idle(0.35):
                            op.pending = None      # эфир ушёл из-под ответа — не догоняем
                            return
                    else:
                        op.pending = None          # подводка не сыграла (ptt/ошибка) — ответ сгорает
                        return
            elif intro_who:
                if world and intro_who in world.inside and not deck.offline(intro_who):
                    pick = line_of("viewer", intro_kind, intro_who)
                    if pick:
                        res = PLAYER.file(pick[1], intro_who)
                        if res == "ok":
                            log(f"ответ: viewer/{intro_kind} ({intro_who})")
                            if not PLAYER.idle(0.35):
                                op.pending = None      # эфир ушёл из-под ответа — не догоняем
                                return
                        else:
                            op.pending = None          # подводка не сыграла (ptt/ошибка) — ответ сгорает
                            return
            op.answer()
        if getattr(op, "guest_pending", False):
            op.guest_pending = False
            GUEST_QUIET[0] += 1
            try:
                _run()
            finally:
                GUEST_QUIET[0] -= 1
        else:
            _run()

    fines = Fines()
    bus = Bus()                              # 23.11: автобусный DLC — детектор по vehicle id (RenCloud @2428)
    wq = []                                  # (group, kind, actor, created) lines of the living highway
    murmur_acc, next_murmur = 0.0, random.uniform(60, 150)
    foreign_valve.update({"prev_s": None, "force": False})   # 23.11: вентиль тикает по реальному времени — сброс якоря
    buh_q, fines_day = [], {}                # accountant's voice messages after your fines

    def buh_add(when, kind):
        """Голосовое бухгалтерии в очередь. 29.11 (аудит B.19): дедуп по kind и сортировка по времени
        при КАЖДОМ добавлении — отложенный донат (+30-90 с) не задерживает срочные chat__/subs/
        superchat/donate_pitch__/stream_news (раньше очередь сортировал только часть мест)."""
        buh_q.append((when, kind))
        if len(buh_q) > 1:
            seen_k, ded = set(), []
            for q in sorted(buh_q, key=lambda q: q[0]):
                if q[1] not in seen_k:
                    seen_k.add(q[1]); ded.append(q)
            buh_q[:] = ded
    meme_acc, next_meme = 0.0, random.uniform(240, 480)   # 11.11: мемы — редкая болтовня, интервал по времени в пути
    next_stream_banter = 120.0   # 16.11: режим стрима (пилот) — первый тик бантера; дальше интервал из cfg
    stream_was_on, stream_news_at = False, None   # 19.11: фронт включения режима стрима; следующее голосовое stream_news (monotonic)
    # 18.12 (streamer_director_pilot): «Режиссёр за кадром» — подсказчик хуков для Shorts (личная папка).
    # Без audio/personal_director или озвученных хуков available() == False — модуль молчит.
    stream_dir = None
    if cfg.get("streamer_director_pilot"):
        try:
            import streamer_director
            stream_dir = streamer_director.StreamerDirector(ROOT, cfg, log=log)
        except Exception as e:
            stream_dir = None
            log(f"streamer_director: не подключился ({e!r})")
    # 29.11 (аудит B.6): ВСЕ сетевые опросы (зрители/чат/подписчики/superchat/питч/донаты) — в фоновом
    # daemon-потоке: таймаут DNS/VPN/сети (до 30 с на запрос, подряд — минуты) раньше замораживал главный
    # цикл (PTT.poll(), world, плеер, таймер STT). Поток кладёт готовые события (kind, задержка lo/hi)
    # в net_q — главный цикл разбирает её без блокировок; ошибки логируются, поток не умирает.
    # Вызовы streampeek сериализованы внутри одного этого потока (как раньше — главным циклом).
    import queue as _queue_mod
    net_q, net_req = _queue_mod.Queue(), _queue_mod.Queue()
    # 02.12 (stream_chat_reply_pilot): сообщения чата Twitch/YouTube из сетевого потока -> главный
    # цикл; маршрутизатор решает, КОМУ отвечать (позывной/«!»-команда), и держит кулдауны.
    # Кулдауны фиксирует commit() только после реальной постановки ответа в эфир.
    chat_q = _queue_mod.Queue()
    chat_router = streamchat.ChatRouter(global_cool_s=float(cfg.get("stream_chat_cool_s", 20)),
                                        user_cool_s=float(cfg.get("stream_chat_user_cool_s", 45)),
                                        ad_cool_s=float(cfg.get("stream_chat_ad_cool_s", 300)),
                                        allow_roast=bool(cfg.get("stream_chat_allow_roast", True)))

    def _net_worker():
        nxt = _net_first_polls(time.monotonic())   # 16.12: относительно старта воркера, не абсолютные константы
        da_fails = 0             # 20.11 (стрим #11): подряд идущие сетевые сбои DA -> экспоненциальный бэкофф
        tw_reader, tw_channel = None, ""   # 02.12 (stream_chat_reply_pilot): анонимный IRC-ридер Twitch
        tw_bad = ""                        # битый канал из конфига: не пересоздавать ридер и не спамить
                                           # лог, пока значение twitch_channel не изменится (ревью 02.12)
        while True:
            try:
                try:                             # заявки главного цикла (фронт включения режима стрима)
                    while True:
                        if net_req.get_nowait() == "session_start":
                            if cfg.get("stream_viewers_pilot") or cfg.get("stream_chat_reply_pilot"):
                                streampeek.session_start()   # новая сессия: рекорд/фишка заново, зерно свежее
                            t0_ = time.monotonic()
                            nxt.update({"viewers": t0_ + 60.0, "chat": t0_ + 90.0, "subs": t0_ + 120.0,
                                        "sc": t0_ + 150.0, "pitch": t0_ + 200.0})
                except _queue_mod.Empty:
                    pass
                now = time.monotonic()
                # 02.12 (stream_chat_reply_pilot): чат Twitch — поднимаем/гасим по режиму стрима
                # и каналу из конфига; обрывы/бэкофф — внутри ридера
                tw_want = (STREAM_ON[0] and bool(cfg.get("stream_chat_reply_pilot"))
                           and (cfg.get("twitch_channel") or "").strip())
                if tw_want and tw_want != tw_bad and (tw_reader is None or tw_channel != tw_want):
                    if tw_reader is not None:
                        tw_reader.stop()
                    tw_reader = streamchat.TwitchIRCReader(tw_want, chat_q, log=log)
                    tw_channel = tw_want
                    if not tw_reader.start():        # битый канал (пробелы/переносы) — не стартуем
                        tw_reader, tw_channel = None, ""
                        tw_bad = tw_want             # повторных попыток и лога — до смены конфига
                        log("чат twitch: канал не задан или битый — чтение не запущено")
                    else:
                        tw_bad = ""                  # валидный старт — маркер битого канала снят
                elif not tw_want and tw_reader is not None:
                    tw_reader.stop()
                    tw_reader, tw_channel = None, ""
                # 19.11: зрители/чат/подписчики/super chat — по своим интервалам, только в режиме стримера
                if STREAM_ON[0] and cfg.get("stream_viewers_pilot"):
                    if now >= nxt["viewers"]:
                        nxt["viewers"] = now + streampeek.POLL_EVERY_S
                        kind = streampeek.tick(log=log)
                        if kind:
                            net_q.put((f"viewers__{kind}", 5, 15))
                    if now >= nxt["subs"]:
                        nxt["subs"] = now + streampeek.SUBS_POLL_EVERY_S
                        kind = streampeek.subs_tick(now=now, log=log)
                        if kind:
                            net_q.put(("subs", 5, 15))
                    if now >= nxt["sc"]:
                        nxt["sc"] = now + streampeek.SUPERCHAT_POLL_EVERY_S
                        kind = streampeek.superchat_tick(now=now, log=log)
                        if kind:
                            net_q.put(("superchat", 5, 15))
                # 02.12: чат YouTube опрашиваем при ЛЮБОМ из пилотов (зрители — события бухгалтерии;
                # чат-эфир — сообщения зрителей в chat_q); liveChatMessages = 5 ед. квоты за вызов
                if STREAM_ON[0] and now >= nxt["chat"] and (
                        cfg.get("stream_viewers_pilot") or cfg.get("stream_chat_reply_pilot")):
                    reply = bool(cfg.get("stream_chat_reply_pilot"))
                    kind = streampeek.chat_tick(
                        now=now, log=log,
                        on_messages=(lambda ms: [chat_q.put(m) for m in ms]) if reply else None)
                    # под ответы зрителям — чаще, но не чаще, чем просит сам API; 06.12 (разбор
                    # стрима #24): backoff ЭТОГО вызова chat_tick (liveChatEnded/нет эфира:
                    # 20->40->80->120 с) применяется к nxt["chat"] сразу, успех сбрасывает его в 0.0
                    base_iv = (max(streampeek.CHAT_REPLY_POLL_EVERY_S,
                                   streampeek.last_chat_poll_min_s())
                               if reply else streampeek.CHAT_POLL_EVERY_S)
                    nxt["chat"] = now + max(base_iv, streampeek.last_chat_backoff_s())
                    if kind and cfg.get("stream_viewers_pilot"):
                        net_q.put((f"chat__{kind}", 5, 15))
                # 19.11 (stream_donate_pitch_pilot): решения в модуле, здесь только постановка голосового
                if STREAM_ON[0] and cfg.get("stream_donate_pitch_pilot") and now >= nxt["pitch"]:
                    nxt["pitch"] = now + 60.0
                    kind = streampeek.pitch_tick(now=now, log=log)
                    if kind:
                        net_q.put((f"donate_pitch__{kind}", 5, 15))
                # 19.11 (donation_pilot): фоновый опрос донатов; 20.11: при сбое (DA режет зарубежный
                # IP/VPN) бэкофф 30 с * 2^n (потолок 15 мин), причина в лог один раз; при живой сети сброс
                if cfg.get("donation_pilot") and now >= nxt["don"]:
                    fresh = donations_poll(log)
                    if fresh is None:
                        da_fails += 1
                        wait = min(30.0 * (2 ** min(da_fails, 5)), 900.0)
                        nxt["don"] = now + wait
                        if da_fails == 1 or da_fails % 10 == 0:
                            log(f"донаты: DonationAlerts не отвечает (часто режет зарубежный IP/VPN) — "
                                f"повтор через {wait:.0f} с")
                    else:
                        if da_fails:
                            log(f"донаты: опрос восстановился после {da_fails} сбоев")
                        da_fails = 0
                        nxt["don"] = now + random.uniform(15, 20)
                    if fresh:
                        streampeek.note_donation(now)   # 19.11: метка для after_donation-питча
                        net_q.put(("donation", 30, 90))
            except Exception as e:
                log(f"сетевые опросы: {e!r}")    # ошибка одного тика не роняет поток
            time.sleep(1.0)

    threading.Thread(target=_net_worker, daemon=True).start()
    stream_acc = 0.0   # 17.11 (стрим #8): отдельный аккумулятор времени в пути — driving_s после каждой
                       # реплики сбрасывается в 0, по нему бантер до 480-900 с никогда не доживал
    log(f"Канал 15 v{VERSION} ({VERSION_DATE}) запущен: {len(all_phrases())} шт., пауза {cfg['gap_min_s']}-{cfg['gap_max_s']} с. Жду игру...")
    driving_s = 0.0
    next_at = random.uniform(*cfg["first_after_s"])
    wq_until = 0.0                         # 11.11: залп приветствий при массовом входе в зону — не чаще одного за 25-45 с
    quiet_drive, seen_voices = 0.0, 0
    kgap = cfg.get("kerchunk_gap_s") or []
    fx = snd_glob(FX, "kerchunk_*.wav")
    next_k = random.uniform(*kgap) if kgap and fx else None
    prev = None
    last = time.monotonic()
    while True:
        try:
            ptt.poll()
            time.sleep(0.05)
            ptt.poll()
            now = time.monotonic()
            dt, last = now - last, now
            dt = min(max(0.0, dt), 5.0)      # 29.11 (аудит A.19): после сна ПК/фриза скачок dt телепортировал
                                             # NPC-водителей и сдвигал таймеры — шаг мира не больше 5 с
            for kind, val in convoy.host_poll(log):          # «онлайн-конвой»: события от гостя
                if kind == "ptt":
                    convoy.GUEST_PTT_DOWN[0] = val
                    if val:
                        if PLAYER.playing:
                            sd.stop()
                        op.pending = None
                        op.drop_waiting()
                        op.guest_pending = False
                        op.chat_intro_actor = None
                        op.viewer_text = None
                        log("тангента (гость): эфир занят")
                    else:
                        log("тангента (гость): отпустил, эфир свободен")
                elif kind == "said":
                    log(f"тангента (гость): «{val[:60]}»")   # тот же разбор, что фразы игрока; источник — guest
                    op._decide(val, False, None, now, heard=True)
                    if op.pending:
                        op.guest_pending = True              # ответ гостю: дружба/настроение не пишутся
                else:
                    log(f"конвой: битое сообщение от гостя: {val[:80]!r}")
            st = game.state(cfg["require_engine_on"])
            # 29.11 (аудит A.10): игра долго закрыта — отпускаем сегменты общей памяти. Старый view мёртв
            # (ETS2 убил объект маппинга) и держал бы устаревшие данные; при новом запуске игры все три
            # класса откроют память заново (state()/poll()/_attach() сами зовут _open при _p is None)
            if st == "no_game":
                no_game_since = now if no_game_since is None else no_game_since
                if no_game_since and now - no_game_since > 10:
                    game.close()
                    fines.close()
                    bus.close()
                    no_game_since = now              # не дёргать UnmapViewOfFile каждый кадр
            else:
                no_game_since = None
            _ew_en = bool(cfg.get("exit_with_game", True))
            _ew_delay = cfg.get("exit_with_game_delay_s", 12.0)
            if st != "no_game":
                exit_watch.step(now, st, True, _ew_en, _ew_delay)
            elif now >= next_exit_probe:
                next_exit_probe = now + 3.0
                try:
                    _proc_on = gamecheck.any_game_running()
                except Exception:
                    _proc_on = None
                if exit_watch.step(now, st, _proc_on, _ew_en, _ew_delay):
                    log("игра закрыта — выключаю рацию")
                    QUIT_REQ["why"] = "игра закрыта"
            # 29.11 (аудит A.8): микрофонный поток мог прерваться (USB/драйвер/другое приложение) —
            # следим и переоткрываем, иначе тангента навсегда молчит
            if ears[0] and ears[0].ok and now >= next_ears_watch:
                next_ears_watch = now + 5.0
                _stream = ears[0].stream
                if _stream is not None and not _stream.active:
                    log("микрофон: поток прервался — переоткрываю")
                    # reopen_from_cfg: устройство читается из cfg под _open_lock атомарно с mic_set —
                    # выбор пользователя не откатывается на старый микрофон
                    if not ears[0].reopen_from_cfg(cfg):
                        next_ears_watch = now + 30.0     # устройство отвалилось — не спамим, повторим через 30 с
            if st != "driving":
                CARE_REST[0] = None                  # стоянка/пауза — отдых: ночной счётчик «не спишь?» сбрасывается
                CARE_LAST[0] = 0.0                   # 27.11: и кулдаун постановки — после отдыха заслон не держит
            if now >= GSEEN.get("ev_next", 0.0):         # 1.26: the fines plugin goes into the game quietly, no prompts
                GSEEN["ev_next"] = now + 60
                try:
                    gx_ = gamecheck.game_process()
                    gd_ = gamecheck.game_dir(gx_) if gx_ else None
                    if gd_:
                        GSEEN["dir"] = gd_
                        tried_ = GSEEN.setdefault("ev_tried", set())
                        if str(gd_) not in tried_:           # one attempt per game folder per run
                            tried_.add(str(gd_))
                            _done, _txt = gamecheck.quiet_events_install(ROOT / "installer" / "plugins", gd_)
                            if _txt:
                                log(f"плагин штрафов: {_txt}")
                except Exception as e:
                    log(f"плагин штрафов: {e!r}")
            if st == "no_game":                  # «жду игру» while the game IS running -> say why (gamecheck.py)
                if now >= GSEEN["next"]:
                    GSEEN["next"] = now + 5
                    try:
                        gexe = gamecheck.game_process()
                    except Exception:
                        gexe = None
                    if gexe is None:
                        GSEEN.update(since=None, diag=None)
                    else:
                        GSEEN["since"] = GSEEN["since"] or now
                        GSEEN["dir"] = gamecheck.game_dir(gexe) or GSEEN["dir"]
                        if game._p or gamecheck.mapping_error() == 0:
                            # telemetry is there: main menu / loading / SDK dialog — not a problem
                            if tray and GSEEN["diag"] != "menu":
                                tray.set_state(st, "игра в меню или загружается")
                            GSEEN["diag"] = "menu"
                        elif GSEEN["diag"] == "menu":
                            GSEEN["diag"] = None
                        # 60 s: at start the game waits for OK in its SDK dialog, the plugin loads only after it
                        if now - GSEEN["since"] > 60 and not GSEEN["diag"]:
                            code, text = gamecheck.diagnose(GSEEN["dir"])
                            GSEEN["diag"] = code
                            if code == "menu":
                                continue
                            log(f"игра запущена ({gexe or 'путь скрыт'}), но телеметрии нет: {code}")
                            try:
                                log(f"  подробности: {gamecheck.details()}")
                            except Exception as e:
                                log(f"  подробности не собрались: {e!r}")
                            if tray:
                                tray.set_state(st, {"admin": "игра от администратора — не видна",
                                                    "no_plugin": "в игре нет плагина",
                                                    "not_loaded": "игра не загрузила плагин",
                                                    "no_vc": "плагину не хватает Visual C++",
                                                    "load_error": "ошибка загрузки плагина",
                                                    "blocked": "Windows не пускает к данным игры"}.get(code, "игра не видна"))
                            hint("game_diag", text)
            elif GSEEN["diag"]:
                GSEEN.update(since=None, diag=None)
            if st != prev:
                log({"no_game": "игры нет", "paused": "пауза/меню", "engine_off": "мотор выключен",
                     "driving": "едем"}[st])
                prev = st
                if st in ("paused", "no_game"):
                    # 27.11 (стрим #18, 12:14): местная реклама играет мимо PLAYER (sd.play напрямую) —
                    # на паузе/в меню гасим её отсюда; старт всё равно только при st == "driving"
                    try:
                        ads.stop()
                    except Exception:
                        pass
                if tray:
                    tray.set_state(st, {"no_game": "игра в меню или загружается" if GSEEN["diag"] == "menu" or game._p
                                        else "жду игру", "paused": "пауза", "engine_off": "мотор выключен",
                                        "driving": "едем"}[st])
            push_telemetry(now, st)
            if upd_ok_at and time.monotonic() > upd_ok_at:
                upd_ok_at = 0
                if upd:
                    upd.mark_ok()
            if TRAY_STATE.get("quit") or QUIT_REQ["why"]:
                log("выход " + (QUIT_REQ["why"] or "из меню значка"))
                try:
                    if world:
                        world.save()
                finally:
                    if tray:
                        tray.stop()
                    _flush_and_exit(0)           # PTT / ears threads must not keep a windowless process alive
                                                 # 29.11 (аудит A.15): флаш журнала перед os._exit
            if tray:
                tray.set_state(st, inside=sorted(world.inside) if world else [])
            if BONDS and world:
                BONDS.set_world(world.game_min, world.night_now(), game.wipers())
            # 18.12: тик Режиссёра — раз в ~1.0 с, только проверенные сигналы телеметрии
            if DIRECTOR is not None and now - last_director_tick >= 1.0:
                _ddt = min(max(0.0, now - last_director_tick), 5.0) if last_director_tick else 0.0
                last_director_tick = now
                try:
                    DIRECTOR.tick(now, _ddt,
                                  wipers=game.wipers(),
                                  lights_high=game.lights_high(),
                                  pspeed=float(world.pspeed or 0.0) if world else 0.0,
                                  game_min=world.game_min if world else None,
                                  driving=(st == "driving"))
                except Exception as e:
                    log(f"режиссёр tick: {e!r}")
            if DIRECTOR is not None and cfg.get("return_back_pilot") and now - last_director_touch >= 60.0:
                last_director_touch = now
                try:
                    DIRECTOR.touch()             # wall-clock last_seen_ts (внутри троттлинг 300 с)
                except Exception as e:
                    log(f"режиссёр touch: {e!r}")
            if OVERLAY and world:
                ins = [k for k in world.inside if not deck.offline(k)]   # offended / signed off: gone from the list
                OVERLAY.inside(ins, {k: BONDS.chip(k) for k in ins} if BONDS else None)
            if MEET_REQ["keys"] and world and world.px is not None:
                want = MEET_REQ["keys"].pop(0)
                k = world.summon(None if want == "*" else want)
                log(f"проверка: позван в зону {k or '(никто: не на смене или нет позиции)'}")
            # the living highway moves on while the game runs
            if world and st in ("driving", "engine_off"):
                w_acc += dt
                if w_acc >= 1.0:
                    p_ = game.pos()
                    if p_:
                        gmin = p_[2]
                        if CARE_REST[0] is None:
                            CARE_REST[0] = gmin
                        # «ты как, не спишь?» (3.1): игровая ночь, без остановки дольше порога,
                        # рядом друг (lv2+); не чаще раза за игровую ночь
                        gday = gmin // 1440
                        if (st == "driving" and world and BONDS and world.night_now()
                                and gmin - CARE_REST[0] >= CARE_NIGHT_MIN
                                and QUEST_ST.get("care_day") != gday and not CARE_Q
                                and not (CARE_WIN[0] > time.monotonic())
                                and time.monotonic() - CARE_LAST[0] >= CARE_ASK_COOLDOWN_S):
                            cands = [a for a in world.inside if not deck.offline(a)
                                     and BONDS.level(a) >= 2
                                     and any(x[0] == a for x in reaction_pool("care", "ask"))]
                            if cands:
                                a_ = max(cands, key=BONDS.level)
                                QUEST_ST["care_day"] = gday
                                quest_st_save()
                                CARE_LAST[0] = time.monotonic()
                                CARE_Q.append((time.monotonic() + random.uniform(5, 15), a_))
                                log(f"«не спишь?»: ночь, без отдыха {(gmin - CARE_REST[0]) // 60} ч — спросит {a_}")
                        if time.monotonic() >= job_t:          # your job: where the navigator takes you
                            job_t = time.monotonic() + 10
                            raw_job_dest = (fines.dest() or "").strip().lower()
                            if world.set_job(raw_job_dest or None):
                                if world.dest:
                                    world._update_path(0)
                                    km = (world.path_ahead()[-1][0] / 1000) if world.ppath else 0
                                    log(f"заказ: в {world.cities[world.dest][0]}, путь по нашей карте "
                                        f"{len(world.ppath)} городов (~{km:.0f} км мира)")
                                else:
                                    log("заказа нет: свободная езда")
                        if world.company:
                            world.company.poll()
                            # 24.11: вычистить уволенных из доложенных (только при непустом roster —
                            # пустой hired может быть сбоем парсинга сейва, а не «все уволены»)
                            _roster = world.company.hired
                            if _roster:
                                _gone = {k for k in hired_seen if k not in _roster}
                                if _gone:
                                    hired_seen -= _gone
                                    deck.st["hired_seen"] = sorted(hired_seen)
                                    deck._save()
                            if world.company.cities and not getattr(world, "restricted", False):
                                n0 = len(world.cities)
                                if world.restrict_to(world.company.cities):
                                    log(f"карта игрока: {len(world.cities)} городов из {n0} (нет части DLC)")
                            for k, h, dist in world.hired_near(w_acc):
                                if k not in hired_seen:
                                    hired_seen.add(k)
                                    deck.st["hired_seen"] = sorted(hired_seen)   # 24.11: персист между сессиями
                                    deck._save()
                                    # 24.11: позиция — оценка по доле маршрута, точные км врали —
                                    # в логе качественное слово относительно зоны рации
                                    _how = ("вплотную" if dist < world.range / 3
                                            else "рядом по трассе" if dist < 2 * world.range / 3
                                            else "на краю зоны")
                                    log(f"твой водитель рядом ({_how}): {k} из гаража {h['hometown']}, "
                                        f"{h['src']} -> {h['dst']}, груз {h['cargo'] or 'порожняк'}")
                                    now_ = time.monotonic()
                                    hq.append((now_ + random.uniform(5, 25), k, "loaded" if h.get("cargo") else "empty",
                                               now_))
                            # deliveries of your hired drivers -> a voice message from the accountant
                            _new_deliv = world.company.pop_deliveries()   # 29.11 (аудит B.16): атомарно (лок в Company)
                            if _new_deliv:
                                deliv_pending += _new_deliv
                            if deliv_pending and time.monotonic() - last_deliv > 1500:
                                big = max(int(x.get("revenue") or 0) for x in deliv_pending) >= 100000
                                kind = "delivery_big" if big else ("delivery_many" if len(deliv_pending) > 1 else "delivery")
                                if reaction_pool("buh", kind):
                                    # 1.33 (Игорь): одинаковые голосовые подряд не копятся — дедуп/сортировка в buh_add
                                    buh_add(time.monotonic() + random.uniform(60, 180), kind)
                                log(f"доставки твоих водителей: {len(deliv_pending)} -> бухгалтерия: {kind}")
                                deliv_pending, last_deliv = [], time.monotonic()
                        ev = world.update(p_[0], p_[1], w_acc, p_[2])
                        if ev:
                            log(f"трасса: {ev[0]} едет {ev[1]}" + (f", встреча у {ev[2]}" if ev[2] else " (вне базовой карты)"))
                        if world.teleport_event:
                            world.teleport_event = False
                            log(f"телепорт: скачок на другой конец карты; зона очищена, "
                                f"{len(world.teleport_witness)} водителей остались на старом месте")
                        for k in world.entered:
                            place = world.place_of(k)
                            log(f"в зоне рации: {k}" + (f" (у {place[0]})" if place else ""))
                            deck.prefer.add(k)
                            next_at = min(next_at, driving_s + random.uniform(8, 30))
                        # somebody came into range: a short crackle on the channel - you can call him now
                        cues = snd_glob(FX, "enter_*.wav")
                        if (world.entered and cues and cfg.get("enter_cue", True) and st == "driving"
                                and not ptt.down and not op.pending and not op.waiting):
                            PLAYER.file(random.choice(cues))
                        for k in world.entered:
                            now_ = time.monotonic()
                            lv = BONDS.level(k) if BONDS else 1
                            if world.met_before(k):
                                bond_add(k, 1, "встреча на трассе")
                            # «передай» (11.11): приятель/друг просит передать пару слов тому,
                            # кого игрок встретит; одно поручение за раз, просьба — раз в игровой день
                            gday = world.game_min // 1440 if world.game_min is not None else None
                            e_ = QUEST_ST.get("errand")
                            if e_ and e_["from"] == k and gday is not None and gday > e_["day"] + ERRAND_DAYS:
                                if reaction_pool("errand", "late"):
                                    ERRAND_Q.append((time.monotonic() + random.uniform(4, 12), k, "late", e_["to"]))
                                    log(f"поручение: срок вышел ({k} -> {e_['to']}, день {e_['day']})")
                                del QUEST_ST["errand"]
                                quest_st_save()
                                e_ = None
                            if (not e_ and gday is not None and k in ERRAND_PAIRS and BONDS and BONDS.level(k) >= 1
                                    and world.met_before(k)
                                    and QUEST_ST.get("errand_asked_day") != gday
                                    and reaction_pool("errand", f"ask__{k}__{ERRAND_PAIRS[k]}")):
                                b_ = ERRAND_PAIRS[k]
                                QUEST_ST["errand"] = {"from": k, "to": b_, "day": gday}
                                QUEST_ST["errand_asked_day"] = gday
                                quest_st_save()
                                ERRAND_Q.append((time.monotonic() + random.uniform(4, 12), k, "ask", b_))
                                log(f"поручение: {k} просит передать {b_}")
                            if (world.met_before(k) and now_ - MEET_STAMP.get(k, -1e9) > 1200
                                    # 22.11 (стрим #13): «опять пересеклись!» не играет, если он только что
                                    # обращался к стримеру/здоровался — иначе «два разных человека» подряд
                                    and not _greet_recent(k)
                                    and line_of("world", "meet_again", k)):
                                MEET_STAMP[k] = now_
                                wq.append(("world", "meet_again", k, now_))     # "опять пересеклись!"
                                deck.on_air.add(k)
                                deck.prefer.discard(k)
                            # 20.11 (стрим #11, «как два разных человека»): актёр только что отвечал игроку —
                            # фоновые реплики встречи (предупреждения/погода/дорога) откладываются до тишины
                            air_fresh = (time.monotonic() - getattr(PLAYER, "spoke_at", {}).get(k, -1e9)) < 45.0
                            kn = world.knowledge(k)                          # he comes from where you go
                            if kn in ("camera", "police") and not air_fresh and line_of("world", "warn_" + kn, k):
                                wq.append(("world", "warn_" + kn, k, now_))
                            # он видел, как ты исчез с трассы (телепорт): реплика «куда ты пропал?».
                            # Только знакомый (lv1+) — на личный тон незнакомца не пускаем; witness живёт
                            # до встречи на lv1+. Пул reactions/teleport/<actor> — реплики Летописца.
                            elif (k in world.teleport_witness and not air_fresh
                                  and (not BONDS or BONDS.level(k) >= 1)
                                  and line_of("teleport", k, k)):
                                wq.append(("teleport", k, k, now_))
                            # friends come on air by themselves more often (road ahead, weather); strangers less
                            elif (kn == "clear" and not air_fresh
                                  and random.random() < (0.15, 0.3, 0.5, 0.75)[lv]
                                  and line_of("world", "clear", k)):
                                wq.append(("world", "clear", k, now_))
                            if random.random() < (0.15, 0.3, 0.45, 0.6)[lv]:
                                wk = weather_kind(game, world)
                                wkey = (k, wk)
                                if (now_ - WTH_STAMP.get(wkey, -1e9) > 1800 and not air_fresh
                                        and line_of("weather", wk, k)):
                                    WTH_STAMP[wkey] = now_
                                    wq.append(("weather", wk, k, now_))
                            # 1.33 холодный старт: незнакомец выходит в эфир как незнакомец —
                            # first_air вместо личного приветствия (lv0, первая встреча)
                            if (BONDS and BONDS.level(k) == 0 and not world.met.get(k, {}).get("count")
                                    # 22.11: first_air — тоже «первое приветствие»: не накладываем на свежую
                                    # стримерскую реплику того же актёра
                                    and not _greet_recent(k)
                                    and reaction_pool("first_air", k)):
                                pick = line_of("first_air", k, k)
                                if pick:
                                    log(f"эфир: {k} — first_air (холодный старт)")
                                    PLAYER.file(pick[1], k)
                                    deck.on_air.add(k)
                                    next_at = max(next_at, driving_s + random.uniform(15, 30))
                                    continue
                            # 1.33 Исландия (DLC 10.11): первые недели — реакции на новое DLC,
                            # раз за сессию на водителя (окно до 2026-12-08, потом выключить вручную)
                            if (time.time() < 1765152000 and k not in DLC_PLAYED
                                    and random.random() < 0.3 and line_of("world", "dlc_iceland", k)):
                                DLC_PLAYED.add(k)
                                wq.append(("world", "dlc_iceland", k, now_))
                            # 1.33 арка Витьки: ступени свадьбы по встречам, не чаще одной за сессию
                            if k == "vitek" and reaction_pool("quest", "vityok_wedding"):
                                st_q = quest_state().get("vityok_wedding", 0)
                                if st_q < 8:
                                    quest_save({"vityok_wedding": st_q + 1})
                                    if st_q + 1 >= 8:
                                        VITYOK_WEDDING_DONE[0] = True
                                        log("арка Витьки закрыта: свадьба состоялась, паничные реплики уходят из эфира")
                                    wq.append(("quest", "vityok_wedding", k, now_, st_q))
                                elif (VITYOK_WEDDING_DONE[0] and BONDS and BONDS.mood(k) == "calm"
                                      and random.random() < 0.3 and line_of("calm_vityok", "calm", k)):
                                    # после свадьбы спокойный Витёк выходит в эфир чаще
                                    wq.append(("calm_vityok", "calm", k, now_))
                        for k in world.left:
                            log(f"ушёл из зоны: {k}")
                            deck.left_at = {a: t for a, t in deck.left_at.items()
                                            if time.monotonic() - t < 900}
                            deck.left_at[k] = time.monotonic()   # 3.2: 120 с он «ещё слышит» прощание
                            NAME_CALL_DONE.discard(k)      # обращение по имени снова доступно на новой встрече
                            deck.on_air.discard(k)          # next time he comes he says hello again
                            deck.prefer.discard(k)
                            # he talked in this meeting: "…пропадаешь…" through the noise as he goes
                            pk = line_of("world", "leave", k)
                            # 01.12 (стрим #21, 21:25:59): «...пропадает» звучал через минуту после bye —
                            # ушедший в offline (grace/off_until) прощание уже сказал, повторно не зовём
                            if (k in PLAYER.spoke and pk and random.random() < 0.8 and st == "driving"
                                    and not ptt.down and not op.pending and not op.waiting
                                    and not deck.offline(k)):
                                log(f"  {k} пропадает")
                                PLAYER.file(pk[1], k)
                            PLAYER.spoke.discard(k)
                        deck.allowed = set(world.inside)
                        deck.allowed_far = set(world.far())
                        # your fines: cameras go onto the "people's map", police posts for a while
                        off = fines.poll()
                        if off:
                            if DIRECTOR is not None:
                                DIRECTOR.on_event("fine", now)
                            h = world.add_fine(off, p_[0], p_[1])
                            log(f"штраф: {off} -> на карту: {h['kind']}")
                            if OVERLAY:                                   # 22.11: системное событие — в /journal
                                OVERLAY.telemetry_event("fine")
                                OVERLAY.sys(f"штраф: {off} ({h['kind']})")
                            # the accountant finds out and records a voice message
                            day = int(p_[2] // 1440)
                            fines_day[day] = fines_day.get(day, 0) + 1
                            kind = BUH_KIND.get(off, "generic")
                            if fines_day[day] >= 3 and random.random() < 0.7:
                                kind = "escalation"
                            buh_add(time.monotonic() + random.uniform(40, 150), kind)   # дедуп/сортировка внутри
                    w_acc = 0.0
                if time.monotonic() - w_saved > 60:
                    world.save()
                    w_saved = time.monotonic()
            # your own transmissions: answered while driving or parked with the game running
            while ptt.presses:
                dur, interrupted, cut, job = ptt.presses.pop(0)
                if ptt.presses:
                    # накопилось несколько нажатий разом (перекличка держала main loop) — рация не телеграф:
                    # обрабатываем только последнюю реплику (решение 14.11)
                    op.watch_note(job)
                    continue
                if st in ("driving", "engine_off"):
                    op.press(dur, interrupted, cut, job)
                elif st == "no_game":
                    hint("no_game", "Рация не видит игру, поэтому не отвечает. Если игра запущена — через минуту "
                                    "рация подскажет причину (она же в меню значка).")
                else:
                    op.paused(job)               # 27.11: STT на паузе дожидаемся — заметка не теряется
                    log("тангента на паузе — не отвечаю")
            op.poll_paused()
            if ptt.down or convoy.GUEST_PTT_DOWN[0]:     # тангента любой стороны обрывает эфир
                op.pending = None            # nobody talks over you
                op.drop_waiting()
                op.guest_pending = False
                op.chat_intro_actor = None   # 04.12: подводка чата не уезжает в следующий ответ
                op.viewer_text = None
                continue
            if op.waiting:
                op.poll_ears()               # your words are being recognised
                continue
            hush = time.monotonic() < HUSH_UNTIL[0]   # 11.11: в тишине звучат только ответы игроку и бухгалтерия
            if op.due():
                if st == "driving":
                    answer_op()
                elif st == "engine_off":
                    PLAYER.game = None       # parked with engine off: still answer you
                    answer_op()
                    PLAYER.game = game
                else:
                    op.pending = None        # paused / no game: the answer is lost
                    op.guest_pending = False
                    op.chat_intro_actor = None
                    op.viewer_text = None
                next_at = max(next_at, driving_s + 40)   # no chatter right on top of the answer
                continue
            # 1.2 «помолчим»: тишина истекла сама (игрок её не срывал) — кто-то из приятелей возвращается первым
            if (HUSH_BACK[0] and HUSH_UNTIL[0] and time.monotonic() >= HUSH_UNTIL[0]
                    and st in ("driving", "engine_off") and not op.pending):
                near = HUSH_BACK[0][0]
                HUSH_BACK[0] = None
                HUSH_UNTIL[0] = 0.0
                pool = [x for x in reaction_pool("intent", "hush_back") if x[0] in near]
                if BONDS:
                    pool = [x for x in pool if BONDS.level(x[0]) >= 2] or pool
                pick = deck.choose(pool) if pool else None
                if pick:
                    log(f"эфир: тишина кончилась, первым возвращается {pick[0]}")
                    PLAYER.file(pick[1], pick[0], allow_engine_off=True)     # 29.11 (аудит B.5)
                    deck.on_air.add(pick[0])
                    bond_add(pick[0], 1, "вернулся после тишины")
                    next_at = max(next_at, driving_s + random.uniform(15, 30))
                    continue
            # «передай»: озвучка просьбы / «срок вышел» (в тишине не играет)
            if ERRAND_Q and st in ("driving", "engine_off") and not op.pending and not hush:
                t0, a_, ek, b_ = ERRAND_Q[0]
                if time.monotonic() >= t0:
                    ERRAND_Q.pop(0)
                    pool = reaction_pool("errand", f"ask__{a_}__{b_}" if ek == "ask" else "late")
                    pick = deck.choose([x for x in pool if x[0] == a_] or pool, prefer=a_)
                    if pick:
                        log(f"эфир: поручение {ek} ({a_} -> {b_})" if ek == "ask"
                            else f"эфир: поручение просрочено ({a_})")
                        PLAYER.file(pick[1], pick[0], allow_engine_off=True)     # 29.11 (аудит B.5)
                        deck.on_air.add(pick[0])
                        next_at = max(next_at, driving_s + random.uniform(15, 30))
                        continue
            # 22.11: пакет «арки вперёд» (drafts_arcs_forward, флаг arcs_pilot)
            next_at = arcs_tick(cfg, world, deck, op, st, hush, driving_s, next_at)
            # «ты как, не спишь?»: озвучка вопроса, открывается окно ответа 20 с (в тишине не играет)
            if CARE_Q and st in ("driving", "engine_off") and not op.pending and not hush:
                t0, a_ = CARE_Q[0]
                if time.monotonic() >= t0:
                    CARE_Q.pop(0)
                    pick = line_of("care", "ask", a_)
                    if pick:
                        log(f"эфир: «не спишь?» ({a_})")
                        PLAYER.file(pick[1], a_, allow_engine_off=True)          # 29.11 (аудит B.5)
                        deck.on_air.add(a_)
                        CARE_WIN[0] = time.monotonic() + 20
                        CARE_WIN[1] = a_
                        next_at = max(next_at, driving_s + random.uniform(15, 30))
                        continue
            # окно ответа закрыто молчанием — реплика «silence» (ответ игроку: в тишине допустима)
            if CARE_WIN[0] and time.monotonic() >= CARE_WIN[0] and st in ("driving", "engine_off") and not op.pending:
                a_ = CARE_WIN[1]
                CARE_WIN[0] = 0.0
                pick = line_of("care", "silence", a_)
                if pick:
                    log(f"эфир: «не спишь?» — игрок молчит ({a_})")
                    PLAYER.file(pick[1], a_, allow_engine_off=True)              # 29.11 (аудит B.5)
                    deck.on_air.add(a_)
                    next_at = max(next_at, driving_s + random.uniform(15, 30))
                    continue
            # the accountant's voice message (phone, not CB): plays while the game runs, after the delay
            # переходы дружбы вслух (2026-11-08): уровень вырос — актёр говорит свою фразу перехода (bond/upN)
            if BOND_UP and st in ("driving", "engine_off") and not op.pending and not hush:
                now_ = time.monotonic()
                BOND_UP[:] = [q for q in BOND_UP if now_ - q[1] < 900]
                if world is not None:
                    BOND_UP[:] = [q for q in BOND_UP if q[2] in world.inside]
                i_ = next((i for i, q in enumerate(BOND_UP) if q[0] <= now_), None)
                if i_ is not None:
                    q = BOND_UP.pop(i_)
                    _, _, a_, lv_ = q[:4]
                    extra = q[4] if len(q) > 4 else None
                    if extra == "intro":
                        # ритуал 1.34: после представления на up2 актёр называет полное имя (один раз)
                        pick = line_of("bond", f"names_introduce__{a_}", a_)
                        if pick:
                            log(f"эфир: {a_} представляется полным именем (имя-награда)")
                            PLAYER.file(pick[1], a_, allow_engine_off=True)      # 29.11 (аудит B.5)
                            deck.on_air.add(a_)
                            BONDS.mark_introduced(a_)
                            next_at = max(next_at, driving_s + random.uniform(15, 30))
                        continue
                    pick = line_of("bond", f"up{lv_}", a_)
                    if pick:
                        log(f"эфир: {a_} — переход дружбы (up{lv_})")
                        PLAYER.file(pick[1], a_, allow_engine_off=True)          # 29.11 (аудит B.5)
                        deck.on_air.add(a_)
                        next_at = max(next_at, driving_s + random.uniform(15, 30))
                        # следом — самопредставление с переходом в «приятель» (если ещё не представлялся)
                        if (lv_ == 2 and BONDS and not BONDS.introduced(a_)
                                and reaction_pool("bond", f"names_introduce__{a_}")):
                            BOND_UP.append((time.monotonic() + random.uniform(18, 32),
                                            time.monotonic(), a_, 2, "intro"))
                    continue
            # 1.33 маркеры настроения вслух: смена настроения слышна (reactions/mood_mark/<mood>)
            if MARK_Q and st in ("driving", "engine_off") and not op.pending and not hush:
                a_, mood_ = MARK_Q.pop(0)
                mk = line_of("mood_mark", mood_, a_) if BONDS else None
                if mk and (world is None or a_ in world.inside):
                    log(f"эфир: маркер настроения {mood_} ({a_})")
                    PLAYER.file(mk[1], a_, allow_engine_off=True)                # 29.11 (аудит B.5)
                    deck.on_air.add(a_)
                    next_at = max(next_at, driving_s + random.uniform(12, 25))
                    continue
            # 1.33 мемы: редкая болтовня (низкий эффективный вес 0.3–0.4, заменяемый пул)
            # 11.11: интервал — по времени в пути (пауза в меню не копит мем); мем ждёт общую паузу
            # next_at и сдвигает её; один актёр не говорит два мема подряд
            # 20.11: с тем же тиком чередуется пул анекдотов (reactions/joke — фон, не путать
            # с intent/joke «расскажи анекдот» по просьбе игрока): тот же интервал, общий
            # кулдаун MEME_ACTOR, лог «эфир: анекдот»
            if st == "driving":
                meme_acc += dt
                stream_acc += dt
            # 16.11: режим стрима (пилот) — обращения к стримеру (пул stream_banter).
            # 17.11: интервал по stream_acc (не сбрасывается болтовнёй). 18.11: интервал 240-420 с.
            # 19.11 (стрим #10, «реплик мало»): дефолт интервала 120-240 с (stream_banter_min_s/max_s),
            # кулдаун на актёра — из stream_banter_cool_s (было жёстко 300-540). Приоритет над мемами
            # и болтовнёй — тик стоит раньше них; просроченный бантер срабатывает сразу после
            # освобождения эфира. Пустая попытка — повтор через 90-150 с, а не полный интервал.
            if (STREAM_ON[0] and cfg.get("stream_mode_pilot") and st == "driving" and not hush
                    and not op.pending and stream_acc >= next_stream_banter):
                stream_acc = 0.0
                # 22.11: под пилотом streambot часть обращений к стримеру звучит от проезжего x_ru
                sb = (_streambot_line() if (cfg.get("streambot_pilot") and random.random() < 0.4)
                      else _stream_banter(world, deck))
                if sb:
                    next_stream_banter = random.uniform(float(cfg.get("stream_banter_min_s", 120)),
                                                        float(cfg.get("stream_banter_max_s", 240)))
                else:
                    next_stream_banter = random.uniform(90, 150)
            if (meme_acc >= next_meme and st == "driving" and not hush
                    and not op.pending and world and world.inside and driving_s >= next_at):
                mk = None
                pool = "memes"
                for _ in range(3):
                    a_ = random.choice(sorted(world.inside))
                    pool = random.choice(("memes", "joke"))
                    mk = line_of(pool, a_, a_) if a_ != MEME_ACTOR[0] else None
                    if mk:
                        break
                if mk:
                    MEME_ACTOR[0] = mk[0]
                    meme_acc, next_meme = 0.0, random.uniform(240, 480)
                    kind_ru = "анекдот" if pool == "joke" else "мем"
                    log(f"эфир: {kind_ru} ({mk[0]}/{mk[1].stem}, {mood_name(mk[0])})")
                    PLAYER.file(mk[1], mk[0])
                    deck.on_air.add(mk[0])
                    next_at = max(next_at, driving_s + random.uniform(20, 40))
                    continue
            # 24.11: заявка тумблера меню трея — применяем здесь, в главном потоке (тот же путь, что голосовая
            # команда: op._stream_toggle; побочные эффекты режима ниже подхватывают фронт STREAM_ON сами)
            with _STREAM_TRAY_LOCK:
                req, STREAM_TRAY_REQ[0] = STREAM_TRAY_REQ[0], None
            if req is not None:
                op._stream_toggle(req, source="трей")
            # 29.11 (аудит B.2): заявка тумблера оверлея — применяет ГЛАВНЫЙ ЦИКЛ, тред трея OVERLAY не трогает
            with _OVERLAY_TRAY_LOCK:
                oreq, OVERLAY_TRAY_REQ[0] = OVERLAY_TRAY_REQ[0], None
            if oreq is not None:
                overlay_set(oreq)
            # 19.11: фронт включения режима стрима — планируем голосовые бухгалтерии
            if STREAM_ON[0] != stream_was_on:
                stream_was_on = STREAM_ON[0]
                if stream_dir is not None:
                    stream_dir.on_stream_toggle(STREAM_ON[0], now)   # подсказчик хуков за кадром
                if STREAM_ON[0]:
                    if cfg.get("stream_greet_pilot") and reaction_pool("buh", "stream_greet"):
                        buh_add(time.monotonic() + random.uniform(60, 120), "stream_greet")
                    if cfg.get("stream_news_pilot"):
                        # новости — после приветствия (не раньше 2-3 мин после включения)
                        stream_news_at = time.monotonic() + random.uniform(120, 180)
                    if cfg.get("stream_viewers_pilot") or cfg.get("stream_chat_reply_pilot"):
                        # 29.11 (аудит B.6): session_start и таймеры первых тиков — в сетевом потоке
                        net_req.put("session_start")
                else:
                    # 03.12 (разбор стрима #22): режим выключен — стрим-бухгалтерия из очереди
                    # вычищается (не доигрывать чужие приветствия/новости после стрима); обычные
                    # голосовые и «donation» не трогаем; таймер stream_news сброшен
                    buh_q[:] = [q for q in buh_q if not _is_stream_buh(q[1])]
                    stream_news_at = None
            # 19.11 (stream_news_pilot): в режиме стрима каждые 15-25 мин одна новость; каждая реплика —
            # раз за сессию (STREAM_NEWS_USED), пул иссяк — больше не звоним
            if (stream_news_at is not None and STREAM_ON[0] and cfg.get("stream_news_pilot")
                    and st in ("driving", "engine_off") and not op.pending
                    and time.monotonic() >= stream_news_at):
                pool = [x for x in reaction_pool("buh", "stream_news")
                        if str(x[1]) not in STREAM_NEWS_USED]
                if pool:
                    stream_news_at = time.monotonic() + random.uniform(900, 1500)
                    buh_add(time.monotonic() + random.uniform(5, 15), "stream_news")
                else:
                    stream_news_at = float("inf")
            # 29.11 (аудит B.6): сами опросы (зрители/чат/подписчики/superchat/питч/донаты) выполняет
            # фоновый _net_worker — здесь только НЕБЛОКИРУЮЩИЙ разбор готовых событий (reaction_pool
            # и очередь трогаем по-прежнему из главного потока); сеть главный цикл больше не ждёт
            while True:
                try:
                    kind, d_lo, d_hi = net_q.get_nowait()
                except _queue_mod.Empty:
                    break
                if not STREAM_ON[0] and _is_stream_buh(kind):
                    continue                   # 03.12: режим выключен — влетевшее стрим-событие мимо buh_q
                if reaction_pool("buh", kind):       # вложенные пулы плоские: viewers__zero и т.п.
                    buh_add(now + random.uniform(d_lo, d_hi), kind)
            # 02.12 (stream_chat_reply_pilot): сообщения чата из сетевого потока — в маршрутизатор
            # (неблокирующе; сами ответы — ниже, в driving при свободном эфире)
            if STREAM_ON[0] and cfg.get("stream_chat_reply_pilot"):
                while True:
                    try:
                        msg = chat_q.get_nowait()
                    except _queue_mod.Empty:
                        break
                    chat_router.ingest(msg, now, log=log)
            else:
                # режим выключен: очередь выгребаем впустую, pending чистим — старые сообщения
                # не всплывут после повторного включения режима стрима (ревью 02.12)
                while True:
                    try:
                        chat_q.get_nowait()
                    except _queue_mod.Empty:
                        break
                chat_router.pending.clear()
            # the accountant's voice message (phone, not CB): plays while the game runs, after the delay
            # 16.12 (стрим #27): голосовое НЕ перебивает активную рекламу (ads.py играет напрямую,
            # мимо PLAYER) и играющий плеер — buh_q просто ждёт следующей итерации главного цикла
            if (buh_q and st in ("driving", "engine_off") and not op.pending and not PLAYER.playing
                    and not ads.is_playing() and time.monotonic() >= buh_q[0][0]):
                _, kind = buh_q.pop(0)
                pool = _buh_pool(kind)
                if pool:
                    if kind == "stream_news":
                        unused = [x for x in pool if str(x[1]) not in STREAM_NEWS_USED] or pool
                    else:
                        # 01.12 (стрим #21, заметка #2): без повторов на всю сессию по kind; пул иссяк —
                        # сброс цикла, и первой не звучит последняя wav (BUH_LAST — стык цикла без дубля)
                        unused = [x for x in pool if str(x[1]) not in BUH_USED.get(kind, set())]
                        if not unused:
                            BUH_USED[kind] = set()
                            unused = [x for x in pool if str(x[1]) != BUH_LAST.get(kind)] or pool
                    actor, wav = random.choice(fresh_first(unused))
                    heard(wav)
                    if kind == "stream_news":
                        STREAM_NEWS_USED.add(str(wav))   # 19.11: каждая новость — раз за сессию
                    else:
                        BUH_USED.setdefault(kind, set()).add(str(wav))
                        BUH_LAST[kind] = str(wav)
                    log(f"голосовое от бухгалтерии: {kind}")
                    ping = snd(FX / "phone_ping.wav")
                    if ping.exists():
                        PLAYER.file(ping, allow_engine_off=True)         # 29.11 (аудит B.5)
                        PLAYER.idle(0.6, allow_engine_off=True)
                    PLAYER.file(wav, allow_engine_off=True)
                    next_at = max(next_at, driving_s + 30)
                continue
            if st != "driving" or op.pending:
                continue
            driving_s += dt
            # 18.12 (streamer_director_pilot): «Режиссёр за кадром» — хук для Shorts на свободном эфире стрима.
            # Звук идёт общим выходом PLAYER.file (без актёра — студийная аппаратная, не рация), обрыв по ПТТ/паузе.
            if (stream_dir is not None and st == "driving" and STREAM_ON[0]
                    and not op.pending and not op.waiting and not PLAYER.playing
                    and not ads.is_playing() and not hush):
                sd_item = stream_dir.pop_ready(now, stream_on=STREAM_ON[0], driving=(st == "driving"), busy=False, suppressed=bool(DIRECTOR and cfg.get("director_pilot") and DIRECTOR.suppress_noise(now)))
                if sd_item:
                    if OVERLAY:
                        OVERLAY.director(sd_item["id"], sd_item["text"], sd_item["has_mat"], dur=14.0)
                    log(stream_dir.format_log_line(sd_item))
                    chain_ok = True
                    for part in (sd_item.get("ping"), sd_item.get("intro")):
                        if part is not None and PLAYER.file(part) in ("paused", "ptt"):
                            chain_ok = False
                            break
                    if chain_ok and PLAYER.idle(0.35):
                        PLAYER.file(sd_item["hook"])
                    next_at = max(next_at, driving_s + 25)
                    continue
            # 18.12 (return_back_pilot): первый свободный тик езды — приветствие вернувшегося игрока.
            # Пул reactions/return_back/<tier> ещё не озвучен -> 1 запись в лог и сброс без ошибки.
            if (return_back_pending and DIRECTOR is not None and not hush and not op.waiting
                    and not PLAYER.playing and not ptt.down and not convoy.GUEST_PTT_DOWN[0]):
                _rb_tier = DIRECTOR.pending_return_tier
                if not _rb_tier:
                    return_back_pending = False
                else:
                    _rb_pool = reaction_pool("return_back", _rb_tier)
                    if not _rb_pool:
                        log(f"режиссёр: пул return_back/{_rb_tier} ещё не озвучен — возвращение пропущено")
                        DIRECTOR.clear_pending()
                        return_back_pending = False
                    else:
                        _rb_pick = deck.choose(_rb_pool)
                        if _rb_pick is None:
                            log(f"режиссёр: никого из пула return_back/{_rb_tier} нет в зоне — пропуск")
                            DIRECTOR.clear_pending()
                            return_back_pending = False
                        elif PLAYER.file(_rb_pick[1], _rb_pick[0]) == "ok":
                            log(f"режиссёр: возвращение игрока ({_rb_tier}, {_rb_pick[0]})")
                            deck.on_air.add(_rb_pick[0])
                            DIRECTOR.clear_pending()
                            return_back_pending = False
                            next_at = max(next_at, driving_s + random.uniform(20, 40))
                            continue
            # your hired driver passing by: one line, his own voice (tied to his id), not more than 1 per 8 min
            if hq and not hush:
                now_ = time.monotonic()
                hq = [q for q in hq if now_ - q[3] < 300]
                if hq and now_ >= hq[0][0] and now_ - last_hired > 480:
                    _, k_, kind_, _ = hq.pop(0)
                    voices = sorted({a for a, _ in reaction_pool("hired", kind_)})
                    if voices:
                        a_ = voices[int(hashlib.md5(k_.encode()).hexdigest(), 16) % len(voices)]
                        pick = line_of("hired", kind_, a_)
                        if pick:
                            log(f"эфир: твой водитель {k_} ({a_}, {kind_})")
                            PLAYER.file(pick[1], a_)
                            last_hired = now_
                            next_at = max(next_at, driving_s + random.uniform(20, 40))
                            continue
            # living highway lines first: "опять пересеклись", warnings, weather (after his hello)
            if wq:
                now_ = time.monotonic()
                wq = [q for q in wq if now_ - q[3] < 180 and world and q[2] in world.inside]
                ready = next((q for q in wq if (q[1] in ("meet_again", "teleport", "vityok_wedding", "dlc_iceland",
                                                       "calm_vityok") or q[2] in deck.on_air)
                              and (hush or q[1].startswith("warn_") or driving_s >= wq_until)), None)
                if ready and ready[1] == "meet_again" and \
                        time.monotonic() - getattr(PLAYER, "spoke_at", {}).get(ready[2], -1e9) < 600.0:
                    # 28.11 вечер (стрим #19, 20:17:41 — «Профессор здоровается после того, как я с ним
                    # уже поговорил»): meet_again встало в очередь встречи ДО диалога, а прозвучало
                    # сразу после его последнего ответа. Заплатка (решение Шефа): повторное приветствие
                    # не играем, если актёр отвечал в диалоге меньше 10 минут назад (настоящие секунды;
                    # монotonic, пауза игры на длительность запрета не влияет — только свежесть эфира).
                    wq.remove(ready)
                    log(f"эфир: {ready[0]}/{ready[1]} ({ready[2]}) пропущен — свежий диалог, "
                        f"повторное приветствие не нужно")
                    ready = None
                if ready and driving_s > 4:
                    if hush:
                        # 11.11: «помолчим» — приветствия не доигрываем и не копим, пропускаем; остальное ждёт конца тишины
                        if ready[1] in ("meet_again", "teleport") or ready[0] == "teleport":
                            wq.remove(ready)
                            log(f"тишина: приветствие {ready[0]}/{ready[1]} ({ready[2]}) пропущено")
                        continue
                    wq.remove(ready)
                    g_, k_, a_, _ = ready[:4]
                    if g_ == "quest":
                        # свадебная арка: ступени строго по порядку (5-й элемент — индекс ступени)
                        pool = reaction_pool("quest", k_)
                        idx = min(ready[4] if len(ready) > 4 else 0, len(pool) - 1)
                        pick = pool[idx] if pool else None
                    else:
                        pick = line_of(g_, k_, a_)
                    if pick:
                        log(f"эфир: {g_}/{k_} ({a_})")
                        PLAYER.file(pick[1], a_)
                        deck.spoken[a_] = deck.spoken.get(a_, 0) + 1
                        if world and g_ == "teleport":
                            world.teleport_witness.pop(a_, None)     # отыграли «ты исчез с трассы»
                    next_at = max(next_at, driving_s + random.uniform(20, 45))
                    if not ready[1].startswith("warn_"):
                        wq_until = driving_s + random.uniform(25, 45)   # следующее приветствие — с паузой
                    continue
            # silence guard: driving and nothing with a voice for max_silence -> pull somebody in
            if PLAYER.voices != seen_voices:
                seen_voices, quiet_drive = PLAYER.voices, 0.0
                if world:                                 # 23.11: метка «наши говорили» для вентиля — РЕАЛЬНЫЕ секунды
                    foreign_valve["last_our_s"] = time.monotonic()
            quiet_drive += dt
            # 01.12: порог каждый тик — явный max_silence_s из config.json в приоритете, иначе уровень «Эфир»;
            # вычисляем здесь, а не до цикла: переключение уровня в трее меняет порог сразу
            cur_max_silence = float(cfg["max_silence_s"]) if cfg.get("max_silence_s") is not None \
                else float(cfg.get("air_max_silence_s", 240))
            if quiet_drive > cur_max_silence:
                quiet_drive = cur_max_silence - 75                   # look again in 75 s
                if world and world.inside:
                    log("сторож тишины: в зоне есть люди — пусть говорят")
                    next_at = min(next_at, driving_s)
                else:
                    log("сторож тишины: никого рядом — зову встречного, пока эфир иностранцу")
                    if world:
                        world.quiet = world.quiet_s + 1          # a meeting on the next world step
                    foreign_valve["force"] = True                # and something on air right now
            # 22.11: ночной мистик (x_ru_night, пул night_mystic/ru) — ТОЛЬКО в окне 00:00–04:00
            # игрового времени; дневное расписание проезжих/филлеров не тронуто
            if (world and not hush and st == "driving" and not op.pending and not op.waiting
                    and world.game_min is not None
                    and (world.game_min % 1440) < 4.0 * 60.0
                    and time.monotonic() >= _next_mystic[0]):
                pool = reaction_pool("night_mystic", "ru")
                if pool:
                    pick = random.choice(fresh_first(pool))
                    heard(pick[1])
                    if PLAYER.file(pick[1]) == "ok":
                        _next_mystic[0] = time.monotonic() + random.uniform(180, 360)
                        foreign_valve["last_our_s"] = time.monotonic()   # 03.12: мистик — наш голос, вентиль проезжих давим
                        gm = world.game_min % 1440       # 24.11: диагностика игровых часов (заметка Дмитрия 15:43)
                        log(f"эфир: ночной голос в эфире (night_mystic/ru/{Path(pick[1]).name}), игровые часы "
                            f"{int(gm) // 60:02d}:{int(gm) % 60:02d}")
                        next_at = max(next_at, driving_s + random.uniform(15, 30))
                        continue
            # 23.11 (автобусный DLC): bus/tease и bus/respect — только когда игрок за рулём автобуса
            # (vehicle id из RenCloud @2428, паттерны в cfg["bus_ids"]). Пула в данных ещё нет
            # (tools/add_bus_lines.py, запускает оркестратор) — молча пропускаем, не дёргая чтение.
            if world and not hush and st == "driving" and not op.pending and not op.waiting:
                now_b = time.monotonic()
                _bus_played = False
                for _bk, _bnext, _bspan in (("tease", _next_bus_tease, (2400.0, 3600.0)),
                                             ("respect", _next_bus_respect, (1500.0, 2700.0))):
                    if now_b < _bnext[0]:
                        continue
                    if not bus.is_bus(cfg.get("bus_ids")):
                        break                            # не автобус — таймеры не трогаем
                    pool = reaction_pool("bus", _bk)
                    if not pool:
                        _bnext[0] = now_b + 300.0        # пула нет — переспросить через 5 минут
                        continue
                    pick = random.choice(fresh_first(pool))
                    heard(pick[1])
                    if PLAYER.file(pick[1], pick[0]) == "ok":
                        _bnext[0] = now_b + random.uniform(*_bspan)
                        log(f"эфир: автобусный пул (bus/{_bk})")
                        next_at = max(next_at, driving_s + random.uniform(15, 30))
                        _bus_played = True
                        break
                if _bus_played:
                    continue
                # bus/night — то же игровое окно 00:00–04:00, что у night_mystic, но только в автобусе
                if (world.game_min is not None and now_b >= _next_bus_night[0]
                        and (world.game_min % 1440) < 4.0 * 60.0
                        and bus.is_bus(cfg.get("bus_ids"))):
                    pool = reaction_pool("bus", "night")
                    if pool:
                        pick = random.choice(fresh_first(pool))
                        heard(pick[1])
                        if PLAYER.file(pick[1], pick[0]) == "ok":
                            _next_bus_night[0] = now_b + random.uniform(600, 1200)
                            gm = world.game_min % 1440   # 24.11: диагностика игровых часов
                            log(f"эфир: ночной автобусный пул (bus/night), игровые часы "
                                f"{int(gm) // 60:02d}:{int(gm) % 60:02d}")
                            next_at = max(next_at, driving_s + random.uniform(15, 30))
                            continue
                    else:
                        _next_bus_night[0] = now_b + 300.0
            # a foreign driver passing by — 22.11: плавающий вентиль (foreign_per_hour за РЕАЛЬНЫЙ час,
            # насыщение, анти-какофония 60 реальных секунд после наших, разнообразие языков, ночью реже)
            if world and FOREIGN and not hush:
                p_fv, ok_gap = foreign_valve_tick(foreign_valve, cfg, time.monotonic(), world.game_min, _fv_random())
                if ok_gap and not op.pending and not op.waiting and _fv_random().random() < p_fv:
                    country = world.country_at()
                    lang = foreign_lang_choice(COUNTRY_LANG.get(country), _fv_random())
                    pool = reaction_pool("foreign", lang)
                    if pool:
                        actor, wav = random.choice(fresh_first(pool))
                        heard(wav)
                        x, sr = sf.read(wav, dtype="float32")
                        tmp = _tmp_wav("_foreign.wav")   # 29.11 (аудит A.11): %TEMP%\kanal15, не ROOT
                        # 28.11 вечер (решение Шефа по разбору стрима #19): дистанция degrade
                        # сужена до 0.3–0.6 — проезжий слышнее, помех и выпадений меньше
                        sf.write(tmp, degrade(x, sr, random.uniform(0.3, 0.6)), sr)
                        log(f"эфир: проезжий иностранец ({lang}, вы в стране {COUNTRY_RU.get(country, country or 'неизвестной')})")
                        if OVERLAY:
                            # 23.11 (стрим #14): субтитр = русский перевод реплики (поле "ru"), как в foreign_reply,
                            # а не безликое «говорит по-фински»; actor из пула foreign — x_<lang>
                            OVERLAY.said(_rel(wav), actor, len(x) / sr if sr else None)
                        PLAYER.file(tmp)
                        FOREIGN_LAST[:] = [lang, time.monotonic(), 0]
                        foreign_valve_note_play(foreign_valve, time.monotonic(), lang)
                        # 22.11 (foreign80): с шансом наш водитель, знающий язык, откликнется на филлер
                        # 05.12 (журнал Сергея): только языки из LANG_SPEAKERS — иначе для «ru» через 4-9 с
                        # в лог сыпалось ложное «проезжему ответить некому (языка не знает никто из зоны)»
                        if (lang in LANG_SPEAKERS and random.random() < FOREIGN_ANS_P
                                and time.monotonic() - FOREIGN_ANS[0] > FOREIGN_ANS_COOLDOWN
                                and not FOREIGN_ANS[1]):
                            FOREIGN_ANS[1] = (time.monotonic() + random.uniform(4.0, 9.0),
                                              lang, foreign_type(lang, wav))
                        next_at = max(next_at, driving_s + 15)
                        continue
            # 25.11 (ads_pilot): местная реклама — тот же вентиль, что стенд build/ads150/sim_ads.py;
            # живой диалог/тангента выше (D2 — очередь длиной 1 внутри ads.tick)
            if cfg.get("ads_pilot") and world and world.px is not None and st == "driving":
                try:
                    if not ads._state["_inited"]:
                        ads.init(world.cities)
                    # 29.11 (аудит B.7): тик рекламы — раз в ~1.0 с, не 20 Гц (иначе ~72k событий/час
                    # в журнал и полный обход 397 городов каждые 50 мс)
                    _now_ads = time.monotonic()
                    if _now_ads - last_ads_tick >= 1.0:
                        last_ads_tick = _now_ads
                        if (DIRECTOR is not None and cfg.get("director_pilot")
                                and DIRECTOR.suppress_noise(_now_ads)):
                            if _now_ads >= getattr(DIRECTOR, "_suppress_logged_until", 0.0):
                                DIRECTOR._suppress_logged_until = max(_now_ads + 30.0, getattr(DIRECTOR, "quiet_after_peak_until", 0.0))
                                log("режиссёр: реклама придержана (пик/тихое окно)")
                        else:
                            air_busy = bool(op.pending or op.waiting or PLAYER.playing or ptt.down)
                            ads.tick(_now_ads, world.px, world.pz, world.pspeed, True, air_busy,
                                     city_id=raw_job_dest or None,
                                     country_lang=COUNTRY_LANG.get(world.country_at()))
                except Exception as e:
                    log(f"ads: {e!r}")

            # 02.12 (stream_chat_reply_pilot): «Чат отвечает трассе» — обращение зрителя при
            # свободном эфире. Ответ — как гостю (op.guest_pending -> GUEST_QUIET в answer_op):
            # дружба и настроение игрока не меняются. Сырой текст зрителя в оверлей не идёт
            # НИКОГДА: на время _decide оверлей отключаем (приём «PLAYER.game = None» ниже).
            if (STREAM_ON[0] and cfg.get("stream_chat_reply_pilot") and st == "driving"
                    and not hush and not ptt.down and not op.pending and not op.waiting
                    and not PLAYER.playing and not convoy.GUEST_PTT_DOWN[0]):
                cev = chat_router.pop_ready(
                    now,
                    in_range_fn=lambda who: bool(world and who in world.inside
                                                 and not deck.offline(who)),
                    is_night_fn=lambda: bool(world and world.game_min is not None
                                             and (world.game_min % 1440) < 4.0 * 60.0),
                    log=log)
                if cev is not None:
                    author = streamchat.safe_author(cev.get("author", ""))
                    if cev["kind"] == "ad":
                        try:
                            if not ads._state["_inited"]:
                                ads.init(world.cities)
                            if world and world.px is not None \
                                    and ads.trigger_now(now, world.px, world.pz, False,
                                                        city_id=raw_job_dest or None):
                                chat_router.commit(cev, now)
                                log(f"чат-эфир: {cev['platform']}:{author} → !реклама (ad)")
                                next_at = max(next_at, driving_s + 15)
                                continue
                            log("чат-эфир: !реклама пропущена (вне трассы или занято)")
                        except Exception as e:
                            log(f"чат-эфир: реклама по запросу не удалась ({e!r})")
                    elif cev["kind"] == "mystic":
                        pool = reaction_pool("night_mystic", "ru")
                        if pool:
                            pick = random.choice(fresh_first(pool))
                            if PLAYER.file(pick[1]) == "ok":     # эфир реально взял реплику — только
                                heard(pick[1])                   # тогда commit (ревью 02.12)
                                if OVERLAY:
                                    OVERLAY.chat(cev["platform"], author, "!байка")
                                log(f"чат-эфир: {cev['platform']}:{author} → !байка (night_mystic/ru)")
                                chat_router.commit(cev, now)
                                next_at = max(next_at, driving_s + 15)
                                continue
                            log("чат-эфир: !байка не сыграла (эфир занят/ошибка)")
                        else:
                            log("чат-эфир: !байка — пул night_mystic/ru пуст, пропуск")
                    elif cev["kind"] in ("actor", "buh", "rollcall", "joke"):
                        # 02.12 (пул reactions.viewer): подкол стримера/четвёртая стена из чата —
                        # сразу озвученная реплика, МИМУЯ op._decide (ложные стемы
                        # «поворот/тормоза/супермаркет» не должны перебивать подкол/четвёртую стену)
                        # 04.12: + troll (подкол самого водителя) — текст вопроса едет в
                        # op.viewer_text для тематического выбора отбивки (answer() читает/обнуляет)
                        if cev.get("viewer_kind") in ("roast_driver", "fourth_wall", "troll") \
                                and any(x[0] == cev["who"]
                                        for x in reaction_pool("viewer", cev["viewer_kind"])):
                            op.pending = (now + random.uniform(1.6, 2.0), "viewer",
                                          cev["viewer_kind"], cev["who"], cev["who"])
                            op.viewer_text = cev["text"]
                            op.chat_intro_actor = None       # 06.12: старая подводка чата не прилипает
                            op.chat_intro_kind = "intro"
                        else:
                            op.viewer_text = None            # не troll — старый текст подкола не тащим
                            ov_saved, OVERLAY = OVERLAY, None    # сырой текст зрителя — не в оверлей
                            GUEST_QUIET[0] += 1                  # гость/чат: notes.log, HUSH/CARE-окна,
                            try:                                 # поручения и дружба игрока не трогаются
                                op._decide(cev["text"], False, None, now, heard=True)
                            finally:
                                GUEST_QUIET[0] -= 1
                                OVERLAY = ov_saved
                            # страховка: чат не включает/выключает режим стрима и не запускает «помолчим»
                            if op.pending and op.pending[1] == "intent" \
                                    and op.pending[2] in ("stream", "stream_on", "stream_off", "hush"):
                                op.pending = None
                            # 02.12 (пул reactions.viewer): озвученный ответ зрителю, если пул знает
                            # этого актёра. 06.12 (разбор стрима #24): живой pending (заглушка
                            # dunno/not_heard/ack/greet) НЕ затираем — viewer/reply едет подводкой
                            # (chat_intro_kind="reply", играет answer_op), реальный ответ — следом.
                            has_reply = any(x[0] == cev["who"]
                                            for x in reaction_pool("viewer", "reply"))
                            if op.pending is None:
                                if has_reply:                # тишина -> сам reply и есть ответ
                                    op.pending = (now + random.uniform(1.6, 2.0), "viewer", "reply",
                                                  cev["who"], cev["who"])
                                    op.chat_intro_actor = None
                                    op.chat_intro_kind = "intro"
                            elif (op.pending[1], op.pending[2]) in (
                                    ("player", "dunno"), ("player", "not_heard"),
                                    ("player", "ack"), ("player", "greet")):
                                if cev["who"] == "buh" and op.pending[2] in ("not_heard", "ack"):
                                    # 06.12: у buh нет player/not_heard и player/ack — есть dunno/greet
                                    op.pending = (op.pending[0], "player", "dunno",
                                                  op.pending[3], op.pending[4])
                                if has_reply:
                                    op.chat_intro_actor = cev["who"]
                                    op.chat_intro_kind = "reply"
                                else:
                                    op.chat_intro_actor = None
                                    op.chat_intro_kind = "intro"
                            else:
                                # 04.12 (разбор стрима #23): обычный интент из чата (where/family/song/
                                # how_are_you/horn/joke...) открываем подводкой «отвечаю чату»
                                # (viewer/intro в answer_op); для viewer-пулов и не-actor — без подводки
                                op.chat_intro_actor = cev["who"] if (cev["kind"] == "actor"
                                                                     and op.pending[1] != "viewer") else None
                                op.chat_intro_kind = "intro"
                        if op.pending:
                            op.guest_pending = True          # ответ зрителю: дружба/настроение не пишутся
                            if cev["kind"] == "actor":
                                target_label = (ACTORS.get(cev["who"]) or {}).get(
                                    "name", cev["who"]).split(" (")[0]
                            elif cev["kind"] == "buh":
                                target_label = "Бухгалтерии"
                            else:
                                target_label = cev["target"]
                            if OVERLAY:
                                OVERLAY.chat(cev["platform"], author, target_label)
                            chat_router.commit(cev, now)
                            log(f"чат-эфир: {cev['platform']}:{author} → {target_label} ({cev['kind']})")
                            continue

            # 22.11 (foreign80): наш отвечает проезжему — знает язык, в зоне, кулдаун
            if FOREIGN_ANS[1] and time.monotonic() >= FOREIGN_ANS[1][0] and world and not hush:
                _, lang, ft = FOREIGN_ANS[1]
                FOREIGN_ANS[1] = None
                here = [a for a in LANG_SPEAKERS.get(lang, ()) if a in world.inside and not deck.offline(a)]
                pool = reaction_pool("foreign_ans", f"{lang}__{ft}") if ft else []
                if not pool:                       # филлер без типа (старые) — любой ответ на языке
                    for t2 in FOREIGN_ANS_TYPES:
                        pool += reaction_pool("foreign_ans", f"{lang}__{t2}")
                pool = [p for p in pool if p[0] in here]
                if pool:
                    actor, wav = random.choice(fresh_first(pool))
                    heard(wav)
                    if PLAYER.file(wav, actor) == "ok":
                        FOREIGN_ANS[0] = time.monotonic()
                        log(f"эфир: {actor} отвечает проезжему ({lang}, тип {ft or 'любой'})")
                        next_at = max(next_at, driving_s + 8)
                        continue
                log("эфир: проезжему ответить некому (языка не знает никто из зоны)")
            # far-away chatter near a big city when nobody is in range
            if world and not world.inside and not hush:
                murmur_acc += dt
                if murmur_acc >= next_murmur and world.near_big_city():
                    play_murmur(world)
                    murmur_acc, next_murmur = 0.0, random.uniform(90, 200)
            if driving_s >= next_at and time.monotonic() < HUSH_UNTIL[0]:
                next_at = driving_s + 20                 # «помолчим»: болтовня ждёт, проверим через 20 с
            elif driving_s >= next_at:
                # 2026-11-06: two or more near you — now and then one asks the channel, another answers
                if random.random() < ASK_P and air_ask(deck):
                    driving_s = 0.0
                    next_at = _stream_gap(cfg) * (DIRECTOR.gap_multiplier(time.monotonic())
                                                  if DIRECTOR and cfg.get("director_pilot") else 1.0)
                    if next_k is not None:
                        next_k = random.uniform(*kgap)
                    continue
                p = deck.draw()
                if not p:                                # nobody in range (or nothing allowed): try later
                    next_at = driving_s + 20
                    continue
                log(f"эфир: {p} ({mood_name(p.split('/')[0])})")
                r = PLAYER.item(p)
                if r == "paused":
                    log("  прервано (пауза)")
                elif r == "ok":
                    if DIRECTOR is not None:
                        DIRECTOR.on_event("phrase", time.monotonic())
                    if deck.is_greeting(p):
                        greet_reply(deck, cfg, p.split("/")[0])
                driving_s = 0.0
                next_at = _stream_gap(cfg) * (DIRECTOR.gap_multiplier(time.monotonic())
                                              if DIRECTOR and cfg.get("director_pilot") else 1.0)
                if next_k is not None:  # timers count driving seconds since the last phrase
                    next_k = random.uniform(*kgap)
            elif next_k is not None and driving_s >= next_k and next_at - driving_s > 20:
                PLAYER.file(random.choice(fx))
                next_k = driving_s + random.uniform(*kgap)
        except Exception as e:  # never let one bad moment kill the radio
            import traceback
            log(f"ошибка: {e!r} @ " + " | ".join(x.strip().split("\n")[-1] for x in traceback.format_tb(e.__traceback__)[-2:]),
                tb="".join(traceback.format_exception(type(e), e, e.__traceback__)))
            time.sleep(1)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        pass
    except Exception:                         # windowless exe: a startup error must not vanish silently
        import traceback
        tb = traceback.format_exc()
        try:
            with open(ROOT / "crash.log", "a", encoding="utf-8") as f:
                f.write(f"\n{datetime.now():%Y-%m-%d %H:%M:%S}\n{tb}")
        except OSError:
            pass
        if WINDOWLESS:                 # 29.11 (аудит B.1): иначе уходит в else: raise — английский «Failed to execute script»
            ctypes.windll.user32.MessageBoxW(None, "«Канал 15» не запустился:\n\n" + tb.strip().splitlines()[-1] +
                                             f"\n\nПодробности: {ROOT / 'crash.log'}", "Канал 15", 0x10)
        else:
            raise
