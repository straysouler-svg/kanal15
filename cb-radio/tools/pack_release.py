"""Build a shareable copy of the radio (2026-11-04).
  pack_release.py kirill    -> <repo>\\release\\kirill\\CB-Radio   (Кирилл / Сиди-Посиди)
  pack_release.py neutral   -> ...\\release\\neutral\\CB-Radio    (no name, public)
What goes in: only what the radio plays (Opus .ogg, mono 48 kHz), the code, phrases json, city map, credits.
What never goes in: Сорока (Tatiana's voice is personal), API keys, the user's state/logs/fines map, sources,
backups, samples, music sources, game files. Lines that call the player «Железяка» are replaced by the variant;
if a line has no voiced variant yet it is left out (never ships the user's handle)."""
import copy
import json
import os
import shutil
import sys
from pathlib import Path

import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
OUT_BASE = ROOT.parent / "release"
PERSONAL = {"soroka"}
# RELEASE-PACK-1 (ревизия v1.41): состав кода — из единого manifest (runtime_modules.json), ручные списки запрещены
sys.path.insert(0, str(ROOT / "tools"))
import release_manifest  # noqa: E402
_root_mods, _tools_mods = release_manifest.load()
CODE = [f"{m}.py" for m in _root_mods] + [f"tools/{m}.py" for m in _tools_mods]
HANDLE = {"kirill": "Сиди-Посиди", "alive": "Пятьдесят пятый", "neutral": "", "shturman": "Штурман"}   # alive = blogger TheAlive55 (Алексей)
README = r"""# CB-рация для Euro Truck Simulator 2

Живой эфир дальнобойщиков: водители едут своими рейсами, ты слышишь тех, кто рядом,
и можешь отвечать им голосом через тангенту на руле. Обращения к игроку: {who}.
Во время игры интернет не нужен (только при установке и при первом нажатии тангенты).

## Установка
1. Python 3.11 или новее с python.org (при установке отметь «Add python.exe to PATH»).
2. Запусти «Установка.cmd»: один раз скачает библиотеки (около 1 ГБ).
3. Плагин телеметрии установщик положит сам (окно «Плагин телеметрии», игру перед этим закрой).
   По желанию: плагин SimHub (`SHETS2Telemetry_x64.dll`, ставится вместе с SimHub) даёт рации твой заказ и штрафы.
4. Кнопка тангенты: запусти «Проверка кнопки.cmd», нажми нужную кнопку на руле, впиши имя устройства и номер
   кнопки в `config.json` → `"ptt": {{"device": "...", "button": N}}`.
5. Микрофон: в `config.json` → `"mic"` → `"device"` впиши часть названия микрофона (пусто = микрофон по умолчанию).

## Запуск
«CB Radio.cmd» запускай ДО игры: окно, которое появилось поверх игры, ставит её на паузу.
При первом нажатии тангенты скачается модель распознавания речи (около 470 МБ, один раз).

## Благодарности
Музыка в кабинах: см. CREDITS.md. Карта городов: координаты из игры и © участники OpenStreetMap.
Голоса сгенерированы ИИ (ElevenLabs, OpenAI gpt-audio), песни — Google Lyria и ElevenLabs Music.
Распознавание речи — Whisper (MIT, OpenAI) и GigaAM v3 (MIT, © GigaChat Team / Сбер); рантайм sherpa-onnx — Apache-2.0 (k2-fsa).
Только для личного некоммерческого использования.
"""


# 29.11 (предрелизный аудит A.1): публичный config.json собирается ТОЛЬКО из этого шаблона с безопасными
# дефолтами — личный cb-radio/config.json разработчика в релиз больше не читается (оттуда утекали actors_off,
# стримерские тайминги, overlay.enabled=true и 11 включённых пилотов, включая donation_pilot с сетевым опросом).
# Структура сверена с DEFAULT_CFG cb_radio.py.
# 30.11 (решение Шефа о составе публичных пилотов): True — gigaam_pilot (без модели стартовая самопроверка
# Ears._bench сама отключит его — решение Дмитрия 24.11), horn_pilot, hooks_pilot, arcs_pilot, cab_bed_pilot,
# ads_pilot; False — все стримерские (voicedsp/streambot/stream_mode/donation/stream_greet/stream_news/
# stream_viewers/stream_donate_pitch) и прочие необкатанные.
PUBLIC_CFG = {
    "actors_off": [],
    "gap_min_s": 300,
    "gap_max_s": 720,
    "first_after_s": [60, 180],
    "volume": 0.8,
    "device": None,
    "require_engine_on": True,
    "kerchunk_gap_s": [100, 320],
    "greet_reply_chance": 0.85,
    "foreign_per_hour": 14.0,
    "foreign_night_factor": 0.85,
    "ptt": {"device": "", "button": None},
    "mic": {"enabled": True, "device": "", "model": "small"},
    "ptt_sounds": {"press": "beep", "release": "roger", "volume": 0.5},
    "world": {"enabled": True, "range_m": 12000, "spawn_after_quiet_s": 150,
              "cooldown_s": 3600, "companion_chance": 0.25},
    "enter_cue": True,
    "air": "normal",
    "static": "low",
    "overlay": {"enabled": False, "port": 47823},
    "convoy": {"bind": "127.0.0.1", "pin": "", "host": "127.0.0.1:47821"},
    "lock_port": 47819,
    "gigaam_pilot": True,
    "horn_pilot": True,
    "hooks_pilot": True,
    "arcs_pilot": True,
    "voicedsp_pilot": False,
    "streambot_pilot": False,
    "stream_mode_pilot": False,
    "donation_pilot": False,
    "stream_greet_pilot": False,
    "stream_news_pilot": False,
    "stream_viewers_pilot": False,
    "stream_donate_pitch_pilot": False,
    "cab_bed_pilot": True,
    "ads_pilot": True,
    "update": {"url": "", "channel": "public", "auto": True},
}


CACHE = Path(__file__).resolve().parents[2] / "build" / "opus_cache"
MUSIC_SKIP_PREFIXES = ("fonoteka_", "night_", "drums_")   # 29.11: в поставку не идут (фонотека эфира, ночной пул, барабанные нарезки)
VARIANT = [None]


def opus(src, dst):
    """2026-11-05: an Opus file differs byte-for-byte on every encode (random stream serial), so every release
    re-sent ALL sounds to players (1.14: 83 MB). The same wav -> the same .ogg as last time, from the cache."""
    import hashlib
    key = hashlib.sha256(Path(src).read_bytes()).hexdigest()
    c = CACHE / (VARIANT[0] or "_") / key[:2] / (key + ".ogg")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not c.exists():
        x, sr = sf.read(src, dtype="float32")
        c.parent.mkdir(parents=True, exist_ok=True)
        tmp = c.with_name(key + ".tmp.ogg")
        sf.write(tmp, x, sr, format="OGG", subtype="OPUS")
        tmp.replace(c)
    shutil.copy2(c, dst.with_suffix(".ogg"))


def filter_stream_banter(A, out, d):
    """Стрим-бантер в сборке: ровно строки level3 json; сверка по ТЕКСТУ из manifest.json
    источника (не по номеру): личные wav 04+ (позывной «Железяка») отсеяны personal_rel, но
    при рассинхроне нумерации подбираем файлы по тексту. В сборке файлы перенумеровываются
    01..N, index.json переписывается под N. Нехватка файла = стоп сборки (доклад)."""
    issues = []
    for actor, lines in (d.get("reactions", {}).get("stream_banter") or {}).items():
        if actor in PERSONAL:                     # Сорока: её аудио персональное, в сборке папки нет by design
            continue
        src_dir = A / "reactions" / "stream_banter" / actor
        dst_dir = out / "audio" / "reactions" / "stream_banter" / actor
        if not dst_dir.exists():
            issues.append(f"stream_banter/{actor}: нет сборочной папки")
            continue
        man_f = src_dir / "manifest.json"
        man = json.loads(man_f.read_text(encoding="utf-8")) if man_f.exists() else {}
        nums = sorted({int(k) for k in man})

        def text_of(n):
            parts = man.get(f"{n:02d}", "").split("|")   # voice|model|stab|TEXT|far=..
            return parts[3] if len(parts) >= 4 else None

        expected = [ln["text"] if isinstance(ln, dict) else ln for ln in lines]
        keep, used = [], set()
        for i, want in enumerate(expected, 1):
            hit = next((n for n in nums if n not in used and text_of(n) == want), None)
            if hit is None:
                issues.append(f"stream_banter/{actor}: нет wav для строки {i} ({want[:40]}…)")
            else:
                used.add(hit)
                keep.append(hit)
        if issues:
            continue
        for f in dst_dir.glob("*.ogg"):               # пересобираем папку под keep
            f.unlink()
        for new, old in enumerate(keep, 1):
            opus(A / "reactions" / "stream_banter" / actor / f"{old:02d}.wav",
                 dst_dir / f"{new:02d}.ogg")
        (dst_dir / "index.json").write_text(json.dumps({"actors": [actor] * len(keep)}),
                                            encoding="utf-8")
    return issues


def main(variant):
    assert variant in HANDLE, " | ".join(HANDLE)
    VARIANT[0] = variant
    out = OUT_BASE / variant / "CB-Radio"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    d = json.loads((ROOT / "phrases" / "level3_eleven.json").read_text(encoding="utf-8"))
    A = ROOT / "audio"
    var_dir = A / "variants" / variant
    handle_rel = set()
    for sid, ls in d["scenes"].items():
        handle_rel |= {f"scenes/{sid}/{i:02d}" for i, ln in enumerate(ls, 1) if "v_neutral" in ln}
    for g, ks in d["reactions"].items():
        if g.startswith("_"):
            continue
        for k, ls in ks.items():
            if not k.startswith("_"):
                handle_rel |= {f"reactions/{g}/{k}/{i:02d}" for i, ln in enumerate(ls, 1) if "v_neutral" in ln}
    for name, a in d["actors"].items():                         # сольные реплики с вариантом (12.11: 40 строк звучали «Железякой» в общей сборке)
        handle_rel |= {f"level3/{name}/{i:02d}" for i, ln in enumerate(a.get("phrases", []), 1)
                       if isinstance(ln, dict) and "v_neutral" in ln}
    # личный локальный пул (17.11): его wav-и лежат в общих пулах (позиции после основных строк),
    # в релиз не идут — источник personal_local.json (локальный, не в git)
    personal_rel = set()
    pl = ROOT / "phrases" / "personal_local.json"
    if pl.exists():
        try:
            pd = json.loads(pl.read_text(encoding="utf-8"))
            for g, kinds in (pd.get("reactions") or {}).items():
                for k, lines in kinds.items():
                    base = len(d.get("reactions", {}).get(g, {}).get(k, []))
                    personal_rel |= {f"reactions/{g}/{k}/{base + i:02d}" for i in range(1, len(lines) + 1)}
        except (OSError, ValueError):
            pass
    n = skipped = fallback_neutral = 0
    for sub in ("level3", "scenes", "reactions", "fx"):
        for f in sorted((A / sub).rglob("*.wav")):
            rel = f.relative_to(A).with_suffix("").as_posix()
            parts = rel.split("/")
            if any(p.startswith("_") for p in parts[:-1]):
                continue                                          # архивные/мусорные папки (_arcs22_gpt_backup, _retired_*, fx/_rejected)
            if "_dry" in f.stem or not (f.stem.isdigit() or sub == "fx"):
                continue                                          # sources, dropped lines
            if any(p in PERSONAL for p in parts):
                continue                                          # Сорока's dirs
            if rel in personal_rel:
                continue                                          # личный локальный пул (Железяка)
            if any(p.startswith("only_") and p != f"only_{variant}" for p in parts):
                continue                                          # another build's personal lines
            src = f
            if rel in handle_rel:
                v = var_dir / (rel + ".wav")
                if not v.exists():
                    # 04.12: именного wav ещё нет (сборка до gen_variants) — нейтральный вместо пропуска строки
                    vn = A / "variants" / "neutral" / (rel + ".wav")
                    if vn.exists():
                        v = vn
                        fallback_neutral += 1
                    else:
                        skipped += 1
                        continue
                src = v
            elif sub in ("reactions", "scenes"):
                idx = f.parent / ("index.json" if sub == "reactions" else "scene.json")
                try:
                    acts = json.loads(idx.read_text(encoding="utf-8"))["actors"]
                    if acts[int(f.stem) - 1] in PERSONAL:
                        continue                                  # Сорока inside a shared reaction pool
                except (OSError, ValueError, KeyError, IndexError):
                    pass
            opus(src, out / "audio" / (rel + ".ogg"))
            n += 1
    for meta in list((A / "reactions").rglob("index.json")) + list((A / "scenes").rglob("scene.json")):
        rel = meta.relative_to(A)
        if any(p.startswith("_") for p in rel.parts[:-1]):
            continue                                          # архивные папки (_retired_* и т.п.)
        if any(p in PERSONAL for p in rel.parts):
            continue
        if any(p.startswith("only_") and p != f"only_{variant}" for p in rel.parts):
            continue
        (out / "audio" / rel).parent.mkdir(parents=True, exist_ok=True)
        if rel.name == "index.json" and rel.parts[0] == "reactions":
            acts = json.loads(meta.read_text(encoding="utf-8"))["actors"]
            prefix = rel.parent.as_posix()
            if prefix == ".":
                prefix = ""
            keep = [a for i, a in enumerate(acts, 1) if f"{prefix}/{i:02d}" not in personal_rel]
            (out / "audio" / rel).write_text(json.dumps({"actors": keep}, ensure_ascii=False), encoding="utf-8")
        else:
            shutil.copy2(meta, out / "audio" / rel)
    # stream_banter: только общие строки level3 (личный пул «Железяка» — вне релиза),
    # сверка по тексту manifest, не по номеру файла
    issues = filter_stream_banter(A, out, d)
    if issues:
        raise SystemExit("stream_banter не сошёлся со сборкой:\n  " + "\n  ".join(issues))
    # a scene with a missing line (a name call without a voiced variant) is dropped whole
    for sj in (out / "audio" / "scenes").rglob("scene.json"):
        acts = json.loads(sj.read_text(encoding="utf-8"))["actors"]
        if any(not (sj.parent / f"{i:02d}.ogg").exists() for i in range(1, len(acts) + 1)):
            print("  без сценки:", sj.parent.name)
            shutil.rmtree(sj.parent)
            d["scenes"].pop(sj.parent.name, None)
    # phrases: without Сорока (no driver, no roles); the radio reads actors/roles/schedules from it
    for k in PERSONAL:
        d["actors"].pop(k, None)
    for g in [g for g in d["reactions"] if g.startswith("only_") and g != f"only_{variant}"]:
        d["reactions"].pop(g)                                     # no other build's personal texts either
    d["player_handle"] = HANDLE[variant]
    (out / "phrases").mkdir()
    # secrets (tainik.py, 2026-11-06): texts + trigger words -> phrases/x.dat (encoded), audio -> reactions/x/<faceless>
    sys.path.insert(0, str(ROOT))
    import tainik
    sec = {"intents": json.loads((ROOT / "phrases" / "secrets_src.json").read_text(encoding="utf-8"))["intents"],
           "texts": {}}
    for k in tainik.kinds(sec):
        lines = d["reactions"].get("intent", {}).pop(k, [])
        sec["texts"][k] = [ln["text"] for ln in lines]
        src_dir = out / "audio" / "reactions" / "intent" / k
        if src_dir.exists():
            dst = out / "audio" / "reactions" / "x" / tainik.dirname(k)
            dst.parent.mkdir(parents=True, exist_ok=True)
            src_dir.replace(dst)
    # 19.11 (P0-4, промт stabilizaciya_2026-11-19): ключ отправки диагностических отчётов (upload-only,
    # сервисный аккаунт kanal15-reporter — только PUT в kanal15-reports/in/). Ключ — локальный секрет ВНЕ git
    # (build/ в .gitignore): две строки (access key id, secret) в build/report_upload_key.txt. Без ключа
    # сборка прерывается — иначе «Отправить журнал» в собранном релизе всегда уходила бы в fallback
    # «нет ключа отправки». Ключ извлекаем из клиента — предусмотрена ротация (см. RELEASE.md).
    key_file = ROOT.parent / "build" / "report_upload_key.txt"
    try:
        key_lines = [x.strip() for x in key_file.read_text(encoding="utf-8-sig").splitlines() if x.strip()]
    except OSError:
        key_lines = []
    if len(key_lines) < 2:
        raise SystemExit(f"Нет ключа отправки отчётов: положите две строки (access key id и secret) в {key_file}\n"
                         f"(файл вне git, см. RELEASE.md, раздел «Ключ отправки отчётов»). Сборка прервана.")
    sec["rk"] = key_lines[:2]
    (out / "phrases" / "x.dat").write_bytes(tainik.encode(sec))
    print("  секреты в тайнике:", {k: len(v) for k, v in sec["texts"].items()})
    (out / "phrases" / "level3_eleven.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    # 29.11 (аудит A.2): профили voicedsp (проезжие/ночная мистика/стримбот) — без файла voicedsp молчит
    dsp_f = ROOT / "phrases" / "dsp_profiles.json"
    if dsp_f.exists():
        shutil.copy2(dsp_f, out / "phrases" / "dsp_profiles.json")
    for c in CODE:
        (out / c).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / c, out / c)
    # 24.11 (решение Дмитрия): zip-вариант остаётся ЛЁГКИМ и whisper-only — модель GigaAM (222 МБ) в zip НЕ
    # идёт (кандидат models/gigaam-v3 в pack_release не копируется нигде). gigaam_pilot=True в дефолте безопасен:
    # стартовая самопроверка Ears._bench (нужен этот bench-файл!) не находит модель и сама переключает рацию на
    # whisper. Файл README zip-варианта ниже честно говорит, что скачивание модели — при первом нажатии тангенты.
    (out / "bench").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "bench" / "stt_bench.wav", out / "bench" / "stt_bench.wav")
    (out / "map").mkdir()
    shutil.copy2(ROOT / "map" / "cities_full.json", out / "map" / "cities_full.json")
    # 29.11 (аудит A.2): связи актёров — без файла relations() пуст и диалоги knows уходят в knows_none
    rel_f = ROOT / "map" / "actor_relations.json"
    if rel_f.exists():
        shutil.copy2(rel_f, out / "map" / "actor_relations.json")
    # 03.12 (мега-сборка): города модовых карт — world.ext_cities (без файла off-map как раньше)
    ext_f = ROOT / "map" / "cities_ext.json"
    if ext_f.exists():
        shutil.copy2(ext_f, out / "map" / "cities_ext.json")
    shutil.copy2(ROOT / "music" / "CREDITS.md", out / "CREDITS.md")
    # 25.11: music/ в поставку уходит сжатым (opus 56k mono, как audio/, но битрейт под «фон
    # под тангентой» — радио-цепочка cab_bed всё равно режет полосу 300–3000 Гц). wav — в git,
    # ogg — в установщик и канал обновлений (updater MANAGED music/ уже есть).
    (out / "music").mkdir(exist_ok=True)
    import hashlib
    import subprocess as _sp
    for m_f in sorted((ROOT / "music").glob("*.wav")):
        if m_f.name.startswith(MUSIC_SKIP_PREFIXES):
            continue                                          # фонотека/ночной пул/барабаны — не для поставки
        ogg = out / "music" / (m_f.stem + ".ogg")
        key = hashlib.sha256(m_f.read_bytes()).hexdigest()   # 29.11: тот же wav -> тот же ogg из кэша (как в opus())
        c = CACHE / "music_56k" / key[:2] / (key + ".ogg")
        if not c.exists():
            c.parent.mkdir(parents=True, exist_ok=True)
            tmp = c.with_name(key + ".tmp.ogg")
            r = _sp.run(["ffmpeg", "-v", "error", "-y", "-i", str(m_f),
                         "-ac", "1", "-c:a", "libopus", "-b:a", "56k", str(tmp)],
                        capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit(f"music: не смог сжать {m_f.name}: {r.stderr[:200]}")
            tmp.replace(c)
        shutil.copy2(c, ogg)
    # 25.11: реклама — сразу ogg (сжато при подготовке роликов), копируем как есть
    shutil.copytree(ROOT / "ads", out / "ads")
    # 29.11 (аудит A.1): конфиг релиза — из PUBLIC_CFG, а не из личного config.json разработчика.
    cfg = copy.deepcopy(PUBLIC_CFG)
    cfg["build"] = variant                    # -> reactions/only_<build> (personal lines, e.g. Ласточка for Кирилл)
    chf = ROOT / "tools" / "update_channels.json"
    if chf.exists():                          # auto-update: where this build looks for new versions
        ch = json.loads(chf.read_text(encoding="utf-8"))
        cfg["update"] = {"url": f"https://storage.yandexcloud.net/{ch['bucket']}",
                         "channel": ch["channels"].get(variant, "public"), "auto": True}
    (out / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
    # 29.11 (аудит A.12): pystray/pillow/pynput/requests — реальные runtime-зависимости рации, без них
    # zip-сборка по этому requirements не поднимала трей, иконку, тангенту pynput и сетевые опросы.
    (out / "requirements.txt").write_text(
        "numpy\nscipy\nsoundfile\nsounddevice\nfaster-whisper\npygame-ce\npystray\npillow\npynput\nrequests\n",
        encoding="utf-8")
    # installer: a window with «Кардан крутится» playing and a mute button (user 2026-11-04: «это шедевр»)
    shutil.copy2(ROOT / "tools" / "release_installer.py", out / "installer.py")
    from math import gcd
    from scipy.signal import resample_poly
    x, sr = sf.read(ROOT / "music" / "lyria_src" / "rock_lyria_kardan.mp3", dtype="float32", always_2d=True)
    g_ = gcd(32000, sr)
    y = resample_poly(x.mean(axis=1), 32000 // g_, sr // g_)
    (out / "installer").mkdir()
    shutil.copy2(ROOT / "installer_art" / "banner_final.png", out / "installer" / "banner.png")
    shutil.copy2(ROOT / "installer_art" / "icon.png", out / "installer" / "icon.png")
    (out / "installer" / "plugins").mkdir()
    # Funbit ets2-telemetry.dll: локальный путь у разработчика или переменная окружения ETS2_TELEMETRY_DLL
    ets2_dll = Path(os.environ["ETS2_TELEMETRY_DLL"]) if os.environ.get("ETS2_TELEMETRY_DLL") else None
    if ets2_dll is None:
        for lib in (Path("G:/SteamLibrary"), Path("C:/Program Files (x86)/Steam"), Path("D:/SteamLibrary")):
            cand = lib / "steamapps/common/Euro Truck Simulator 2/bin/win_x64/plugins/ets2-telemetry.dll"
            if cand.exists():
                ets2_dll = cand
                break
    if ets2_dll is None or not ets2_dll.exists():
        raise SystemExit("ets2-telemetry.dll не найден: укажи путь в переменной окружения ETS2_TELEMETRY_DLL")
    shutil.copy2(ets2_dll, out / "installer" / "plugins" / "ets2-telemetry.dll")   # makes SimTelemetryETS2
    # 1.26: RenCloud scs-sdk-plugin (MIT, v1.12.1, sha256 1d03dbc7...) -> Local\\SCSTelemetry: fines and the job without SimHub
    shutil.copy2(ROOT / "vendor" / "scs-telemetry.dll", out / "installer" / "plugins" / "scs-telemetry.dll")
    sf.write(out / "installer" / "kardan_kruchitsya.wav", (y / (abs(y).max() + 1e-9) * 0.85).astype("float32"),
             32000, subtype="PCM_16")
    (out / "Установка.cmd").write_text(
        "@echo off\r\nchcp 65001 >nul\r\n"
        "where py >nul 2>nul || (echo Нужен Python 3.11+ с python.org, при установке отметь Add to PATH & pause & exit /b 1)\r\n"
        "start \"\" py -3w \"%~dp0installer.py\"\r\n", encoding="utf-8")
    for name, arg in (("CB Radio.cmd", ""), ("Проверка кнопки.cmd", " --ptt-test")):
        (out / name).write_text("@echo off\r\nchcp 65001 >nul\r\ntitle CB-рация (ETS2)\r\n"
                                f"\"%~dp0.venv\\Scripts\\python.exe\" -W ignore \"%~dp0cb_radio.py\"{arg}\r\npause\r\n",
                                encoding="utf-8")
    who = {"kirill": "Кирилл, Сиди-Посиди", "alive": "Алексей, Лёха, Пятьдесят пятый",
           "shturman": "Сергей, Серёжа, Штурман"}.get(variant, "без обращения по имени")
    (out / "README.md").write_text(README.format(who=who), encoding="utf-8")
    # never ship secrets / personal files / live-state artifacts (crash.log — след selftest в папке сборки)
    bad = [p for p in out.rglob("*") if p.is_file() and (p.name.endswith("_key.txt") or p.name in
           ("state.json", "world_state.json", "hazards.json", "cb_radio.log", "crash.log", "last_ptt.wav"))]
    assert not bad, bad
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    print(f"{variant}: {n} звуков, пропущено без варианта {skipped}, нейтральных вместо именных {fallback_neutral}, "
          f"размер {size / 1e6:.1f} МБ -> {out}")


if __name__ == "__main__":
    main(sys.argv[1])
