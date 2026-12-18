# -*- coding: utf-8 -*-
"""Местная реклама в эфире «Канала 15» (25.11, пилот ads_pilot — по умолчанию ВЫКЛ).

Правила вентиля — ОДИН В ОДИН из build/ads150/sim_ads.py (спека одобрена Испытателем,
build/ads_check/report.md): зона кафе radius_m, цена = близость × свежесть,
порог PRICE_MIN, лимит MAX_PER_HOUR/час, каденс CADENCE_S, мин. пауза MIN_GAP_S,
анти-повтор «выход из зоны + FRESH_OLD_AGE_S», городской мьют CITY_MUTE_M,
на стоянке (скорость ~0) молчит (PARKED_ADS=False). Стенд гоняет ЭТОТ код.

Политика конфликтов (D2, утверждена Штурманом): живой диалог всегда выше — созревшая
реклама встаёт в очередь длиной 1 (очередь занята — отбрасывается); на рекламу актёры
НЕ реагируют: играем напрямую через sounddevice, мимо колоды и дружбы; звук конвоя не трогаем.
Строка рекламы при этом дублируется в оверлей (overlay.ad, kind 'ad': в layout=cinema — щит,
иначе обычная строка «Реклама: …»).
Тангента пользователя глушит эфир выше этого модуля (air_busy к ней относится).

Интеграция (cb_radio.py): ads.init(...) при первом тике; ads.tick(now, px, pz, speed,
driving, air_busy) из главного цикла под флагом ads_pilot. Всё в try/except — реклама
никогда не роняет эфир.
"""
import json
import random
import sys
import threading
from collections import deque
from pathlib import Path

# 28.11 (баг 1.42: реклама молчала в релизных exe): в frozen-раскладке код лежит в app/*.py
# (лаунчер runpy), а ads/ кладётся РЯДОМ С EXE (build_exe.py) — __file__-путь вёл в app/ads.
# Тот же приём, что ROOT в cb_radio.py: в frozen якоримся на sys.executable.
ADS_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent) / "ads"

# --- константы спеки sim_ads.py (время — НАСТОЯЩИЕ секунды; в симе были минуты) ---
# 04.12 (разбор стрима #23): реклама звучала слишком редко — каденс 25-45 -> 12-22 мин,
# лимит 2 -> 4/час, мин. пауза 20 -> 10 мин
RADIUS_M = 25000.0
CROSS_COUNTRY_MAX_M = 6000.0
CITY_MUTE_M = 2000.0
CADENCE_S = (12.0 * 60, 22.0 * 60)
MAX_PER_HOUR = 4
MIN_GAP_S = 10.0 * 60
PRICE_MIN = 0.3
FRESH_NEVER, FRESH_OLD, FRESH_NEW = 1.0, 0.6, 0.15
FRESH_OLD_AGE_S = 2.0 * 3600
PARKED_ADS = False          # на стоянке реклама молчит
PARK_SPEED_M_S = 1.0        # ниже этой скорости — «припаркован»
QUEUE_LEN = 1               # D2: очередь на эфир, пока идёт живой диалог

_lock = threading.RLock()
_state = {"cafes": None, "cities": None, "radius": RADIUS_M, "play_fn": None,
          "played_at": {},        # n -> monotonic последнего звучания
          "inside": set(),        # кафе, в чьей зоне мы сейчас (анти-повтор «выход + 2 ч»)
          "play_log": [],         # monotonic звучаний за последний час
          "next_allowed": 0.0,
          "queued": None,         # D2: одна ждущая реклама (n кафе)
          "_play_gen": 0,         # 16.12 (ревью gpt-6.3-astra): поколение воспроизведения — таймер
                                  # окончания гасит _playing только своего поколения (stop()/новый
                                  # эфир инкрементируют: опоздавший таймер старой рекламы не мешает)
          "_playing": False,      # 27.11: играет напрямую через sd.play (мимо PLAYER) — пауза обрывает;
                                  # 28.11: сбрасывается по таймеру длительности, когда реклама доиграла сама
          "events": deque(maxlen=200), "_inited": False, "disabled": False}
          # 29.11 (аудит B.7): журнал событий ограничен — при 20 Гц тиков в зоне кафе копились ~72k записей/час


def log(msg):
    m = _radio_mod()          # 28.11 вечер: НЕ import cb_radio — он дал бы второй инстанс (см. _radio_mod)
    fn = getattr(m, "log", None) if m is not None else None
    if fn is None:
        print(f"ads: {msg}")
        return
    try:
        fn(f"ads: {msg}")
    except Exception:
        print(f"ads: {msg}")


def _radio_mod():
    """Модуль ЗАПУЩЕННОЙ рации. В сборке CB-Radio.exe и при `python cb_radio.py` основной
    модуль — __main__; `import cb_radio` внутри ads вернул бы ВТОРОЙ инстанс: его PLAYER
    создан на уровне модуля (звук рекламы со стрима #19 шёл через чужой плеер, cfg=None —
    дефолтная громкость/устройство), a OVERLAY у второго инстанса всегда None — поэтому
    щит рекламы и не появлялся (журнал subs/*.jsonl за 28.11 без ни одной kind 'ad')."""
    import sys
    return sys.modules.get("cb_radio") or sys.modules.get("__main__")


def _event(tag):
    with _lock:
        _state["events"].append(tag)


def events():
    with _lock:
        return list(_state["events"])


def stop():
    """27.11 (стрим #18, 12:14): реклама играет напрямую через sounddevice, мимо PLAYER, поэтому
    гашение эфира на паузе её не доставало. Обрываем сами — как PLAYER.file «прервано (пауза)».
    Вентиль (пороги/каденс) не трогаем — старт по-прежнему только по driving из cb_radio."""
    with _lock:
        playing = _state["_playing"]
        _state["_playing"] = False
        _state["_play_gen"] += 1   # 16.12 (ревью gpt-6.3-astra): висящий таймер окончания — чужого
                                   # поколения: следующей рекламе он _playing уже не сбросит
    if not playing:
        return
    try:
        import sounddevice as sd
        sd.stop()                     # в момент перехода в паузу PLAYER молчит — обрываем только рекламу
        log("реклама прервана (пауза/меню)")
    except Exception:
        pass
    try:                    # 28.11: щит в оверлее гаснет ВМЕСТЕ со звуком (естественный конец — не трогаем)
        ov = getattr(_radio_mod(), "OVERLAY", None)
        if ov is not None:
            ov.ad_stop()
    except Exception:
        pass


def reset():
    """Для стенда: чистое состояние вентиля."""
    with _lock:
        _state["played_at"] = {}
        _state["inside"] = set()
        _state["play_log"] = []
        _state["events"] = deque(maxlen=200)     # 29.11 (аудит B.7): ограниченный журнал (как в _state выше)
        _state["next_allowed"], _state["queued"] = 0.0, None
        _state["_playing"] = False
        _state["_play_gen"] = 0     # 16.12 (ревью gpt-6.3-astra): и счётчик поколения (висящие
                                    # таймеры прошлых эфиров своё _playing не тронут)


def is_playing():
    """16.12 (стрим #27): реклама звучит прямо сейчас (sd.play мимо PLAYER) — фоновым очередям
    главного цикла (голосовые бухгалтерии) подождать следующей итерации, не перебивая рекламу."""
    with _lock:
        return bool(_state["_playing"])


def init(cities, play_fn=None):
    """cities — world.cities ({tok: (name, country, x, z)} или dict с x/z)."""
    with _lock:
        if _state["_inited"]:
            return
        data = json.loads((ADS_DIR / "cafes.json").read_text(encoding="utf-8"))
        _state["cafes"] = data["cafes"]
        ext_f = ADS_DIR / "cafes_ext.json"      # 03.12 (мега-сборка): кафе модовых карт, city_id-триггер
        if ext_f.exists():
            try:
                ext_data = json.loads(ext_f.read_text(encoding="utf-8"))
                have = {c["n"] for c in _state["cafes"]}
                for c in ext_data.get("cafes") or []:
                    if c["n"] not in have:      # только новые n — без дублей
                        _state["cafes"].append(c)
                        have.add(c["n"])
            except (OSError, ValueError, KeyError) as e:
                log(f"cafes_ext.json пропущен ({e!r})")
        _state["radius"] = float(data.get("radius_m", RADIUS_M))
        _state["cities"] = cities or {}
        _state["play_fn"] = play_fn or _default_play
        _state["_inited"] = True


def _default_play(path):
    """Реклама мимо колоды: звук напрямую, без дружбы/оверлея/конвоя (D2)."""
    import sounddevice as sd
    import soundfile as sf
    m = _radio_mod()          # 28.11 вечер: НЕ import cb_radio — второй инстанс (чужой PLAYER, см. _radio_mod)
    player = getattr(m, "PLAYER", None)
    if player is None:
        log("плейбек пропущен — PLAYER рации недоступен")
        return 0.0
    vol = 0.0 if getattr(m, "TRAY_STATE", {}).get("muted") else float((player.cfg or {}).get("volume", 0.8))
    x, sr = sf.read(path, dtype="float32")
    dev = (player.cfg or {}).get("device")
    try:
        sd.play(x * vol, sr, device=dev)
    except Exception:
        if dev is None:
            raise
        # 29.11 (аудит A.8): явное устройство отвалилось — один fallback на устройство по умолчанию
        log(f"устройство {dev!r} не играет — fallback на устройство по умолчанию")
        sd.play(x * vol, sr, device=None)
    sec = len(x) / sr
    if sec > 0:
        _arm_finished(sec)
    return sec                # 28.11: длительность — в overlay (kind 'ad' живёт ровно столько)


def _arm_finished(sec):
    """28.11: sd.play без callback не сообщает о конце — снимаем _playing по таймеру длительности
    (+0.5 с запаса), чтобы естественное окончание не выглядело как «прервано» в stop().
    Семантика stop() не меняется: обрыв на паузе по-прежнему режет звук через sd.stop().
    16.12 (ревью gpt-6.3-astra): таймер привязан к поколению — старт нового воспроизведения
    инкрементирует _play_gen, поэтому опоздавший таймер ПРОШЛОЙ рекламы (после stop() или нового
    эфира) _playing уже у новой не сбросит."""
    with _lock:
        _state["_play_gen"] += 1
        gen = _state["_play_gen"]

    def done():
        with _lock:
            if _state["_play_gen"] == gen:
                _state["_playing"] = False
    t = threading.Timer(max(0.0, sec) + 0.5, done)
    t.daemon = True
    t.start()


def _city_coords():
    out = []
    for c in (_state["cities"] or {}).values():
        try:
            out.append((float(c["x"]), float(c["z"])))
        except (TypeError, KeyError, IndexError):
            out.append((float(c[2]), float(c[3])))     # кортеж (name, country, x, z)
    return out


def tick(now, px, pz, speed_m_s, driving, air_busy, city_id=None, country_lang=None):
    """Один тик вентиля (зовётся из главного цикла). -> None; эффект — события/проигрыш.
    Правила — зеркало run() из sim_ads.py: тот же порядок проверок и формулы.
    03.12 (мега-сборка): city_id — id города назначения заказа (телеметрия): озвученное кафе
    этого города попадает в кандидаты даже вне радиуса (модовые карты, сетка координат иная)."""
    with _lock:
        if _state["disabled"] or not _state["_inited"]:
            return
        st = _state
        # стоянка: реклама выключена правилом PARKED_ADS (в симе — тоже самое)
        if not driving or (not PARKED_ADS and speed_m_s < PARK_SPEED_M_S):
            st["inside"] = set()
            return
        cities = _city_coords()
        if cities:
            in_city = min(((cx - px) ** 2 + (cz - pz) ** 2) ** 0.5 for cx, cz in cities) <= CITY_MUTE_M
        else:
            in_city = False
        clang = str(country_lang or "").strip().lower()
        cand, now_inside = [], set()
        for c in st["cafes"]:
            if not (ADS_DIR / f"{c['n']:03d}.ogg").exists():
                continue                         # неозвученные не перебивают озвученные
            dc = ((c["x"] - px) ** 2 + (c["z"] - pz) ** 2) ** 0.5
            if dc <= st["radius"]:
                cafe_lang = str(c.get("lang") or "").strip().lower()
                if clang and cafe_lang and cafe_lang != clang and dc > CROSS_COUNTRY_MAX_M:
                    continue
                now_inside.add(c["n"])
                prox = 1.0 - 0.5 * (dc / st["radius"])
                last = st["played_at"].get(c["n"])
                if last is None:
                    fresh = FRESH_NEVER
                elif c["n"] not in st["inside"] and now - last > FRESH_OLD_AGE_S:
                    fresh = FRESH_OLD                      # вышли из зоны и 2 ч прошло
                else:
                    fresh = FRESH_NEW
                cand.append((prox * fresh, c["n"], c["ru"], dc))
        cid = str(city_id or "").strip().lower()
        if cid:                                  # второй триггер: кафе города назначения заказа
            in_cand = {n for _, n, _, _ in cand}
            for c in st["cafes"]:
                if c["n"] in in_cand or str(c.get("city") or "").strip().lower() != cid:
                    continue
                if not (ADS_DIR / f"{c['n']:03d}.ogg").exists():
                    continue                     # неозвученные не перебивают озвученные
                dc = st["radius"] * 0.4
                prox = 0.8
                now_inside.add(c["n"])
                last = st["played_at"].get(c["n"])
                if last is None:
                    fresh = FRESH_NEVER
                elif c["n"] not in st["inside"] and now - last > FRESH_OLD_AGE_S:
                    fresh = FRESH_OLD
                else:
                    fresh = FRESH_NEW
                cand.append((prox * fresh, c["n"], c["ru"], dc))
        st["inside"] = now_inside
        if in_city or not cand:
            return
        cand.sort(key=lambda t: t[0], reverse=True)
        price, n, ru, dc = cand[0]
        if price < PRICE_MIN:
            _event(f"тишина:{n}")
            return
        # D2: живой диалог выше — очередь длиной 1 (занята — отбрасывается)
        if air_busy:
            if st["queued"] is None:
                st["queued"] = (n, ru, dc)
                _event(f"queued:{n}")
            else:
                _event(f"dropped:{n}")
            return
        if st["queued"] is not None:                       # эфир освободился — играем ждущую
            n, ru, dc = st["queued"]
            st["queued"] = None
            _event(f"dequeued:{n}")
        log_hour = [t for t in st["play_log"] if now - t <= 3600.0]
        if now < st["next_allowed"] or len(log_hour) >= MAX_PER_HOUR:
            _event(f"suppressed:{n}")
            return
        path = ADS_DIR / f"{n:03d}.ogg"
        if not path.exists():
            _event(f"missing:{n}")
            return
        try:
            res = st["play_fn"](path)
            dur = res if isinstance(res, (int, float)) else None
        except Exception as e:
            # 29.11 (аудит B.7): разовый сбой sd.play больше НЕ выключает модуль навсегда (disabled=True
            # до перезапуска) — пропускаем ход с паузой, следующая попытка через минуту
            st["next_allowed"] = now + 60.0
            log(f"сбой воспроизведения ({e!r}) — повтор через минуту")
            return
        st["play_log"] = log_hour + [now]
        st["played_at"][n] = now
        st["next_allowed"] = now + max(MIN_GAP_S, random.uniform(*CADENCE_S))
        _event(f"ЭФИР:{n}")
        log(f"эфир: местная реклама ({ru}, {dc / 1000:.1f} км, в зоне {len(cand)})")
        if dur and dur > 0:
            # 29.11 (аудит B.7): _playing и щит — только при реальном звуке; при player None (dur 0.0)
            # раньше вставали _playing=True без таймера сброса и щит на 0.0 с
            st["_playing"] = True
            try:                    # 28.11: строка рекламы в оверлей (kind 'ad') — раньше шла мимо (см. докстринг).
                # Текст на щите — РУССКИЙ ПЕРЕВОД ролика (поле rus из cafes.json, мерж ads_150.json):
                # ролик звучит на языке страны, зритель читает перевод. Нет rus — fallback на head.
                ov = getattr(_radio_mod(), "OVERLAY", None)
                if ov is not None:
                    cafe = next((c for c in st["cafes"] if c["n"] == n), None) or {}
                    ov.ad(cafe.get("rus") or cafe.get("head") or ru, dur)
            except Exception:
                pass


def trigger_now(now, px, pz, air_busy, city_id=None):
    """02.12 (stream_chat_reply_pilot): «!реклама» из чата — внеочередной эфир кафе по запросу
    зрителя. Вентиль каденса/лимитов (tick) НЕ трогаем: анти-спам — кулдауны ChatRouter
    (ad_cool_s) снаружи и занятость эфира здесь. Выбор: ближайшее кафе с приоритетом тех,
    что не играли последние 1800 с; без координат — случайное с тем же приоритетом.
    03.12 (мега-сборка): city_id (город заказа) — озвученные кафе этого города в приоритете.
    -> bool (реклама пошла в эфир)."""
    with _lock:
        if _state["disabled"] or not _state["_inited"] or air_busy or _state["_playing"]:
            return False
        st = _state
        cafes = [c for c in (st["cafes"] or []) if (ADS_DIR / f"{c['n']:03d}.ogg").exists()]
        if not cafes:
            return False

        cid = str(city_id or "").strip().lower()

        def matched(c):
            return bool(cid) and str(c.get("city") or "").strip().lower() == cid

        def fresh_key(c):
            last = st["played_at"].get(c["n"])
            return 1 if (last is not None and now - last < 1800.0) else 0

        if px is not None and pz is not None:
            cafe = min(cafes, key=lambda c: (0 if matched(c) else 1, fresh_key(c),
                                             ((c["x"] - px) ** 2 + (c["z"] - pz) ** 2) ** 0.5))
        else:
            cafe = min(cafes, key=lambda c: (0 if matched(c) else 1, fresh_key(c), random.random()))
        n, ru = cafe["n"], cafe["ru"]
        path = ADS_DIR / f"{n:03d}.ogg"
        try:
            res = st["play_fn"](path)
            dur = res if isinstance(res, (int, float)) else None
        except Exception as e:
            log(f"сбой воспроизведения по запросу чата ({e!r})")
            return False
        st["played_at"][n] = now
        _event(f"CHAT_AD:{n}")
        log(f"эфир по запросу чата ({ru})")
        if dur and dur > 0:
            st["_playing"] = True
            try:                    # щит с русским переводом — как в tick() (28.11)
                ov = getattr(_radio_mod(), "OVERLAY", None)
                if ov is not None:
                    ov.ad(cafe.get("rus") or cafe.get("head") or ru, dur)
            except Exception:
                pass
        return True
