"""Значок рации возле часов вместо консольного окна (2026-11-04, выбор пользователя: «только значок в трее»).
Никаких окон поверх игры: значок ничего не открывает сам, только по клику пользователя.
Меню: состояние и кто в зоне, громкость, «Тишина в эфире», настройки (config.json), журнал эфира, выход.
Цвет точки на значке: зелёная — едем, жёлтая — пауза / мотор выключен, серая — игры нет.
Нужен пакет pystray (+ Pillow). Без него рация работает как раньше, в консоли."""
import json
import os
import sys
import threading
import traceback
from pathlib import Path

STATE = {"status": "запуск…", "st": "no_game", "inside": [], "muted": False, "quit": False}
_icon = None
DONATE_URL = "https://www.donationalerts.com/r/straysouler"   # «☕ На токены и хлебушек» (config "donate_url" overrides)
_lock = threading.Lock()
HOOKS = {}      # set by cb_radio: mics / mic_now / mic_info / mic_set / plugin_needed / plugin_install
COLORS = {"driving": (60, 190, 90), "engine_off": (235, 190, 40), "paused": (235, 190, 40), "no_game": (150, 150, 150)}


def _image(base, st):
    from PIL import Image, ImageDraw
    img = base.copy()
    d = ImageDraw.Draw(img)
    w, h = img.size
    r = w // 4
    d.ellipse((w - 2 * r - 1, h - 2 * r - 1, w - 1, h - 1), fill=COLORS.get(st, COLORS["no_game"]) + (255,),
              outline=(20, 20, 20, 255), width=max(1, w // 32))
    return img


def _base(root):
    from PIL import Image, ImageDraw
    for p in (root / "installer" / "icon.png", root / "installer_art" / "icon.png"):
        if p.exists():
            return Image.open(p).convert("RGBA").resize((64, 64), Image.LANCZOS)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))            # fallback: a gold «15» badge
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), 12, fill=(242, 193, 78, 255))
    d.text((18, 20), "15", fill=(20, 20, 20, 255))
    return img


def start(cfg, cfg_file, log_file, root, names, version="?"):
    """Start the tray icon in its own thread. Returns False if pystray is missing (radio stays in console mode)."""
    global _icon
    try:
        import pystray
        from pystray import Menu, MenuItem as Item
    except Exception:
        return False
    base = _base(root)

    def save_cfg():
        # 29.11 (предрелизный аудит B.19): config.json пишем через атомарную update_cfg главного
        # модуля (json_store + CFG_LOCK — трей больше не гоняется с главным циклом за файлом).
        # БЕЗ import cb_radio: в exe/ярлыке главный модуль — __main__, повторный import исполнил бы
        # весь cb_radio.py вторым экземпляром (та же ловушка, что чинили в ads.py).
        main_mod = sys.modules.get("cb_radio") or sys.modules.get("__main__")
        upd = getattr(main_mod, "update_cfg", None) if main_mod is not None else None
        if upd is not None:
            try:
                upd(lambda cur: cur.__setitem__("volume", cfg["volume"]))
                return
            except Exception:
                pass
        try:                                  # запасной путь: главный модуль без update_cfg
            cur = json.loads(cfg_file.read_text(encoding="utf-8-sig")) if cfg_file.exists() else {}
            cur["volume"] = cfg["volume"]
            cfg_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def set_vol(p):
        def f(icon, item):
            cfg["volume"] = p / 100
            save_cfg()
        return f

    def toggle_mute(icon, item):
        STATE["muted"] = not STATE["muted"]
        refresh()

    def open_file(path):
        def f(icon, item):
            try:
                os.startfile(str(path))
            except OSError:
                pass
        return f

    def open_url(url):
        def f(icon, item):
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        return f

    def changelog(icon, item):
        # 29.11 (предрелизный аудит B.19): в zip-сборке CHANGELOG.md нет — понятное уведомление
        # вместо молчания; чистая Windows 11 не знает ассоциацию .md — fallback через notepad.exe.
        p = root / "CHANGELOG.md"
        if not p.exists():
            try:
                (HOOKS.get("log") or (lambda m: None))("что нового: CHANGELOG.md в эту сборку не входит")
            except Exception:
                pass
            notify("Файл «Что нового» (CHANGELOG.md) в эту сборку не входит.")
            return
        try:
            os.startfile(str(p))
        except OSError:
            try:
                import subprocess
                subprocess.Popen(["notepad.exe", str(p)])
            except OSError:
                pass

    def quit_(icon, item):
        STATE["quit"] = True                  # the main loop saves the world and exits...
        icon.visible = False

        def _bye():
            # 29.11 (предрелизный аудит A.15): os._exit обходит atexit(_flush_log) — буфер журнала
            # терял последние ~2 с записей. Сначала флаш через главный модуль (БЕЗ повторного
            # import cb_radio — в exe он живёт как __main__), потом выход.
            main_mod = sys.modules.get("cb_radio") or sys.modules.get("__main__")
            flush = getattr(main_mod, "_flush_log", None) if main_mod is not None else None
            try:
                if flush:
                    flush()
            finally:
                os._exit(0)
        threading.Timer(4.0, _bye).start()   # ...unless it is busy playing a long scene: then just go

    def inside_text(item):
        who = [names.get(k, k) for k in STATE["inside"]]
        return "В зоне: " + (", ".join(who) if who else "никого")

    def hook(name, default=None):
        def f(*a):
            fn = HOOKS.get(name)
            try:
                return fn(*a) if fn else default
            except Exception:
                # 19.11: молчаливая смерть hook'а оставляет нас слепыми — причина уходит в журнал рации
                try:
                    (HOOKS.get("log") or (lambda m: None))(f"трей: ошибка в hook {name}:\n" + traceback.format_exc())
                except Exception:
                    pass
                return default
        return f

    def mic_items():
        now = hook("mic_now", "")()
        names = hook("mics", [])() or []
        if not names:
            return (Item("микрофонов не найдено", None, enabled=False),)
        return tuple(Item(n, (lambda n: lambda icon, item: hook("mic_set")(n))(n),
                          checked=(lambda n: lambda i: n == hook("mic_now", "")())(n), radio=True) for n in names)

    def air_items():
        return tuple(Item(name, (lambda k: lambda icon, item: hook("air_set")(k))(k),
                          checked=(lambda k: lambda i: hook("air_now", "normal")() == k)(k), radio=True)
                     for k, name in (hook("air_levels", [])() or []))

    def static_items():
        return tuple(Item(name, (lambda k: lambda icon, item: hook("static_set")(k))(k),
                          checked=(lambda k: lambda i: hook("static_now", "mid")() == k)(k), radio=True)
                     for k, name in (hook("static_levels", [])() or []))

    vol = Menu(*[Item(f"{p}%", set_vol(p), checked=lambda i, p=p: round(float(cfg["volume"]) * 100) == p, radio=True)
                 for p in (25, 50, 80, 100)])
    # 24.11 (заказ Дмитрия «меню уже огромное»): журнал и стрим — в подменю, поведение пунктов не меняется
    journal = Menu(
        # 22.11 (стрим #13): полный журнал эфира (страница /journal оверлея) — отдельно от лог-файла
        Item("Журнал эфира (веб)…", open_url("http://127.0.0.1:47823/journal")),
        Item("Журнал эфира (файл)…", open_file(log_file)),
        # 19.11: callback исполняется ВНУТРИ message-loop потока pystray сразу из TrackPopupMenuEx —
        # модальное окно (MessageBox) из него зависает: кнопки не отвечают. send_report гоним
        # в свежий поток, из callback только запуск.
        Item("Отправить журнал разработчикам…",
             lambda icon, item: threading.Thread(target=hook("report"), daemon=True).start()),
    )
    stream = Menu(
        # 24.11 (заказ Дмитрия): тумблер дублирует голосовые «мы на стриме»/«стрим закончен» — тот же
        # сеттер через заявку в главный цикл; галочка читается при построении меню (= актуальное STREAM_ON)
        Item("Режим стримера", lambda icon, item: hook("stream_toggle")(),
             checked=lambda i: bool(hook("stream_on", False)())),
        Item("Оверлей для стрима", lambda icon, item: hook("overlay_toggle")(),
             checked=lambda i: bool(hook("overlay_on", False)())),
        Item(lambda i: "  OBS → Браузер: " + str(hook("overlay_url", "")() or ""), None, enabled=False,
             visible=lambda i: bool(hook("overlay_on", False)())),
    )
    menu = Menu(
        Item(lambda i: f"Канал 15 v{version} · {STATE['status']}", None, enabled=False),
        Item(inside_text, None, enabled=False),
        Item(lambda i: "Микрофон: " + str(hook("mic_now", "—")() or "—")[:60], None, enabled=False),
        Item(lambda i: "Последнее нажатие: " + str(hook("mic_info", "—")() or "—")[:60], None, enabled=False),
        Item(lambda i: "Кнопка рации: " + str(hook("ptt_now", "—")() or "—")[:60], None, enabled=False),
        Menu.SEPARATOR,
        Item("Переназначить кнопку рации…",
             lambda icon, item: threading.Thread(target=hook("ptt_rebind"), daemon=True).start()),
        # 29.11 (предрелизный аудит B.19): plugin_install/admin_fix ждут UAC/PowerShell
        # (run_admin_ps wait=True до 120 с) — из message-loop потока pystray весь трей висел.
        # В фоновый поток, как «Отправить журнал»/«Переназначить кнопку».
        Item("Исправить плагин телеметрии",
             lambda icon, item: threading.Thread(target=hook("plugin_install"), daemon=True).start(),
             visible=lambda i: bool(hook("plugin_needed", False)())),
        Item("Снять с игры запуск от администратора",
             lambda icon, item: threading.Thread(target=hook("admin_fix"), daemon=True).start(),
             visible=lambda i: hook("admin_state", None)() == "flag"),
        Item("Перезапустить рацию с правами администратора", lambda icon, item: hook("admin_restart")(),
             visible=lambda i: hook("admin_state", None)() == "restart"),
        Item("Громкость", vol),
        Item("Эфир", Menu(air_items)),
        Item("Помехи", Menu(static_items)),
        Item("Микрофон", Menu(mic_items)),
        Item("Тишина в эфире", toggle_mute, checked=lambda i: STATE["muted"]),
        # 25.11 (решение Дмитрия): онлайн-конвой ВРЕМЕННО убран из меню — ждёт защиты канала
        # (ревизия v1.41 CONVOY-SEC-1: пин ходил открытым текстом, дефолтный пин был слабым).
        Item("Стрим", stream),
        Item("Журнал", journal),
        Item("Обновления", Menu(
            Item(lambda i: str(hook("upd_status", "—")() or "—")[:60], None, enabled=False),
            Item(lambda i: f"Установить обновление {hook('upd_inst_ver', '')() or '…'}…",
                 lambda icon, item: hook("upd_inst_run")(),
                 visible=lambda i: bool(hook("upd_inst_ready", False)())),
            Item(lambda i: f"Скачать обновление {hook('upd_inst_ver', '')() or '…'}…",
                 lambda icon, item: hook("upd_inst_open")(),
                 visible=lambda i: bool(hook("upd_inst_dl", False)())),
            Item("Проверить сейчас", lambda icon, item: hook("upd_check")(), enabled=lambda i: bool(hook("upd_enabled", False)())),
            Item("Обновлять автоматически", lambda icon, item: hook("upd_auto")(),
                 checked=lambda i: bool(hook("upd_auto_on", True)())),
            Item("Что нового…", changelog))),
        Menu.SEPARATOR,
        # 2026-11-07 (user): a quiet voluntary donation link, nothing more - no pop-ups, no reminders, ever
        Item("☕ На токены и хлебушек", open_url(cfg.get("donate_url") or DONATE_URL)),
        Menu.SEPARATOR,
        Item("Закрываться вместе с игрой", lambda icon, item: hook("exit_with_game_toggle")(),
             checked=lambda i: bool(hook("exit_with_game_on", True)())),
        Item("Выключить рацию", quit_),
    )
    _icon = pystray.Icon("kanal15", _image(base, STATE["st"]), "Канал 15", menu)
    _icon._k15_base = base
    _icon.run_detached()
    threading.Thread(target=_window_title, daemon=True).start()   # заголовок скрытого окна для Диспетчера задач
    refresh()
    threading.Thread(target=_promote, daemon=True).start()
    return True


def _window_title(tries=20):
    """Скрытое окно трея pystray создаётся без заголовка — в «Приложениях» Диспетчера задач
    рация из исходников (pythonw) висит безымянной иконкой. Ставим заголовок окна, как только
    pystray его создал (в его потоке). Релиз (CB-Radio.exe) не страдает — тайтл тот же."""
    import ctypes
    import time
    for _ in range(tries):
        hwnd = getattr(_icon, "_hwnd", None)
        if hwnd:
            try:
                ctypes.windll.user32.SetWindowTextW(hwnd, "Канал 15 — рация (CB-Radio)")
            except Exception:
                pass
            return
        time.sleep(0.5)


def _promote(tries=20):
    """Windows 11 hides every NEW tray icon under «^» (2026-11-05: the user and Kirill never saw ours, so they
    could not reach «Выход»). Explorer keeps one entry per program in HKCU\\Control Panel\\NotifyIconSettings;
    IsPromoted=1 puts the icon on the taskbar. We set it only for our own entry and only while the value is
    absent, so if the user later hides the icon himself, his choice stays."""
    import sys
    import time
    import winreg
    exe = os.path.normcase(os.path.abspath(sys.executable))
    frozen = getattr(sys, "frozen", False)
    for _ in range(tries):                    # the entry appears a moment after the icon does
        time.sleep(1.5)
        try:
            root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\NotifyIconSettings")
        except OSError:
            return                            # Windows 10: no such list, icons are managed differently
        with root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                        path = os.path.normcase(os.path.expandvars(winreg.QueryValueEx(k, "ExecutablePath")[0]))
                        if path != exe:
                            continue
                        if not frozen:        # dev: pythonw.exe serves other scripts too -> only our tooltip
                            try:
                                if not str(winreg.QueryValueEx(k, "InitialTooltip")[0]).startswith("Канал 15"):
                                    continue
                            except OSError:
                                continue
                        try:
                            winreg.QueryValueEx(k, "IsPromoted")
                        except OSError:
                            winreg.SetValueEx(k, "IsPromoted", 0, winreg.REG_DWORD, 1)
                        return
                except OSError:
                    continue


def notify(text):
    """A Windows notification from the icon (does not take focus from the game)."""
    if not _icon:
        return
    try:
        _icon.notify(text[:250], "Канал 15")
    except Exception:
        pass


def refresh():
    """Update the icon colour, tooltip and menu texts (call after the state changes; cheap)."""
    if not _icon:
        return
    with _lock:
        try:
            _icon.icon = _image(_icon._k15_base, STATE["st"])
            who = len(STATE["inside"])
            tip = f"Канал 15 — {STATE['status']}" + (f", в зоне: {who}" if who else "") + \
                  (" (тишина)" if STATE["muted"] else "")
            _icon.title = tip[:127]
            _icon.update_menu()
        except Exception:
            pass


def set_state(st, status=None, inside=None):
    changed = False
    if st != STATE["st"] or (status and status != STATE["status"]):
        STATE["st"], STATE["status"] = st, status or STATE["status"]
        changed = True
    if inside is not None and sorted(inside) != STATE["inside"]:
        STATE["inside"] = sorted(inside)
        changed = True
    if changed:
        refresh()


def stop():
    if _icon:
        try:
            _icon.stop()
        except Exception:
            pass
