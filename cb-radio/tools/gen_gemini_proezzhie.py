# -*- coding: utf-8 -*-
"""Пакетная генерация 72 реплик проезжих через Gemini TTS REST API (Voice Design).

Скоуп (манифест build/gemini_proezzhie/manifest_72.json):
  foreign/ru 1..34 (34), night_mystic/ru 1..25 без 12,14 (23), streambot/ru 1..15 (15).
Не трогает: foreign/ru 35..48 (Петр), night_mystic/ru 26..31 (Петр), 12,14 (Тень).

Режимы (ровно один обязателен):
  --validate                     жёсткая офлайн-проверка манифеста (stdlib only, без сети и ключа)
  --run (--only id1,id2 | --all) синтез -> dry 48 кГц -> GigaAM QA -> air через render_air_proezzhie
  --rerender-air (--only id1,id2 | --all)  офлайн-перерендер air из существующего dry
                                 (без ключа и сети; нужен venv со звуком: cab/gen_level3/remix -> torch)
  --cleanup-voices               dry-run список voice_id; с --confirm-cleanup — DELETE
Склейка примеров: --stitch-out <path> (только с --run/--rerender-air) — все air, успешно
  обработанные в этом запуске, в один WAV 48 кГц PCM_16 с паузой 1.5 с тишины между фразами.

Пайплайн --run на id:
  1. POST /v1beta/voices (Voice Design по voice_prompt/gender) — voice_id в state.json
  2. POST /v1beta/interactions (text verbatim + style) -> base64 RIFF WAV 24 кГц 16-bit mono
  3. dry/<id>_dry.wav: ресемпл 24k->48k, ФВЧ ~80 Гц, trim тишины (-45 dBFS, 30 мс поле,
     5 мс fades), норма активной речи к -18.0 dBFS, limiter <= -1.0 dBFS, PCM_16
  4. QA: GigaAM v3 на dry (16 кГц), sim vs norm(text), анти-тег проверка tag_leak_suspect
  5. air/<id>.wav: render_air_proezzhie(dry, actor, rng=remix.seed(section, index, id), style) —
     кабина cab.with_bed -> радиотракт gen_level3 (band+tanh+band, фединг) -> несущая ->
     активный RMS тела -18.0 dBFS (шёпотные style тише: whisper -21.5, hushed -20.0;
     пик <= -3.0 dBFS) -> реальная тангента
     (ptt_press_click/ptt_release_hiss), PCM_16; в state.json пишется air_metrics
     {act_rms_db, floor15_db, peak_db, dur_s}

Ключ читается из build/gemini_key.txt (как tools/gemini_llm.py): НИКОГДА не печатается
и не пишется в state.json (save_state аварийно прерывается, если ключ просочился в дамп).

Окружения:
  build\\venv — синтез/dry/QA (requests, numpy, soundfile, scipy, sherpa_onnx; torch НЕТ);
  эфирный рендер идёт через remix.py -> gen_level3.py, которому нужен torch — полный --run
  запускать в venv генерации звука (иначе скрипт остановится ДО первого API-вызова).
"""
import argparse
import base64
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent          # cb-radio/tools/
WS_ROOT = HERE.parents[1]                       # корень воркспейса
KEY_FILE = WS_ROOT / "build" / "gemini_key.txt"
LEVEL3_JSON = HERE.parent / "phrases" / "level3_eleven.json"

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
TTS_MODEL = "gemini-3.8-flash-tts"
SR_OUT = 48000
RETRY_STATUS = {429, 500, 502, 503, 504}        # до 4 ретраев, паузы 3/6/12/24 с
BACKOFF_S = (3, 6, 12, 24)

HIGHPASS_HZ = 80.0
TRIM_DB = -45.0
TRIM_PAD_S = 0.030                              # мягкое поле 25-40 мс
TRIM_FADE_S = 0.005
NORM_TARGET_DB = -18.0
NORM_ACTIVE_DB = -40.0
PEAK_LIM_DB = -1.0

# ------------------------------------------------------- эфирный рендер (air)
# Профили кабины/рации для проезжих: ночной (x_ru_night) и дневной (x_ru, x_ru_f, x_ru_ash
# и всё остальное). Помехи рации — на уровне основных актёров (noise_db -30..-31).
AIR_CAB_DAY = {"road_db": -20, "window": 0.55, "wind_db": -22, "traffic": 0.12,
               "traffic_db": -20, "horn_chance": 0.08, "engine_db": -27, "rpm": 1450,
               "extras": []}
AIR_RADIO_DAY = {"noise_db": -31, "drive": 1.65, "roger_beep": False, "ptt_fx": True}
AIR_CAB_NIGHT = {"road_db": -21, "window": 0.35, "wind_db": -25, "traffic": 0.04,
                 "traffic_db": -22, "horn_chance": 0.0, "engine_db": -27, "rpm": 1250,
                 "extras": []}
AIR_RADIO_NIGHT = {"noise_db": -30, "drive": 1.60, "roger_beep": False, "ptt_fx": True}
AIR_ACT_RMS_DB = -18.0                          # активный RMS обычных фраз в эфире
AIR_ACT_TOL_DB = 0.3                            # допуск активного RMS после лимитера
AIR_FLOOR_DB = -32.0                            # порог активного окна 20 мс (= -18.0 - 14.0)
AIR_PRENORM_FLOOR_DB = -35.0                    # порог активного окна 20 мс на входе
AIR_PEAK_DB = -3.0                              # жёсткий потолок пика air
AIR_GAP_S = 1.5                                 # пауза тишины между фразами в --stitch-out
AIR_FLOOR_OFFSET_DB = 14.0                      # порог активного окна = target_rms_db - 14.0
AIR_WHISPER_STRONG_RMS_DB = -21.5               # активный RMS тела: whisper/near-whisper
AIR_WHISPER_STRONG_GAIN_DB = -3.5               # гейн голоса до радио-сатурации (шёпот)
AIR_WHISPER_SOFT_RMS_DB = -20.0                 # активный RMS тела: hushed/breathless
AIR_WHISPER_SOFT_GAIN_DB = -2.0                 # гейн голоса до радио-сатурации (приглушённые)
AIR_WHISPER_DRIVE = 1.35                        # мягкий drive шёпота — без хрипа от перегруза
WHISPER_STRONG_RE = re.compile(r"\b(near-whisper|whisper|whispered|whispering)\b", re.I)
WHISPER_SOFT_RE = re.compile(r"\b(hushed|breathless)\b", re.I)

TEXT_BAD_CHARS = re.compile(r"[()\[\]<>]")
CYRILLIC = re.compile(r"[а-яёА-ЯЁ]")
LATIN_RE = re.compile(r"[a-z]+")
PARASITE_STEMS = ("стиль", "голос", "пауз", "шепот", "раци")   # стиль/голос/пауза/шепотом/рация

# Ожидаемый скоуп 72 записей (неприкосновенные исключены: 35..48 Петр, 12,14,26..31 Тень/Петр)
EXPECTED_SCOPE = {("foreign/ru", i) for i in range(1, 35)}
EXPECTED_SCOPE |= {("night_mystic/ru", i) for i in range(1, 26) if i not in (12, 14)}
EXPECTED_SCOPE |= {("streambot/ru", i) for i in range(1, 16)}


# ----------------------------------------------------------------------- общее
def load_key():
    """-> ключ из build/gemini_key.txt. Содержимое никогда не печатается."""
    if not KEY_FILE.exists():
        raise SystemExit(f"нет файла ключа: {KEY_FILE}")
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        raise SystemExit(f"файл ключа пуст: {KEY_FILE}")
    return key


def load_manifest(path):
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"манифест не найден: {p}")
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"манифест не читается: {p}: {e}")
    if not isinstance(d, list):
        raise SystemExit(f"манифест должен быть списком: {p}")
    return d


def load_level3():
    return json.loads(LEVEL3_JSON.read_text(encoding="utf-8"))


def src_line(level3, section, index):
    """Строка реакции в level3_eleven.json по section вида 'foreign/ru' (index 1-based)."""
    group, kind = section.split("/", 1)
    return level3["reactions"][group][kind][index - 1]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state(out_dir):
    p = Path(out_dir) / "state.json"
    if not p.exists():
        return {"version": 1, "items": {}}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"state.json не читается ({p}): {e} — чинить вручную, иначе потеряем voice_id")
    if not isinstance(d, dict) or not isinstance(d.get("items"), dict):
        raise SystemExit(f"state.json битый ({p}): нет items — чинить вручную")
    return d


def save_state(out_dir, state, key):
    blob = json.dumps(state, ensure_ascii=False, indent=1)
    if key and key in blob:                      # страховка: ключ не должен попасть в state
        raise RuntimeError("внутренняя ошибка: ключ попал в state.json — запись отменена")
    tmp = Path(out_dir) / "state.json.tmp"
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, Path(out_dir) / "state.json")


# --------------------------------------------------------------------- validate
def cmd_validate(args):
    errors = []
    manifest = load_manifest(args.manifest)
    level3 = load_level3()

    if len(manifest) != 72:
        errors.append(f"записей {len(manifest)}, ожидалось 72")

    got = {(it.get("section"), it.get("index")) for it in manifest}
    for extra in sorted(got - EXPECTED_SCOPE):
        errors.append(f"лишняя запись вне скоупа: {extra[0]} {extra[1]}")
    for missing in sorted(EXPECTED_SCOPE - got):
        errors.append(f"нет записи из скоупа: {missing[0]} {missing[1]}")

    seen_ids = set()
    seen_prompts = {}
    n_female = 0
    for it in manifest:
        iid = it.get("id", "?")
        if iid in seen_ids:
            errors.append(f"дубль id: {iid}")
        seen_ids.add(iid)

        try:
            line = src_line(level3, it.get("section", ""), it.get("index"))
            if line.get("text") != it.get("text"):
                errors.append(f"{iid}: text не совпадает посимвольно с level3_eleven.json")
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            errors.append(f"{iid}: запись {it.get('section')}/{it.get('index')} не найдена в level3_eleven.json")

        if TEXT_BAD_CHARS.search(it.get("text", "")):
            errors.append(f"{iid}: в text есть запрещённые символы [()[]<>]")

        if it.get("gender") == "female":
            n_female += 1
        if (it.get("gender") == "female") != (it.get("actor") == "x_ru_f"):
            errors.append(f"{iid}: gender={it.get('gender')!r} при actor={it.get('actor')!r} "
                          f"(female строго для x_ru_f, остальные male)")

        vp = it.get("voice_prompt", "")
        if not vp.strip():
            errors.append(f"{iid}: пустой voice_prompt")
        elif vp in seen_prompts:
            errors.append(f"{iid}: voice_prompt совпадает с {seen_prompts[vp]}")
        else:
            seen_prompts[vp] = iid

        style = it.get("style", "")
        if not style.strip():
            errors.append(f"{iid}: пустой style")
        elif CYRILLIC.search(style):
            errors.append(f"{iid}: кириллица в style")

    if len(manifest) == 72 and n_female != 8:
        errors.append(f"female записей {n_female}, ожидалось 8 (x_ru_f)")

    for e in errors:
        print(f"ОШИБКА: {e}")
    print(f"проверено записей: {len(manifest)}, ошибок: {len(errors)}")
    return 1 if errors else 0


# ---------------------------------------------------------------------- API
def _is_rpd_429(status, data):
    """True, если 429 — дневная квота (RPD, «requests per day»), а не поминутная (RPM).

    Дневную квоту ретраями с паузами 3/6/12/24 с не пробить — только жечь время
    и плодить сиротские voice_id, поэтому такой 429 обрабатывается fail-fast.
    """
    if status != 429:
        return False
    msg = reason_of(data, status).lower()
    return "per day" in msg or "per_day" in msg


def api_post(path, body, key, timeout=180):
    """POST с ретраями на 429/5xx и сбои сети. -> (http_status, data|None). Ключ только в заголовке.

    Исключение: 429 с дневной квотой (RPD, _is_rpd_429) возвращается мгновенно,
    без backoff-ретраев — суточный лимит паузами в секунды не лечится.
    """
    import requests
    for attempt in range(1 + len(BACKOFF_S)):
        try:
            r = requests.post(API_ROOT + path, json=body, timeout=timeout,
                              headers={"Content-Type": "application/json", "x-goog-api-key": key})
            if r.status_code == 429:
                try:
                    data = r.json()
                except ValueError:
                    data = None
                if _is_rpd_429(429, data):
                    return 429, data               # дневная квота: ни сна, ни повторов
                if attempt < len(BACKOFF_S):       # RPM-лимит: обычный backoff
                    time.sleep(BACKOFF_S[attempt])
                    continue
                return 429, data
            if r.status_code in RETRY_STATUS and attempt < len(BACKOFF_S):
                time.sleep(BACKOFF_S[attempt])
                continue
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, None
        except requests.RequestException as e:
            if attempt < len(BACKOFF_S):
                time.sleep(BACKOFF_S[attempt])
                continue
            return -1, {"error": {"message": f"сеть/таймаут: {e.__class__.__name__}"}}


def api_delete(path, key, timeout=60):
    import requests
    for attempt in range(1 + len(BACKOFF_S)):
        try:
            r = requests.delete(API_ROOT + path, timeout=timeout, headers={"x-goog-api-key": key})
            if r.status_code in RETRY_STATUS and attempt < len(BACKOFF_S):
                time.sleep(BACKOFF_S[attempt])
                continue
            return r.status_code
        except requests.RequestException:
            if attempt < len(BACKOFF_S):
                time.sleep(BACKOFF_S[attempt])
                continue
            return -1


def reason_of(data, status):
    """Короткая причина из ответа API для state.json (без ключа, <=300 символов)."""
    if isinstance(data, dict):
        msg = data.get("error", {})
        if isinstance(msg, dict):
            msg = msg.get("message", "")
        if not msg:
            msg = json.dumps(data, ensure_ascii=False)
        return str(msg)[:300]
    return f"HTTP {status}, пустой или невалидный JSON ответ"


def create_voice(item, key):
    """Voice Design -> voice_id или None при ошибке."""
    body = {"store": True, "voice": {
        "model": TTS_MODEL,
        "type": "prompted",
        "display_name": f"k15_proezzhie_{item['id']}",
        "gender": item["gender"],
        "language_code": "ru-RU",
        "prompted": {"input": item["voice_prompt"]},
    }}
    status, data = api_post("/voices", body, key)
    if status < 200 or status >= 300 or not isinstance(data, dict):
        return None, status, data
    vid = data.get("id") or (data.get("voice") or {}).get("id")
    return vid, status, data


def extract_audio_b64(data):
    """base64 WAV из ответа /interactions: output_audio.data, фолбэк — steps[].content[] audio."""
    if not isinstance(data, dict):
        return None
    d = (data.get("output_audio") or {}).get("data")
    if d:
        return d
    try:
        return [c["data"] for s in data.get("steps", []) if s.get("type") == "model_output"
                for c in s.get("content", []) if c.get("type") == "audio"][-1]
    except (KeyError, IndexError, TypeError):
        return None


def synthesize(item, voice_id, key):
    body = {"model": TTS_MODEL,
            "input": [{"type": "user_input", "content": [{
                "type": "text",
                "text": item["text"],
                "annotations": [{"type": "speech_metadata", "style": item["style"]}],
            }]}],
            "response_format": {"type": "audio"},
            "generation_config": {"speech_config": [{"voice": voice_id}]}}
    status, data = api_post("/interactions", body, key)
    return extract_audio_b64(data), status, data


def delete_voice(voice_id, key):
    return api_delete(f"/voices/{voice_id}", key)


# ------------------------------------------------------------------- dry 48 кГц
def decode_wav(b64):
    """base64 RIFF WAV -> (mono float32, sr)."""
    import soundfile as sf
    raw = base64.b64decode(b64)
    x, sr = sf.read(io.BytesIO(raw), dtype="float32")
    if x.ndim > 1:
        x = x.mean(axis=1)
    return x, int(sr)


def trim_edges(x):
    """Trim краевой тишины: окна RMS 5 мс, порог -45 dBFS, поле 30 мс, fades 5 мс."""
    import numpy as np
    win = max(1, int(0.005 * SR_OUT))
    n = len(x) // win
    if n == 0:
        return x
    rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
    active = np.where(rms > 10 ** (TRIM_DB / 20))[0]
    if len(active) == 0:
        return x
    pad = int(TRIM_PAD_S * SR_OUT)
    a = max(0, active[0] * win - pad)
    b = min(len(x), (active[-1] + 1) * win + pad)
    y = x[a:b].copy()
    fade = int(TRIM_FADE_S * SR_OUT)
    if len(y) > 2 * fade:
        y[:fade] *= np.linspace(0.0, 1.0, fade)
        y[-fade:] *= np.linspace(1.0, 0.0, fade)
    return y


def normalize_active(x):
    """Норма активной речи (окна RMS > -40 dBFS, иначе общий RMS) к -18.0 dBFS."""
    import numpy as np
    win = max(1, int(0.02 * SR_OUT))
    n = len(x) // win
    ref = None
    if n:
        rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
        act = rms[rms > 10 ** (NORM_ACTIVE_DB / 20)]
        if len(act):
            ref = float(np.sqrt(np.mean(act ** 2)))
    if ref is None:
        ref = float(np.sqrt(np.mean(x ** 2)))
    if ref < 1e-9:
        ref = max(float(np.max(np.abs(x))) / 2.0, 1e-9)
    gain = 10 ** (NORM_TARGET_DB / 20) / ref
    return (x * gain).astype(np.float32)


def limit_peak(x):
    """Limiter <= -1.0 dBFS: мягкий tanh-клип, затем строго под потолок."""
    import numpy as np
    lim = 10 ** (PEAK_LIM_DB / 20)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak <= lim:
        return np.clip(x, -1.0, 1.0).astype(np.float32)
    drive = 2.0
    y = np.tanh(x * drive) / np.tanh(drive)
    y *= lim / (float(np.max(np.abs(y))) + 1e-12)
    return np.clip(y, -1.0, 1.0).astype(np.float32)


def prepare_dry(x, sr):
    """24k mono -> сухой 48 кГц: ресемпл, ФВЧ 80 Гц, trim, норма -18, limiter -1."""
    import numpy as np
    from scipy.signal import butter, resample_poly, sosfiltfilt
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != SR_OUT:
        x = resample_poly(x, SR_OUT, int(sr)).astype(np.float32)
    sos = butter(2, HIGHPASS_HZ, btype="highpass", fs=SR_OUT, output="sos")
    x = sosfiltfilt(sos, x).astype(np.float32)
    x = trim_edges(x)
    x = normalize_active(x)
    return limit_peak(x)


def write_wav16(path, x):
    import soundfile as sf
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(p), x, SR_OUT, subtype="PCM_16")


# ---------------------------------------------------------------- эфирный рендер
def _check_air_render_deps():
    """Импорты cab/gen_level3/remix ДО создания dry/air и платных вызовов (fail-fast без torch)."""
    try:
        import cab
        import gen_level3
        import remix
    except ModuleNotFoundError as e:
        raise SystemExit(
            f"эфирный рендер недоступен ({e}). cab/gen_level3/remix тянут torch; "
            f"запускай --run/--rerender-air в venv генерации звука, иначе синтез пропадёт без air.")
    return cab, gen_level3, remix


def _win_rms(x, floor_db):
    """Активный RMS: среднее окон 20 мс с RMS > floor_db dBFS; None, если активных окон нет."""
    import numpy as np
    win = max(1, int(0.02 * SR_OUT))
    n = len(x) // win
    if n == 0:
        return None
    rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
    act = rms[rms > 10 ** (floor_db / 20)]
    if len(act) == 0:
        return None
    return float(np.sqrt(np.mean(act ** 2)))


def _band_limit_to(x, ceil_db):
    """Мягкий tanh-лимитер со строгим потолком ceil_db dBFS (как limit_peak, потолок параметром)."""
    import numpy as np
    lim = 10 ** (ceil_db / 20)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak <= lim:
        return np.clip(x, -1.0, 1.0).astype(np.float32)
    drive = 2.0
    y = np.tanh(x * drive) / np.tanh(drive)
    y *= lim / (float(np.max(np.abs(y))) + 1e-12)
    return np.clip(y, -lim, lim).astype(np.float32)


def _air_voice_mode(style, profile_drive):
    """Режим громкости по style -> (target_rms_db, voice_gain_db, drive).

    whisper/near-whisper -> тело -21.5 dBFS, голос -3.5 дБ до сатурации, drive 1.35;
    hushed/breathless    -> тело -20.0 dBFS, голос -2.0 дБ, drive 1.35;
    остальные            -> AIR_ACT_RMS_DB, гейн 0.0, drive профиля рации.
    """
    style = style or ""
    if WHISPER_STRONG_RE.search(style):
        return AIR_WHISPER_STRONG_RMS_DB, AIR_WHISPER_STRONG_GAIN_DB, AIR_WHISPER_DRIVE
    if WHISPER_SOFT_RE.search(style):
        return AIR_WHISPER_SOFT_RMS_DB, AIR_WHISPER_SOFT_GAIN_DB, AIR_WHISPER_DRIVE
    return AIR_ACT_RMS_DB, 0.0, profile_drive


def _to_air_loudness(body, target_rms_db=AIR_ACT_RMS_DB):
    """Активный RMS body к target_rms_db (окна > target_rms_db - 14.0: для -18.0 это прежние
    -32.0, тихий шёпот порогом не отсекается), пик строго <= AIR_PEAK_DB."""
    import numpy as np
    floor_db = target_rms_db - AIR_FLOOR_OFFSET_DB
    ref = _win_rms(body, floor_db)
    if ref is None:
        ref = float(np.sqrt(np.mean(body ** 2)))
    if ref < 1e-12:
        return body.astype(np.float32)
    lim = 10 ** (AIR_PEAK_DB / 20)
    y = body * (10 ** (target_rms_db / 20) / ref)
    for _ in range(4):                    # лимитер -> добор усиления в допуск ±AIR_ACT_TOL_DB
        y = _band_limit_to(y, AIR_PEAK_DB)
        ref = _win_rms(y, floor_db)
        if ref is None:
            break
        err = target_rms_db - 20.0 * np.log10(max(ref, 1e-12))
        if abs(err) <= AIR_ACT_TOL_DB:
            break
        peak = float(np.max(np.abs(y))) + 1e-12
        y = y * min(10 ** (err / 20), lim / peak)        # пик не вылезает за потолок
    return y.astype(np.float32)


def render_air_proezzhie(dry_x, actor_key, rng, style=""):
    """Эфир для проезжих: кабина cab.with_bed -> радиотракт gen_level3 -> несущая ->
    активный RMS тела по style (-18.0; шёпотные тише, см. _air_voice_mode; пик <= -3.0 dBFS)
    -> реальная тангента. -> float32."""
    import numpy as np
    import cab
    import gen_level3 as g
    if actor_key == "x_ru_night":
        cab_spec, radio_cfg = AIR_CAB_NIGHT, AIR_RADIO_NIGHT
    else:                                             # x_ru / x_ru_f / x_ru_ash — дневной профиль
        cab_spec, radio_cfg = AIR_CAB_DAY, AIR_RADIO_DAY
    target_rms_db, voice_gain_db, drive = _air_voice_mode(style, radio_cfg["drive"])

    x2 = cab.with_bed(dry_x, cab_spec, rng)
    ref = _win_rms(x2, AIR_PRENORM_FLOOR_DB)          # преднормализация: tanh(drive) везде одинаков
    if ref is None:
        ref = float(np.sqrt(np.mean(x2 ** 2)))
    v = np.clip(x2 * (10 ** (AIR_ACT_RMS_DB / 20) / max(ref, 1e-12)), -1.0, 1.0)
    if voice_gain_db < 0:                             # шёпот тише ещё ДО сатурации — без хрипа,
        v = v * g._db(voice_gain_db)                  # кабина/несущая остаются естественными

    v = g._band(v, 320, 3000)                         # радиотракт как в gen_level3.radio
    v = np.tanh(v * drive) / np.tanh(drive)
    v = g._band(v, 300, 3200, 2)
    t = np.arange(len(v)) / g.SR                      # лёгкий фединг 0.2..0.6 Гц, depth 0.12
    fade = 1.0 - 0.12 * (0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(0.2, 0.6) * t
                                            + rng.uniform(0, 6.3)))
    v = v * fade

    pre_carrier = int(0.10 * g.SR)                    # несущая поверх голоса
    body = np.zeros(pre_carrier + len(v))
    carrier = g._noise(len(body), rng) * g._db(radio_cfg["noise_db"] + rng.uniform(-1.5, 1.5))
    carrier[: int(0.01 * g.SR)] *= np.linspace(0, 1, int(0.01 * g.SR))
    body += carrier
    body[pre_carrier: pre_carrier + len(v)] += v * 0.85

    body = _to_air_loudness(body, target_rms_db)      # активный RMS по режиму, потолок пика
    f = int(0.004 * g.SR)                             # стык с release без щелчка
    body[-f:] *= np.linspace(1, 0, f)

    press = g._ptt_sample("ptt_press_click")          # эталон тангенты gen_level3.py:150-157
    press = press / (np.max(np.abs(press)) + 1e-9) * g._db(-6.0)
    release = g._ptt_sample("ptt_release_hiss")
    release = release / (np.max(np.abs(release)) + 1e-9) * g._db(-7.0)
    release[-f:] *= np.linspace(1, 0, f)              # последний сэмпл = 0.0
    lead = np.zeros(int(0.025 * g.SR), dtype=np.float32)
    return np.concatenate([lead, press, body, release]).astype(np.float32)


def air_metrics(x, floor_db=AIR_FLOOR_DB):
    """Метрики готового air: act_rms_db (активные окна > floor_db; для шёпота передавать
    target_rms_db - 14.0, чтобы отчёт честно показывал ~-21.5/-20.0), floor15_db (среднее
    тихих 15% окон 20 мс — оценка пола несущей), peak_db, dur_s."""
    import numpy as np
    win = max(1, int(0.02 * SR_OUT))
    n = len(x) // win
    if n:
        rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
        k = max(1, int(0.15 * len(rms)))
        floor15 = float(np.mean(np.sort(rms)[:k]))
    else:
        floor15 = float(np.sqrt(np.mean(x ** 2))) if len(x) else 0.0
    act = _win_rms(x, floor_db)
    if act is None:
        act = float(np.sqrt(np.mean(x ** 2))) if len(x) else 0.0
    peak = float(np.max(np.abs(x))) if len(x) else 0.0

    def db(v):
        return round(float(20.0 * np.log10(max(float(v), 1e-12))), 2)

    return {"act_rms_db": db(act), "floor15_db": db(floor15),
            "peak_db": db(peak), "dur_s": round(len(x) / SR_OUT, 3)}


def stitch_air_wavs(paths, out_p):
    """Все air этого запуска -> один WAV 48 кГц PCM_16, пауза AIR_GAP_S тишины между фразами."""
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly
    gap = np.zeros(int(AIR_GAP_S * SR_OUT), dtype=np.float32)
    chunks = []
    for i, p in enumerate(paths):
        x, sr = sf.read(str(p), dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        if sr != SR_OUT:
            x = resample_poly(x, SR_OUT, int(sr)).astype(np.float32)
        chunks.append(x)
        if i < len(paths) - 1:
            chunks.append(gap)
    p = Path(out_p)
    p.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(p), np.concatenate(chunks).astype(np.float32), SR_OUT, subtype="PCM_16")
    return p


# ------------------------------------------------------------------- GigaAM QA
def tag_leak_suspect(text, style, heard, n_text, n_heard):
    """Анти-тег: латиница в heard без неё в text; слова style в речи; паразиты
    (стиль/голос/пауза/шепотом/рация) без них в text; лишние слова (>3)."""
    latin_text = set(LATIN_RE.findall(text.lower()))
    latin_heard = set(LATIN_RE.findall(heard.lower()))
    latin_leak = sorted(w for w in latin_heard - latin_text if len(w) >= 2)
    style_words = {w for w in LATIN_RE.findall(style.lower()) if len(w) >= 4}
    style_leak = sorted(style_words & latin_heard)
    text_stemmed = {w for w in n_text if w.startswith(PARASITE_STEMS)}
    parasite = sorted({w for w in n_heard if w.startswith(PARASITE_STEMS)} - text_stemmed)
    extra_words = len(n_heard) - len(n_text)
    suspect = bool(latin_leak or style_leak or parasite or extra_words > 3)
    return {"suspect": suspect, "latin_leak": latin_leak, "style_leak": style_leak,
            "parasite": parasite, "extra_words": extra_words}


def qa_dry(dry_p, text, style):
    """GigaAM v3 по dry 48k -> {sim, heard, tag_leak}."""
    import difflib
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import asr_gigaam
    from qa_recent import norm

    x, sr = sf.read(str(dry_p), dtype="float32")
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != 16000:
        x = resample_poly(x, 16000, int(sr)).astype(np.float32)
    heard = asr_gigaam.heard_text(x)
    n_text, n_heard = norm(text), norm(heard)
    sim = difflib.SequenceMatcher(None, n_text, n_heard).ratio()
    return {"sim": round(float(sim), 4), "heard": heard[:400],
            "tag_leak": tag_leak_suspect(text, style, heard, n_text, n_heard)}


# --------------------------------------------------------------------------- run
def cmd_run(args):
    manifest = load_manifest(args.manifest)
    by_id = {it["id"]: it for it in manifest}
    if args.only:
        wanted = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = [w for w in wanted if w not in by_id]
        if unknown:
            raise SystemExit(f"неизвестные id (нет в манифесте): {', '.join(unknown)}")
        items = [by_id[w] for w in dict.fromkeys(wanted)]
    else:
        items = list(manifest)

    level3 = load_level3()
    unknown_actors = sorted({it["actor"] for it in items if it["actor"] not in level3["actors"]})
    if unknown_actors:
        raise SystemExit(f"акторы не найдены в level3_eleven.json: {', '.join(unknown_actors)}")

    # Эфирный рендер обязателен в пайплайне — проверяем ДО создания dry/air и первого платного вызова
    _check_air_render_deps()
    import remix

    out_dir = Path(args.out_dir).resolve()
    dry_dir, air_dir = out_dir / "dry", out_dir / "air"
    dry_dir.mkdir(parents=True, exist_ok=True)
    air_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(out_dir)

    key = load_key()
    n_ok = n_skip = n_fail = 0
    stitched = []
    for it in items:
        iid = it["id"]
        rec = state["items"].setdefault(iid, {})
        dry_p = dry_dir / f"{iid}_dry.wav"
        air_p = air_dir / f"{iid}.wav"

        if not args.force and rec.get("status") == "ok" and dry_p.exists() and air_p.exists():
            print(f"[skip] {iid} — status ok, dry/air на месте")
            n_skip += 1
            continue

        voice_id = rec.get("voice_id")
        if not voice_id:
            print(f"[voice] {iid} — создаю голос ({it['gender']})...")
            vid, status, data = create_voice(it, key)
            if not vid:
                reason = reason_of(data, status)
                if status == 429:
                    kind = ("дневной лимит RPD" if _is_rpd_429(status, data)
                            else "лимит 429 после ретраев (RPM)")
                    rec.update(status="rate_limited", http_status=status,
                               reason=f"create voice: {reason}", finished_at=now_iso())
                    save_state(out_dir, state, key)
                    print(f"[rate_limited] {iid}: {kind} (create_voice) — "
                          f"остановка батча: {reason}")
                    n_fail += 1
                    break                            # не плодим сиротские voice_id
                rec.update(status="error", http_status=status, reason=f"create voice: {reason}",
                           finished_at=now_iso())
                save_state(out_dir, state, key)
                print(f"[error] {iid}: create voice HTTP {status}: {reason}")
                n_fail += 1
                time.sleep(args.delay)
                continue
            voice_id = vid
            rec.update(voice_id=voice_id, owned_by_batch=True, created_at=now_iso(),
                       deleted_at=None, status="pending")
            save_state(out_dir, state, key)
        else:
            print(f"[voice] {iid} — переиспользую {voice_id}")

        print(f"[tts] {iid} — синтез...")
        b64, status, data = synthesize(it, voice_id, key)
        if not b64:
            reason = reason_of(data, status)
            if status == 429:
                kind = ("дневной лимит RPD" if _is_rpd_429(status, data)
                        else "лимит 429 после ретраев (RPM)")
                rec.update(status="rate_limited", http_status=status, reason=reason,
                           finished_at=now_iso())
                save_state(out_dir, state, key)
                print(f"[rate_limited] {iid}: {kind} — остановка батча: {reason}")
                n_fail += 1
                break                            # сразу из цикла: дальше только сироты voice_id
            rec.update(status="safety_blocked", http_status=status, reason=reason,
                       finished_at=now_iso())
            save_state(out_dir, state, key)
            print(f"[safety_blocked] {iid}: HTTP {status}: {reason}")
            n_fail += 1
            time.sleep(args.delay)
            continue

        try:
            x, sr = decode_wav(b64)
            dry_x = prepare_dry(x, sr)
            write_wav16(dry_p, dry_x)
        except Exception as e:
            rec.update(status="error", reason=f"dry: {e.__class__.__name__}: {e}", finished_at=now_iso())
            save_state(out_dir, state, key)
            print(f"[error] {iid}: dry: {e}")
            n_fail += 1
            time.sleep(args.delay)
            continue

        try:
            qa = qa_dry(dry_p, it["text"], it["style"])
        except Exception as e:
            qa = {"error": f"{e.__class__.__name__}: {e}"}

        style = it.get("style", "")
        target_rms_db = _air_voice_mode(style, 0.0)[0]   # drive профиля тут не нужен
        try:
            air_x = render_air_proezzhie(dry_x, it["actor"],
                                         remix.seed(it["section"], it["index"], iid),
                                         style=style)
            write_wav16(air_p, air_x)
        except Exception as e:
            rec.update(status="error", reason=f"air: {e.__class__.__name__}: {e}", qa=qa,
                       finished_at=now_iso())
            save_state(out_dir, state, key)
            print(f"[error] {iid}: air: {e}")
            n_fail += 1
            time.sleep(args.delay)
            continue

        rec.update(status="ok", http_status=None, reason=None, qa=qa,
                   air_metrics=air_metrics(air_x, target_rms_db - AIR_FLOOR_OFFSET_DB),
                   dry=str(dry_p), air=str(air_p), finished_at=now_iso())
        save_state(out_dir, state, key)
        mark = " ТЕГ-ЛИК!" if (qa.get("tag_leak") or {}).get("suspect") else ""
        sim = qa.get("sim", "?")
        print(f"[ok] {iid} sim={sim}{mark}")
        n_ok += 1
        stitched.append(air_p)
        time.sleep(args.delay)

    print(f"итог: ok {n_ok}, пропущено {n_skip}, ошибок/safety_blocked {n_fail} из {len(items)}")
    if args.stitch_out:
        if stitched:
            out = stitch_air_wavs(stitched, args.stitch_out)
            print(f"склейка: {len(stitched)} фраз -> {out}")
        else:
            print("склейка: нет успешных air в этом запуске — файл не создан")
    return 0 if n_fail == 0 else 1


# ----------------------------------------------------------------- rerender-air
def cmd_rerender_air(args):
    """Офлайн-перерендер air/<id>.wav из существующего dry/<id>_dry.wav. Без ключа и без сети."""
    # fail-fast ДО любых тяжёлых импортов и создания air/ — в venv без torch не остаётся пустых папок
    _check_air_render_deps()
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly
    import remix
    manifest = load_manifest(args.manifest)
    by_id = {it["id"]: it for it in manifest}
    if args.only:
        wanted = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = [w for w in wanted if w not in by_id]
        if unknown:
            raise SystemExit(f"неизвестные id (нет в манифесте): {', '.join(unknown)}")
        items = [by_id[w] for w in dict.fromkeys(wanted)]
    else:
        items = list(manifest)

    out_dir = Path(args.out_dir).resolve()
    dry_dir, air_dir = out_dir / "dry", out_dir / "air"
    air_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(out_dir)

    n_ok = n_fail = 0
    stitched = []
    for it in items:
        iid = it["id"]
        rec = state["items"].setdefault(iid, {})
        dry_p = dry_dir / f"{iid}_dry.wav"
        air_p = air_dir / f"{iid}.wav"
        if not dry_p.exists():
            print(f"[error] {iid}: нет сухой записи {dry_p}")
            n_fail += 1
            continue
        style = it.get("style", "")
        target_rms_db = _air_voice_mode(style, 0.0)[0]   # drive профиля тут не нужен
        try:
            x, sr = sf.read(str(dry_p), dtype="float32")
            if x.ndim > 1:
                x = x.mean(axis=1)
            if sr != SR_OUT:
                x = resample_poly(x, SR_OUT, int(sr)).astype(np.float32)
            air_x = render_air_proezzhie(x, it["actor"],
                                         remix.seed(it["section"], it["index"], iid),
                                         style=style)
            write_wav16(air_p, air_x)
        except Exception as e:
            print(f"[error] {iid}: rerender-air: {e.__class__.__name__}: {e}")
            n_fail += 1
            continue
        metrics = air_metrics(air_x, target_rms_db - AIR_FLOOR_OFFSET_DB)
        rec.update(air=str(air_p), air_metrics=metrics)
        save_state(out_dir, state, None)
        stitched.append(air_p)
        print(f"[ok] {iid} air обновлён: act_rms {metrics['act_rms_db']} dBFS, "
              f"пик {metrics['peak_db']} dBFS")
        n_ok += 1

    print(f"итог rerender-air: ok {n_ok}, ошибок {n_fail} из {len(items)}")
    if args.stitch_out:
        if stitched:
            out = stitch_air_wavs(stitched, args.stitch_out)
            print(f"склейка: {len(stitched)} фраз -> {out}")
        else:
            print("склейка: нет успешных air в этом запуске — файл не создан")
    return 0 if n_fail == 0 else 1


# ------------------------------------------------------------------------ cleanup
def cmd_cleanup(args):
    out_dir = Path(args.out_dir).resolve()
    state = load_state(out_dir)
    targets = [(iid, rec) for iid, rec in sorted(state["items"].items())
               if rec.get("owned_by_batch") and rec.get("voice_id") and not rec.get("deleted_at")]

    if not args.confirm_cleanup:
        print(f"DRY-RUN: к удалению голосов: {len(targets)}. "
              f"Повтори с --confirm-cleanup для реального DELETE.")
        for iid, rec in targets:
            print(f"  {iid}: {rec['voice_id']} (создан {rec.get('created_at', '?')})")
        return 0

    key = load_key()
    n_ok = n_fail = 0
    for iid, rec in targets:
        status = delete_voice(rec["voice_id"], key)
        if status == 404 or 200 <= status < 300:
            rec["deleted_at"] = now_iso()
            rec.pop("cleanup_error", None)
            print(f"[deleted] {iid}: {rec['voice_id']} (HTTP {status})")
            n_ok += 1
        else:
            rec["cleanup_error"] = f"HTTP {status}"
            print(f"[error] {iid}: {rec['voice_id']} HTTP {status}")
            n_fail += 1
        save_state(out_dir, state, key)
        time.sleep(1.0)

    print(f"удалено {n_ok}, ошибок {n_fail}")
    return 0 if n_fail == 0 else 1


# --------------------------------------------------------------------------- cli
def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        description="Генерация 72 реплик проезжих через Gemini TTS REST (Voice Design) + QA + air-рендер.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Режимы: --validate | --run (--only id1,id2 | --all) [--force] [--delay 2.5] | "
               "--rerender-air (--only id1,id2 | --all) | --cleanup-voices [--confirm-cleanup]. "
               "--stitch-out <path> — только с --run/--rerender-air")
    ap.add_argument("--manifest", default=str(WS_ROOT / "build" / "gemini_proezzhie" / "manifest_72.json"))
    ap.add_argument("--out-dir", default=str(WS_ROOT / "build" / "gemini_proezzhie"))
    ap.add_argument("--validate", action="store_true", help="жёсткая офлайн-проверка манифеста")
    ap.add_argument("--run", action="store_true", help="генерация (нужен --only или --all)")
    ap.add_argument("--rerender-air", action="store_true",
                    help="офлайн-перерендер air из существующего dry (нужен --only или --all)")
    ap.add_argument("--only", default=None, help="id через запятую (только с --run/--rerender-air)")
    ap.add_argument("--all", action="store_true", help="все 72 записи (только с --run/--rerender-air)")
    ap.add_argument("--force", action="store_true", help="перегенерировать даже status ok")
    ap.add_argument("--delay", type=float, default=2.5, help="пауза между id, сек (default 2.5)")
    ap.add_argument("--stitch-out", default=None,
                    help="склеить air этого запуска в один WAV (только с --run/--rerender-air)")
    ap.add_argument("--cleanup-voices", action="store_true", help="список/удаление voice_id батча")
    ap.add_argument("--confirm-cleanup", action="store_true", help="реальный DELETE вместо dry-run")
    args = ap.parse_args(argv)

    if sum((args.validate, args.run, args.rerender_air, args.cleanup_voices)) != 1:
        ap.error("нужен ровно один режим: --validate | --run | --rerender-air | --cleanup-voices")
    if args.only and args.all:
        ap.error("--only и --all взаимоисключающи")
    if (args.run or args.rerender_air) and not args.only and not args.all:
        ap.error("с --run/--rerender-air обязателен ровно один из --only/--all")
    if (args.only or args.all) and not (args.run or args.rerender_air):
        ap.error("--only/--all — только с --run или --rerender-air")
    if args.force and not args.run:
        ap.error("--force — только вместе с --run")
    if args.stitch_out and not (args.run or args.rerender_air):
        ap.error("--stitch-out — только вместе с --run или --rerender-air")
    if args.confirm_cleanup and not args.cleanup_voices:
        ap.error("--confirm-cleanup — только вместе с --cleanup-voices")

    if args.validate:
        rc = cmd_validate(args)
        if rc:
            return rc
    if args.run:
        rc = cmd_run(args)
        if rc:
            return rc
    if args.rerender_air:
        rc = cmd_rerender_air(args)
        if rc:
            return rc
    if args.cleanup_voices:
        return cmd_cleanup(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
