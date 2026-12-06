"""Build the one-file installer (2026-11-04). Run from the repo root with the BUILD venv:
  build\\venv\\Scripts\\python.exe cb-radio\\tools\\build_exe.py kirill | neutral
Needs: release/<variant>/CB-Radio made by pack_release.py (the air in Opus, phrases, map, config, plugin, art).
Steps: PyInstaller CB-Radio.exe (onedir) -> fix old VC runtime DLLs -> app folder + whisper-small model ->
payload.zip -> PyInstaller CB-Radio-Setup*.exe (onefile, windowed, splash) with payload inside."""
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

CB = Path(__file__).resolve().parents[1]
BASE = CB.parent
BUILD = BASE / "build"
PY = BUILD / "venv" / "Scripts" / "python.exe"
SYS32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"   # 29.11 (аудит A.18): без хардкода диска
WHISPER_CACHE = (Path.home() / ".cache" / "huggingface" / "hub"
                 / "models--Systran--faster-whisper-small" / "snapshots")
PYI_COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"
import json as _json
VER = _json.loads((CB / "version.json").read_text(encoding="utf-8"))


def whisper_model():
    """Папка кэша whisper-small. 29.11 (аудит A.18): поиск вынесен из уровня импорта — раньше отсутствие
    кэша роняло скрипт голым StopIteration до любого понятного сообщения."""
    try:
        return next(WHISPER_CACHE.glob("*"))
    except StopIteration:
        raise SystemExit(f"Не найден кэш модели whisper-small: {WHISPER_CACHE}\n"
                         "Сначала запусти рацию из исходников и нажми тангенту (модель скачается один раз), "
                         "либо положи модель в этот кэш вручную.")
README = """# Канал 15 — мультиплеер для интровертов

Версия {ver} от {date}. Что нового — CHANGELOG.md.

Рация для одиночной игры в Euro Truck Simulator 2. Никаких чужих людей, но и тишины в кабине не будет: по трассе едут водители-персонажи
со своими рейсами, ты слышишь тех, кто рядом, и можешь ответить им голосом через тангенту на руле. {who}

Запуск: ярлык «Канал 15» на рабочем столе. Запускай ДО игры (окно поверх игры ставит её на паузу).
Кнопку рации и плагин телеметрии можно настроить заново: запусти установщик ещё раз (настройки не сотрутся).
Интернет не нужен.
Проект бесплатный. Если захочется поддержать — пункт «☕ На токены и хлебушек» в меню значка рации.

Музыка в кабинах: см. CREDITS.md. Карта городов: координаты из игры и © участники OpenStreetMap.
Голоса сгенерированы ИИ (ElevenLabs, OpenAI gpt-audio), песни — Google Lyria и ElevenLabs Music. Распознавание речи — Whisper (MIT) и GigaAM (MIT, Сбер).
Только для личного некоммерческого использования.
"""


def run(args, cwd=BUILD):
    print(">", " ".join(map(str, args)), flush=True)
    subprocess.run(args, cwd=cwd, check=True)


def build_radio():
    run([PY, "-m", "PyInstaller", "--noconfirm", "--log-level", "ERROR", "radio.spec"])
    internal = BUILD / "dist" / "CB-Radio" / "_internal"
    for dll in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        if (internal / dll).exists() and (SYS32 / dll).exists():
            shutil.copy2(SYS32 / dll, internal / dll)         # PyInstaller picked a 2016 copy that crashes


def build_uninstaller():
    spec = BUILD / "uninstall.spec"
    spec.write_text(f"""
a = Analysis([r"{CB / 'tools' / 'uninstall_app.py'}"], pathex=[r"{CB}"], hiddenimports=["gamecheck"],
             excludes=["numpy", "scipy"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="Uninstall", icon=r"{BUILD / 'cb_radio.ico'}",
          console=False, upx=False)
""", encoding="utf-8")
    run([PY, "-m", "PyInstaller", "--noconfirm", "--log-level", "ERROR", str(spec)])


def build_app(variant):
    rel = BASE / "release" / variant / "CB-Radio"
    app = BUILD / f"app_{variant}"
    if app.exists():
        shutil.rmtree(app)
    shutil.copytree(BUILD / "dist" / "CB-Radio", app)
    (app / "app").mkdir()                       # the radio's own code: plain .py, updated without touching any exe
    # RELEASE-PACK-1 (ревизия v1.41): состав модулей — из единого manifest (cb-radio/runtime_modules.json),
    # ручные списки запрещены (контроль: tools/check_release_modules.py)
    sys.path.insert(0, str(CB / "tools"))
    import release_manifest
    _root_mods, _tools_mods = release_manifest.load()
    for mod in _root_mods:
        shutil.copy2(CB / f"{mod}.py", app / "app" / f"{mod}.py")
    for mod in _tools_mods:
        shutil.copy2(CB / "tools" / f"{mod}.py", app / "app" / f"{mod}.py")
    # 24.11 (решение Дмитрия): GigaAM v3 в поставке (MIT, Сбер) + эталон для стартовой самопроверки (без него
    # _bench молча пропускается и при отсутствующей модели пилот не отключится — только нужные файлы модели)
    giga_src = BUILD / "sherpa-onnx-nemo-transducer-punct-giga-am-v3-russian-2025-12-16"
    giga_dst = app / "models" / "gigaam-v3"
    giga_dst.mkdir(parents=True)
    for f in ("encoder.int8.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt", "LICENSE", "README.md"):
        shutil.copy2(giga_src / f, giga_dst / f)
    shutil.copytree(CB / "bench", app / "bench")
    for part in ("audio", "music", "ads", "phrases", "map", "config.json", "CREDITS.md"):   # ads/ — реклама, уже ogg   # 25.11: music/ — движковый бед
        src = rel / part
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, app / part)
    (app / "installer" / "plugins").mkdir(parents=True)
    shutil.copy2(rel / "installer" / "plugins" / "ets2-telemetry.dll", app / "installer" / "plugins")
    (app / "installer" / "plugins" / "vc").mkdir()        # Visual C++ 2012 x64 for the plugin (app-local copy)
    shutil.copy2(SYS32 / "msvcr110.dll", app / "installer" / "plugins" / "vc" / "msvcr110.dll")
    # 1.26: the fines plugin (RenCloud scs-telemetry.dll) and the Visual C++ 2015-2022 DLLs it imports
    shutil.copy2(rel / "installer" / "plugins" / "scs-telemetry.dll", app / "installer" / "plugins")
    for dll in ("msvcp140.dll", "vcruntime140.dll"):
        shutil.copy2(SYS32 / dll, app / "installer" / "plugins" / "vc" / dll)
    shutil.copy2(rel / "installer" / "icon.png", app / "installer" / "icon.png")
    shutil.copy2(BUILD / "dist" / "Uninstall.exe", app / "Uninstall.exe")
    shutil.copytree(whisper_model(), app / "models" / "whisper-small")
    who = {"kirill": "Обращения к игроку: Кирилл, Сиди-Посиди.",
           "alive": "Обращения к игроку: Алексей, Лёха, «Пятьдесят пятый».",
           "shturman": "Обращения к игроку: Сергей, Серёжа, Штурман."}.get(variant, "Водители обращаются к тебе без имени.")
    (app / "README.md").write_text(README.format(who=who, ver=VER["version"], date=VER["date"]), encoding="utf-8")
    shutil.copy2(CB / "version.json", app / "version.json")
    shutil.copy2(CB / "CHANGELOG.md", app / "CHANGELOG.md")
    # 28.11 вечер: crash.log (след прогона selftest по папке сборки) — живой артефакт, в поставку не идёт
    for live in (app / "crash.log",):
        if live.exists():
            live.unlink()
    return app


def build_payload(app, variant):
    pz = BUILD / f"payload_{variant}.zip"
    with zipfile.ZipFile(pz, "w") as z:
        for f in sorted(app.rglob("*")):
            if f.is_file():
                # 1.02: everything but Opus is deflated. Besides size, this hides the PyInstaller cookies of
                # CB-Radio.exe / Uninstall.exe: the payload now sits at the END of the setup exe and the bootloader
                # looks for its own cookie from the end — a stored inner exe would be found first.
                store = f.suffix == ".ogg"
                z.write(f, f.relative_to(app), compress_type=zipfile.ZIP_STORED if store else zipfile.ZIP_DEFLATED,
                        compresslevel=None if store else 6)
    if PYI_COOKIE in pz.read_bytes():
        raise SystemExit("в payload видна метка PyInstaller — установщик не запустится")
    print("payload", round(pz.stat().st_size / 1e6), "MB")
    return pz


def build_setup(variant, payload):
    rel = BASE / "release" / variant / "CB-Radio"
    art = BUILD / "art"
    if art.exists():
        shutil.rmtree(art)
    art.mkdir()
    for f in ("banner.png", "icon.png", "kardan_kruchitsya.wav"):
        shutil.copy2(rel / "installer" / f, art / f)
    shutil.copy2(CB / "installer_art" / "side_banner.png", art / "side_banner.png")
    shutil.copy2(CB / "version.json", art / "version.json")
    tag = {"kirill": "-Kirill", "alive": "-Alexey", "shturman": "-Shturman"}.get(variant, "")      # personal builds carry the owner's name
    name = f"Kanal15-Setup{tag}-v{VER['version']}"
    spec = BUILD / f"setup_{variant}.spec"
    spec.write_text(f'''
a = Analysis([r"{CB / "tools" / "setup_app.py"}"], pathex=[r"{CB / "tools"}", r"{CB}"],
             hiddenimports=["release_installer", "mic", "gamecheck", "sounddevice", "_sounddevice_data",
                            "pynput.keyboard", "pynput.mouse", "pynput._util.win32",
                            "pynput.keyboard._win32", "pynput.mouse._win32"],
             datas=[(r"{art}", "art")], excludes=["numpy", "scipy"])
a.datas = [d for d in a.datas]
splash = Splash(r"{art / "banner.png"}", binaries=a.binaries, datas=a.datas, text_pos=(24, 188), text_size=9,
                text_color="#c5c8c6", text_default="Запускаю установщик…")
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, splash, splash.binaries, a.binaries, a.datas, [], name="{name}", icon=r"{BUILD / "cb_radio.ico"}",
          console=False, upx=False)
''', encoding="utf-8")
    run([PY, "-m", "PyInstaller", "--noconfirm", "--log-level", "ERROR", str(spec)])
    out = BUILD / "dist" / f"{name}.exe"
    final = BASE / "release" / f"{name}.exe"
    with open(final, "wb") as dst:                       # setup exe + program archive appended (read in place)
        for part in (out, payload):
            with open(part, "rb") as src:
                shutil.copyfileobj(src, dst, 16 << 20)
    with zipfile.ZipFile(final) as z:                    # the archive must open from the exe
        assert z.testzip() is None, "архив в установщике повреждён"
    print("SETUP:", final, round(final.stat().st_size / 1e6), "MB")


if __name__ == "__main__":
    variant = sys.argv[1]
    if "--skip-radio" not in sys.argv:
        build_radio()
    if "--app-only" in sys.argv:              # an update: refresh build/app_<variant> only, then publish_update.py
        build_app(variant)
        print("APP:", BUILD / f"app_{variant}")
        sys.exit(0)
    build_uninstaller()
    app = build_app(variant)
    build_setup(variant, build_payload(app, variant))
