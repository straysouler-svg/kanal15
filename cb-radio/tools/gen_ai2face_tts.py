# -*- coding: utf-8 -*-
"""Пакетная озвучка через AI2Face API (модель gemini-3.8-flash-tts).

Режимы (ровно один обязателен):
  --smoke-test            1 короткий вызов (voice=Charon) -> build/ads_ext/smoke_test_48k.wav,
                          печать структуры job-ответа (без секретов) и баланса GET /account.
  --ads [--only 201,202]  реклама кафе build/ext_ads_draft_2026-12-03.json (n=201..293)
                          -> cb-radio/ads/NNN.ogg + cb-radio/ads/cafes_ext.json
                          + превью build/ads_ext/preview_sample_15_2026-12-03.wav.
  --proezzhie [--only id] дозвучка build/gemini_proezzhie/manifest_72.json (55 шт., 17 ok НЕ трогаем)
                          -> build/gemini_proezzhie/air/{id}.wav (НЕ cb-radio/audio!)
                          + склейка batch3_55_air_2026-12-03.wav.

Ключ: ai2facekey.txt в корне воркспейса — НИКОГДА не печатать и не писать в state/логи.
DSP/QA проезжих переиспользуется из gen_gemini_proezzhie.py (без дублирования).
Радио-рецепт рекламы — как в build/ads150/build_radio_mixes.py.

Запуск: venv генерации звука (torch/DSP), напр. G:\\Claude\\coop-buddy\\.venv\\Scripts\\python.exe
"""
import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent              # cb-radio/tools/
WS_ROOT = HERE.parents[1]                           # корень воркспейса
KEY_P = WS_ROOT / "ai2facekey.txt"

BASE_URL = "https://ai2face.com/api/v1"
MODEL = "gemini-3.8-flash-tts"
USER_AGENT = "Mozilla/5.0"
BACKOFF_S = (3, 6, 12, 24)                          # паузы перед ретраями (до 4 ретраев)
POLL_EVERY_S = 1.75                                 # поллинг status_url, сек (1.5-2)
POLL_TIMEOUT_S = 120.0
SR_OUT = 48000

ADS_DRAFT_P = WS_ROOT / "build" / "ext_ads_draft_2026-12-03.json"
ADS_WORK = WS_ROOT / "build" / "ads_ext"
ADS_OGG_DIR = WS_ROOT / "cb-radio" / "ads"
CITIES_EXT_P = WS_ROOT / "cb-radio" / "map" / "cities_ext.json"
PROJ_DIR = WS_ROOT / "build" / "gemini_proezzhie"
PREVIEW_NAME = "preview_sample_15_2026-12-03.wav"
STITCH_NAME = "batch3_55_air_2026-12-03.wav"


# ----------------------------------------------------------------------- HTTP
class ApiError(RuntimeError):
    """Ошибка API/сети; status=None — временная сетевая."""

    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def load_key():
    if not KEY_P.exists():
        raise SystemExit(f"нет файла ключа: {KEY_P}")
    key = KEY_P.read_text(encoding="utf-8").strip()
    if not key:
        raise SystemExit(f"пустой ключ в {KEY_P}")
    return key


def _request(key, method, url, payload=None, timeout=60):
    """Один вызов -> (status, content_type, body). X-Api-Key — ТОЛЬКО на хост ai2face.com
    (аудио может отдаваться с pre-signed URL стороннего хоста — ключ туда не шлём)."""
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if urllib.parse.urlparse(url).netloc.lower().endswith("ai2face.com"):
        headers["X-Api-Key"] = key
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()[:300].decode("utf-8", "replace")
        except Exception:
            body = ""
        raise ApiError(f"HTTP {e.code}: {body}", status=e.code)
    except (urllib.error.URLError, OSError) as e:
        raise ApiError(f"сеть: {e}", status=None)


def _request_retry(key, method, url, payload=None, timeout=60, what=""):
    """Ретраи на 429/5xx/сетевых ошибках: backoff 3, 6, 12, 24 с (до 4 ретраев)."""
    for attempt in range(len(BACKOFF_S) + 1):
        try:
            return _request(key, method, url, payload=payload, timeout=timeout)
        except ApiError as e:
            retriable = e.status is None or e.status == 429 or 500 <= e.status < 600
            if not retriable or attempt == len(BACKOFF_S):
                raise
            pause = BACKOFF_S[attempt]
            print(f"  [retry] {what or method}: {e} — пауза {pause} с "
                  f"({attempt + 1}/{len(BACKOFF_S)})", flush=True)
            time.sleep(pause)
    raise ApiError("unreachable")


def _abs_url(u):
    return urllib.parse.urljoin(BASE_URL + "/", u) if u.startswith("/") else u


# ------------------------------------------------------------------------ API
def fetch_voices(key):
    """GET /models?type=audio -> список голосов [{name, gender, trait}, ...]."""
    _, _, raw = _request_retry(key, "GET", f"{BASE_URL}/models?type=audio", what="GET /models")
    data = json.loads(raw.decode("utf-8"))
    voices = (data.get("data") or {}).get("voices") or []
    if not voices:
        raise SystemExit(f"GET /models?type=audio: пустой список голосов: {_jbrief(data)}")
    return voices


def fetch_account(key):
    """GET /account -> dict (печатать только через _sanitize)."""
    _, _, raw = _request_retry(key, "GET", f"{BASE_URL}/account", what="GET /account")
    return json.loads(raw.decode("utf-8"))


_DONE_STATUSES = {"completed", "succeeded", "success", "done"}
_FAIL_STATUSES = {"failed", "error", "cancelled", "canceled"}


def submit_tts(key, text, voice, style="", model=MODEL):
    """POST /audio -> поллинг status_url -> полный job_data завершённого задания."""
    payload = {"model": model, "mode": "single", "text": text, "voice": voice}
    if style:
        payload["style"] = style[:500]
    _, _, raw = _request_retry(key, "POST", f"{BASE_URL}/audio", payload=payload,
                               timeout=90, what="POST /audio")
    data = json.loads(raw.decode("utf-8"))
    jobs = (data.get("data") or {}).get("jobs") or []
    if not jobs:
        raise ApiError(f"POST /audio: нет data.jobs в ответе: {_jbrief(data)}")
    status_url = jobs[0].get("status_url")
    if not status_url:
        raise ApiError(f"POST /audio: нет status_url: {_jbrief(jobs[0])}")
    status_url = _abs_url(status_url)
    t0 = time.time()
    while True:
        _, _, raw = _request_retry(key, "GET", status_url, what="poll status")
        job_data = json.loads(raw.decode("utf-8"))
        jd = job_data.get("data") if isinstance(job_data.get("data"), dict) else job_data
        job_obj = jd.get("job") if isinstance(jd.get("job"), dict) else {}
        status = str(job_obj.get("status") or jd.get("status") or job_data.get("status") or "").lower()
        if status in _DONE_STATUSES:
            return job_data
        if status in _FAIL_STATUSES:
            raise ApiError(f"job завершился со status={status!r}: {_jbrief(_sanitize(job_data))}")
        if time.time() - t0 > POLL_TIMEOUT_S:
            raise ApiError(f"job не завершился за {POLL_TIMEOUT_S:.0f} с (status={status!r}): "
                           f"{_jbrief(_sanitize(job_data))}")
        time.sleep(POLL_EVERY_S)


# Реальный data.result содержит "url" с превью .png — audio_url обязан идти первым.
_URL_KEYS = ("audio_url", "result_url", "output_url", "file_url", "url")
_NEST_KEYS = ("result", "output", "data", "files", "assets")
_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def _is_image_url(u):
    """URL превью-картинки (не аудио) — такие пропускаем, чтобы не скачать .png."""
    return urllib.parse.urlparse(u).path.lower().endswith(_IMG_EXTS)


def find_audio_url(obj, depth=0):
    """Универсальный поиск аудио-URL в job_data: прямые ключи, вложенные
    result/output/data/files/assets, затем полный обход. -> url | None."""
    if depth > 5:
        return None
    if isinstance(obj, str):
        if obj.startswith(("http://", "https://", "/")) and not _is_image_url(obj):
            return _abs_url(obj)
        return None
    if isinstance(obj, dict):
        for k in _URL_KEYS:
            v = obj.get(k)
            if (isinstance(v, str) and v.startswith(("http://", "https://", "/"))
                    and not _is_image_url(v)):
                return _abs_url(v)
        for k in _NEST_KEYS:
            if k in obj:
                u = find_audio_url(obj[k], depth + 1)
                if u:
                    return u
        for v in obj.values():
            if isinstance(v, (dict, list)):
                u = find_audio_url(v, depth + 1)
                if u:
                    return u
    elif isinstance(obj, list):
        for v in obj:
            u = find_audio_url(v, depth + 1)
            if u:
                return u
    return None


def download_bytes(key, url):
    """Скачать аудио -> (bytes, content_type)."""
    _, ctype, raw = _request_retry(key, "GET", url, timeout=180, what="download audio")
    if not raw:
        raise ApiError("пустое тело аудио-ответа")
    return raw, ctype


_CT_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav",
           "audio/wave": "wav", "audio/mp4": "m4a", "audio/aac": "aac", "audio/ogg": "ogg",
           "audio/flac": "flac", "audio/x-flac": "flac", "audio/webm": "webm"}


def _ext_from(url, content_type):
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _CT_EXT:
        return _CT_EXT[ct]
    suf = Path(urllib.parse.urlparse(url).path).suffix.lstrip(".").lower()
    return re.sub(r"[^a-z0-9]", "", suf) or "bin"


# ------------------------------------------------------------------- sanitize
_SECRET_RE = re.compile(r"key|token|secret|authoriz|passw|signat", re.I)


def _sanitize(obj):
    """Рекурсивно прячет секреты и режет длинные строки — для печати структур."""
    if isinstance(obj, dict):
        return {k: ("***" if _SECRET_RE.search(str(k)) else _sanitize(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj[:20]]
    if isinstance(obj, str) and len(obj) > 160:
        return obj[:160] + "…"
    return obj


def _jbrief(obj, limit=600):
    return json.dumps(_sanitize(obj), ensure_ascii=False)[:limit]


def _print_safe(text, key):
    """Страховка: даже если ключ протёк в строку — замазать перед печатью."""
    print(text.replace(key, "***") if key else text)


# --------------------------------------------------------------------- decode
def decode_audio_to_48k(raw_bytes, ext_hint=""):
    """bytes -> mono float32 48 кГц. Сначала soundfile напрямую; если формат не
    поддержан (m4a/aac/mp3 на старой сборке) — ffmpeg через временный файл."""
    import numpy as np
    import soundfile as sf
    x = sr = None
    try:
        x, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
    except Exception:
        ext = re.sub(r"[^a-z0-9]", "", (ext_hint or "").lower()) or "bin"
        fd, tmp = tempfile.mkstemp(suffix=f".{ext}")
        tmp_wav = tmp + ".wav"
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw_bytes)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp,
                            "-ar", str(SR_OUT), "-ac", "1", "-f", "wav", tmp_wav],
                           check=True)
            x, sr = sf.read(tmp_wav, dtype="float32")
        finally:
            for p in (tmp, tmp_wav):
                try:
                    os.unlink(p)
                except OSError:
                    pass
    if x.ndim > 1:
        x = x.mean(axis=1)
    if int(sr) != SR_OUT:
        from math import gcd
        from scipy.signal import resample_poly
        d = gcd(int(sr), SR_OUT)
        x = resample_poly(x, SR_OUT // d, int(sr) // d).astype(np.float32)
    return np.asarray(x, dtype=np.float32)


# --------------------------------------------------------------- pick_voice
_FEMALE_RE = re.compile(r"\b(female|woman|women|lady|ladies|babushka|mother|motherly|"
                        r"girl|feminine|aunt)\b", re.I)
_MALE_RE = re.compile(r"\b(male|man|men|guy|grandpa|uncle|masculine|baritone)\b", re.I)

# ключевые слова промпта -> (предпочитаемые имена голосов, слова для матча по trait)
_TRAIT_GROUPS = [
    (("raspy", "gruff", "gravelly", "gravel", "hoarse", "smoky"),
     ("Algenib",), ("raspy", "gruff", "gravel", "hoarse")),
    (("warm", "friendly", "homely", "motherly", "hospitable", "jovial"),
     ("Sulafat", "Achird"), ("warm", "friendly")),
    (("mature", "old", "older", "aged", "deep", "veteran", "bass"),
     ("Gacrux", "Charon", "Orus"), ("deep", "mature", "low")),
    (("upbeat", "energetic", "bright", "cheerful", "lively", "jolly", "energetic"),
     ("Puck", "Zephyr", "Laomedeia"), ("bright", "upbeat", "energetic")),
    (("calm", "soft", "gentle", "soft-spoken", "soothing", "quiet", "unhurried"),
     ("Achernar", "Vindemiatrix", "Enceladus"), ("calm", "soft", "gentle")),
    (("knowledgeable", "informative", "clear", "steady", "confident", "matter-of-fact"),
     ("Rasalgethi", "Sadaltager"), ("informative", "knowledgeable", "clear")),
]


def _wanted_gender(gender_hint, prompt):
    g = (gender_hint or "").strip().lower()
    if g.startswith("f"):
        return "female"
    if g.startswith("m"):
        return "male"
    p = prompt or ""
    if _FEMALE_RE.search(p):                      # female/woman раньше male/man:
        return "female"                           # «female» содержит «male», «woman» — «man»
    if _MALE_RE.search(p):
        return "male"
    return ""


def pick_voice(voices, prompt_or_style, gender_hint="", idx=0):
    """Умный подбор из 30 голосов: пол (hint -> ключевые слова) -> скор по
    имени/trait -> ротация соседних реплик через (idx + pos) % len."""
    prompt = prompt_or_style or ""
    gender = _wanted_gender(gender_hint, prompt)
    cands = [v for v in voices if gender and str(v.get("gender", "")).lower() == gender]
    if not cands:
        cands = list(voices)
    low = prompt.lower()
    pref_names, trait_words = set(), set()
    for keys, names, twords in _TRAIT_GROUPS:
        if any(k in low for k in keys):
            pref_names.update(n.lower() for n in names)
            trait_words.update(twords)

    def score(v):
        s = 0
        name = str(v.get("name", "")).lower()
        trait = str(v.get("trait", "")).lower()
        if name in pref_names:
            s += 3
        s += sum(1 for w in trait_words if w in trait)
        s += sum(1 for w in set(re.findall(r"[a-z]{4,}", low)) if w in trait)
        return s

    n = len(cands)
    ordered = sorted(enumerate(cands), key=lambda pc: (-score(pc[1]), (idx + pc[0]) % n))
    return ordered[0][1].get("name")


# ------------------------------------------------------------------ ads state
def _load_ads_state():
    p = ADS_WORK / "state.json"
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"ads state.json не читается ({p}): {e} — чинить вручную")
    if not isinstance(d, dict):
        raise SystemExit(f"ads state.json битый ({p}): не dict — чинить вручную")
    return d


def _save_ads_state(state, key):
    blob = json.dumps(state, ensure_ascii=False, indent=1)
    if key and key in blob:                       # страховка: ключ не должен попасть в state
        raise RuntimeError("внутренняя ошибка: ключ попал в ads state.json — запись отменена")
    ADS_WORK.mkdir(parents=True, exist_ok=True)
    tmp = ADS_WORK / "state.json.tmp"
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, ADS_WORK / "state.json")


# ------------------------------------------------------------------ smoke-test
def cmd_smoke(args, key):
    voices = fetch_voices(key)
    print(f"[smoke] GET /models?type=audio: голосов {len(voices)}")
    text = "Проверка связи на пятнадцатом канале. Дорога чистая!"
    style = "Calm Russian trucker over CB radio"
    print(f"[smoke] POST /audio model={MODEL} voice=Charon text={text!r}")
    job_data = submit_tts(key, text, voice="Charon", style=style)
    print("[smoke] структура job-ответа (без секретов):")
    _print_safe(json.dumps(_sanitize(job_data), ensure_ascii=False, indent=1)[:3000], key)
    url = find_audio_url(job_data)
    if not url:
        raise SystemExit("audio URL не найден в job-ответе — см. структуру выше")
    print(f"[smoke] audio url path: {urllib.parse.urlparse(url).path}")
    raw, ctype = download_bytes(key, url)
    x = decode_audio_to_48k(raw, _ext_from(url, ctype))
    import soundfile as sf
    ADS_WORK.mkdir(parents=True, exist_ok=True)
    out = ADS_WORK / "smoke_test_48k.wav"
    sf.write(str(out), x, SR_OUT, subtype="PCM_16")
    print(f"[smoke] сохранено: {out}")
    print(f"[smoke] длительность: {len(x) / SR_OUT:.2f} с (исходник {len(raw)} байт, {ctype})")
    try:
        acc = fetch_account(key)
        _print_safe(f"[smoke] account: {_jbrief(acc, 500)}", key)
    except Exception as e:
        print(f"[smoke] GET /account не удался: {e}")
    return 0


# ------------------------------------------------------------------------ ads
def _write_cafes_ext(draft, cities):
    """cb-radio/ads/cafes_ext.json — только для реально существующих ogg
    (cafes.json НЕ трогаем)."""
    cafes = []
    for it in draft:
        n = int(it["n"])
        if not (ADS_OGG_DIR / f"{n:03d}.ogg").exists():
            continue
        c = cities.get(it["city"])
        if not c:
            print(f"[cafes_ext] нет города {it['city']!r} в cities_ext.json — пропуск {n}")
            continue
        cafes.append({"n": n, "city": it["city"], "x": c["x"], "z": c["z"],
                      "ru": it["ru"], "head": it["head"], "lang": it["lang"], "rus": it["rus"]})
    out = ADS_OGG_DIR / "cafes_ext.json"
    out.write_text(json.dumps({"radius_m": 25000, "cafes": cafes},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[cafes_ext] {out} — кафе: {len(cafes)}")


def _decode_ogg(p):
    """ogg -> mono float32 48 кГц через ffmpeg (soundfile может не знать opus)."""
    import soundfile as sf
    fd, tmp = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(p),
                        "-ar", str(SR_OUT), "-ac", "1", "-f", "wav", tmp], check=True)
        x, _sr = sf.read(tmp, dtype="float32")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return x


def _build_ads_preview(draft, cities, preview_pool):
    """15 разнообразных реклам из разных макрорегионов (~2 с каждая, пауза 1.2 с)
    -> build/ads_ext/preview_sample_15_2026-12-03.wav."""
    import numpy as np
    import soundfile as sf
    by_region = {}
    for it in draft:
        n = int(it["n"])
        if n not in preview_pool and not (ADS_OGG_DIR / f"{n:03d}.ogg").exists():
            continue
        reg = (cities.get(it["city"]) or {}).get("region", "?")
        by_region.setdefault(reg, []).append(it)
    regs = sorted(by_region)
    for r in regs:
        by_region[r].sort(key=lambda it: int(it["n"]))
    picked = []
    while len(picked) < 15 and any(by_region[r] for r in regs):
        for r in regs:                            # round-robin по макрорегионам (~2 на регион)
            if by_region[r] and len(picked) < 15:
                picked.append(by_region[r].pop(0))
    if not picked:
        print("[preview] нет готовых ogg — превью пропущено")
        return
    gap = np.zeros(int(1.2 * SR_OUT), dtype=np.float32)
    chunks = []
    for i, it in enumerate(picked):
        n = int(it["n"])
        y = preview_pool.get(n)
        if y is None:
            y = _decode_ogg(ADS_OGG_DIR / f"{n:03d}.ogg")
        start = min(int(1.5 * SR_OUT), int(0.15 * len(y)))   # чуть после PTT-клика
        chunks.append(np.asarray(y[start: start + int(2.5 * SR_OUT)], dtype=np.float32))
        if i < len(picked) - 1:
            chunks.append(gap)
    out = ADS_WORK / PREVIEW_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), np.concatenate(chunks).astype(np.float32), SR_OUT, subtype="PCM_16")
    print(f"[preview] {out} — реклам {len(picked)} из {len(regs)} регионов")


def cmd_ads(args, key):
    import numpy as np
    import soundfile as sf
    draft = json.loads(ADS_DRAFT_P.read_text(encoding="utf-8"))
    cities = json.loads(CITIES_EXT_P.read_text(encoding="utf-8"))
    if args.only:
        wanted = {int(s) for s in args.only.split(",") if s.strip()}
        known = {int(it["n"]) for it in draft}
        unknown = sorted(wanted - known)
        if unknown:
            raise SystemExit(f"неизвестные n (нет в черновике): {unknown}")
        items = [it for it in draft if int(it["n"]) in wanted]
    else:
        items = list(draft)

    state = _load_ads_state()
    todo = []
    for it in items:
        n = int(it["n"])
        if state.get(str(n), {}).get("status") == "ok" and (ADS_OGG_DIR / f"{n:03d}.ogg").exists():
            print(f"[skip] {n} — status ok, ogg на месте")
            continue
        todo.append(it)
    print(f"ads: в списке {len(items)}, к озвучке {len(todo)}")
    if not todo:
        _write_cafes_ext(draft, cities)
        _build_ads_preview(draft, cities, {})
        return 0

    try:
        import gen_level3 as g
    except ModuleNotFoundError as e:
        raise SystemExit(f"--ads требует gen_level3 ({e}) — запускай в venv генерации звука "
                         f"(тянет torch), как build_radio_mixes.py")
    voices = fetch_voices(key)
    print(f"ads: голосов в API {len(voices)}")
    audio_dir = ADS_WORK / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    ADS_OGG_DIR.mkdir(parents=True, exist_ok=True)

    preview_pool = {}
    n_ok = n_err = consec_fail = 0
    for it in todo:
        n = int(it["n"])
        ogg_p = ADS_OGG_DIR / f"{n:03d}.ogg"
        style = (it.get("prompt") or "")[:500]
        text = it["foreign"]
        voice = pick_voice(voices, style, idx=n)
        print(f"[tts] {n} {it['city']} voice={voice} ...", flush=True)
        try:
            job_data = submit_tts(key, text, voice=voice, style=style)
            url = find_audio_url(job_data)
            if not url:
                raise ApiError(f"audio URL не найден: {_jbrief(job_data)}")
            raw, ctype = download_bytes(key, url)
            ext = _ext_from(url, ctype)
            (audio_dir / f"{n:03d}.{ext}").write_bytes(raw)   # сырой звук
            x = decode_audio_to_48k(raw, ext)
            # радио-обработка по рецепту build/ads150/build_radio_mixes.py
            rng = np.random.default_rng(1500 + n)
            y = g.radio(x, {"drive": 1.8, "noise_db": -30, "far": False}, rng)
            y = y / (np.max(np.abs(y)) + 1e-9) * 0.95
            tmp_wav = audio_dir / f"_tmp_{n:03d}.wav"
            sf.write(str(tmp_wav), y.astype(np.float32), SR_OUT)
            try:
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp_wav),
                                "-ar", str(SR_OUT), "-ac", "1",
                                "-c:a", "libopus", "-b:a", "56k", str(ogg_p)], check=True)
            finally:
                tmp_wav.unlink(missing_ok=True)
            dur = len(y) / SR_OUT
            state[str(n)] = {"status": "ok", "voice": voice,
                             "dur_s": round(dur, 3), "ogg": f"cb-radio/ads/{n:03d}.ogg"}
            _save_ads_state(state, key)
            preview_pool[n] = y
            n_ok += 1
            consec_fail = 0
            print(f"[ok] {n}: {dur:.1f} с -> {ogg_p.name}", flush=True)
        except Exception as e:
            state[str(n)] = {"status": "error", "reason": f"{e.__class__.__name__}: {e}"[:300]}
            _save_ads_state(state, key)
            n_err += 1
            consec_fail += 1
            print(f"[error] {n}: {e}", flush=True)
            if consec_fail >= 3:
                print("[abort] 3 ошибки подряд — остановка батча (проверь ключ/лимиты/сеть)")
                break
    _write_cafes_ext(draft, cities)
    _build_ads_preview(draft, cities, preview_pool)
    print(f"ads: готово {n_ok}, ошибок {n_err}, пропущено {len(items) - len(todo)}")
    return 1 if n_err else 0


# ------------------------------------------------------------------ proezzhie
def cmd_proezzhie(args, key):
    import gen_gemini_proezzhie as gp
    manifest = json.loads((PROJ_DIR / "manifest_72.json").read_text(encoding="utf-8"))
    by_id = {it["id"]: it for it in manifest}
    state = gp.load_state(PROJ_DIR)
    if args.only:
        wanted = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = [w for w in wanted if w not in by_id]
        if unknown:
            raise SystemExit(f"неизвестные id (нет в манифесте): {', '.join(unknown)}")
        items = [by_id[w] for w in dict.fromkeys(wanted)]
    else:
        items = list(manifest)

    todo = []
    for it in items:
        if state["items"].get(it["id"], {}).get("status") == "ok":
            print(f"[skip] {it['id']} — status ok (готовые НЕ трогаем)")
            continue
        todo.append(it)
    print(f"proezzhie: в манифесте {len(items)}, к озвучке {len(todo)} "
          f"(пропущено ok: {len(items) - len(todo)})")

    stitched = []
    n_ok = n_err = consec_fail = 0
    if todo:
        # эфирный рендер обязателен — fail-fast ДО первого платного вызова
        gp._check_air_render_deps()
        import remix
        voices = fetch_voices(key)
        print(f"proezzhie: голосов в API {len(voices)}")
        dry_dir, air_dir = PROJ_DIR / "dry", PROJ_DIR / "air"
        dry_dir.mkdir(parents=True, exist_ok=True)
        air_dir.mkdir(parents=True, exist_ok=True)
        for i, it in enumerate(todo):
            iid = it["id"]
            rec = state["items"].setdefault(iid, {})
            voice = pick_voice(voices, it.get("voice_prompt", ""),
                               gender_hint=it.get("gender", ""), idx=i)
            style = (it.get("style") or it.get("voice_prompt") or "")[:500]
            dry_p = dry_dir / f"{iid}_dry.wav"
            air_p = air_dir / f"{iid}.wav"          # НЕ cb-radio/audio/!
            print(f"[tts] {iid} voice={voice} ...", flush=True)
            try:
                job_data = submit_tts(key, it["text"], voice=voice, style=style)
                url = find_audio_url(job_data)
                if not url:
                    raise ApiError(f"audio URL не найден: {_jbrief(job_data)}")
                raw, ctype = download_bytes(key, url)
                x = decode_audio_to_48k(raw, _ext_from(url, ctype))
                dry_x = gp.prepare_dry(x, SR_OUT)
                gp.write_wav16(dry_p, dry_x)
                try:
                    qa = gp.qa_dry(dry_p, it["text"], style)
                except Exception as e:
                    qa = {"error": f"{e.__class__.__name__}: {e}"}
                rng = remix.seed(it["section"], it["index"], iid)
                air_x = gp.render_air_proezzhie(dry_x, it["actor"], rng, style)
                gp.write_wav16(air_p, air_x)
                target_rms_db = gp._air_voice_mode(style, 0.0)[0]
                rec.update(voice_id=f"ai2face:{voice}", status="ok", http_status=None,
                           reason=None, qa=qa, dry=str(dry_p), air=str(air_p),
                           air_metrics=gp.air_metrics(air_x,
                                                      target_rms_db - gp.AIR_FLOOR_OFFSET_DB),
                           finished_at=gp.now_iso())
                gp.save_state(PROJ_DIR, state, key)
                stitched.append(air_p)
                n_ok += 1
                consec_fail = 0
                mark = " ТЕГ-ЛИК!" if (qa.get("tag_leak") or {}).get("suspect") else ""
                print(f"[ok] {iid}: sim={qa.get('sim')} "
                      f"dur={len(air_x) / gp.SR_OUT:.1f} с{mark}", flush=True)
            except Exception as e:
                rec.update(status="error", reason=f"{e.__class__.__name__}: {e}"[:300],
                           finished_at=gp.now_iso())
                gp.save_state(PROJ_DIR, state, key)
                n_err += 1
                consec_fail += 1
                print(f"[error] {iid}: {e}", flush=True)
                if consec_fail >= 3:
                    print("[abort] 3 ошибки подряд — остановка батча (проверь ключ/лимиты/сеть)")
                    break

    # склейка: при --only — только air этого запуска; иначе — ВСЕ ai2face-фразы
    # в порядке манифеста (батч 55 без первых 17: у первых 17 voice_id геминиевский,
    # не ai2face:*), чтобы частичный ретрай не урезал склейку до свежих файлов
    if args.only:
        paths = list(stitched)
    else:
        paths = [PROJ_DIR / "air" / f"{it['id']}.wav" for it in manifest
                 if str(state["items"].get(it["id"], {}).get("voice_id", ""))
                 .startswith("ai2face:")
                 and (PROJ_DIR / "air" / f"{it['id']}.wav").exists()]
    if paths:
        out = PROJ_DIR / STITCH_NAME
        gp.stitch_air_wavs(paths, out)
        print(f"[stitch] {out} — фраз: {len(paths)}")
    else:
        print("[stitch] нечего склеивать — ai2face air-файлов нет")
    print(f"proezzhie: готово {n_ok}, ошибок {n_err}")
    return 1 if n_err else 0


# ----------------------------------------------------------------------- main
def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        description="Пакетная озвучка через AI2Face API (gemini-3.8-flash-tts).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Примеры:\n"
               "  python tools/gen_ai2face_tts.py --smoke-test\n"
               "  python tools/gen_ai2face_tts.py --ads --only 201,202\n"
               "  python tools/gen_ai2face_tts.py --proezzhie --only foreign_ru_01\n")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke-test", action="store_true",
                      help="1 короткий вызов (Charon) -> build/ads_ext/smoke_test_48k.wav "
                           "+ структура job-ответа + баланс /account")
    mode.add_argument("--ads", action="store_true",
                      help="реклама кафе 201..293 -> cb-radio/ads/NNN.ogg + cafes_ext.json + превью")
    mode.add_argument("--proezzhie", action="store_true",
                      help="дозвучка 55 проезжих -> build/gemini_proezzhie/air + склейка 55")
    ap.add_argument("--only", default=None,
                    help="n (для --ads) или id (для --proezzhie) через запятую")
    args = ap.parse_args(argv)
    if args.only and not (args.ads or args.proezzhie):
        ap.error("--only — только вместе с --ads или --proezzhie")

    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    key = load_key()
    if args.smoke_test:
        return cmd_smoke(args, key)
    if args.ads:
        return cmd_ads(args, key)
    return cmd_proezzhie(args, key)


if __name__ == "__main__":
    sys.exit(main())
