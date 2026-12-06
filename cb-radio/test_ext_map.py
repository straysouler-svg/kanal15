# -*- coding: utf-8 -*-
"""Сценарный тест этапа 1 расширения географии мега-сборки:
map/cities_ext.json (build_cities_ext.py), world.goal() с региональным фильтром lanes_ext,
world.country_at() по городам мега-сборки, ads.py (cafes_ext.json + city_id-триггер).

Контрольные координаты брифа (SCS Lambert order=1, см. tools/build_cities_ext.py):
Хабаровск (291559, -285874), Тегеран (184207, 41392).

Живые состояния НЕ трогаем: world.STATE / world.HAZ — временные файлы (tempfile),
ads.ADS_DIR — временная копия (живая cb-radio/ads/ не читается и не пишется).

  py -3 -m pyflakes cb-radio/test_ext_map.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_ext_map.py
"""
import json
import math
import random
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ads  # noqa: E402
import world as world_mod  # noqa: E402

KHABAROVSK = (291559.0, -285874.0)     # контроль брифа: off-map, Дальний Восток
TEHRAN = (184207.0, 41392.0)           # контроль брифа: off-map, Ближний Восток
ABSTRACT = (550000.0, -45000.0)        # абстрактная точка вне любых городов (>80 км)
REGIONS = {"eu_ru", "ural_sib", "fareast", "caucasus", "central_asia", "east_asia", "middle_east"}
ANCHORS = ["khabarovsk", "vladivostok", "novosibirsk", "moscow", "astana", "samarkand",
           "tbilisi", "tehran", "amman", "urumqi", "ulaanbaatar"]
LANES = ["berlin", "brno", "magdeburg", "leipzig"]
LANES_EXT = ["khabarovsk", "vladivostok", "ussuriysk", "nakhodka", "birobidzhan",
             "blagoveshchensk", "belogorsk", "komsomolsk", "yakutsk", "chita",
             "novosibirsk", "astana", "moscow",
             "tehran", "tabriz", "isfahan", "mashhad", "baghdad", "erbil",
             "baku", "yerevan", "tbilisi", "amman"]
# «ближневосточный» водитель: свой регион + ДВ-города (доказать, что дальние режет фильтр)
LANES_EXT_ME = ["tehran", "tabriz", "isfahan", "mashhad", "baghdad", "erbil",
                "baku", "yerevan", "tbilisi", "amman", "vladivostok", "khabarovsk"]


def make_world(tmp):
    """World с состоянием во временном каталоге; водители с lanes (Европа) + lanes_ext (мега-сборка)."""
    world_mod.STATE = Path(tmp) / "world_state.json"
    world_mod.HAZ = Path(tmp) / "hazards.json"
    w = world_mod.World({"world": {}},
                        {"stas": {"speed": 21.5, "schedule": "any",
                                  "lanes": list(LANES), "lanes_ext": list(LANES_EXT)},
                         "boroda": {"speed": 21.5, "schedule": "any",
                                    "lanes": list(LANES), "lanes_ext": list(LANES_EXT_ME)},
                         "mihalych": {"speed": 21.5, "schedule": "any",
                                      "lanes": list(LANES), "lanes_ext": list(LANES_EXT)}})
    assert w.ok, "карта map/cities_full.json не загрузилась"
    assert w.ext_cities, "map/cities_ext.json не загрузился (запустить tools/build_cities_ext.py)"
    return w


def put(w, key, x, z):
    """Игрок и водитель — в точке (x, z); цель сброшена (кэш goal_for не мешает)."""
    w.px, w.pz = x, z
    d = w.drivers[key]
    d.x, d.z, d.route = x, z, []
    d.goal, d.goal_for = None, None
    return d


# ---------------------------------------------------------------- 1. cities_ext.json
def test_cities_ext_json():
    """>=200 городов, 0 пересечений с cities_full.json, валидные поля, 11 опорных токенов."""
    ext = json.loads((HERE / "map" / "cities_ext.json").read_text(encoding="utf-8"))
    full = json.loads((HERE / "map" / "cities_full.json").read_text(encoding="utf-8"))
    assert len(ext) >= 200, f"городов мало: {len(ext)}"
    inter = sorted(set(ext) & set(full))
    assert not inter, f"пересечение с cities_full.json: {inter}"
    for t, c in ext.items():
        assert all(k in c for k in ("name", "country", "region", "x", "z", "src")), t
        assert isinstance(c["x"], float) and isinstance(c["z"], float), t
        assert c["src"] in ("koenvh1", "lambert"), t
        assert c["region"] in REGIONS, (t, c["region"])
        assert c["name"] and c["country"], t
    missing = [t for t in ANCHORS if t not in ext]
    assert not missing, f"нет опорных токенов: {missing}"
    # контроль брифа: проекция совпадает с опорными точками (координаты генератора)
    assert math.hypot(ext["khabarovsk"]["x"] - KHABAROVSK[0],
                      ext["khabarovsk"]["z"] - KHABAROVSK[1]) < 1000.0
    assert math.hypot(ext["tehran"]["x"] - TEHRAN[0], ext["tehran"]["z"] - TEHRAN[1]) < 1000.0
    # терпимая загрузка: нет файла / битый json -> {}
    old = world_mod.CITIES_EXT
    try:
        with tempfile.TemporaryDirectory() as tmp:
            world_mod.CITIES_EXT = Path(tmp) / "nope.json"
            assert world_mod.load_cities_ext() == {}
            bad = Path(tmp) / "bad.json"
            bad.write_text("{broken", encoding="utf-8")
            world_mod.CITIES_EXT = bad
            assert world_mod.load_cities_ext() == {}
    finally:
        world_mod.CITIES_EXT = old
    print(f"1) cities_ext.json: {len(ext)} городов, 0 пересечений, поля/опорные/загрузка: OK")


# ---------------------------------------------------------------- 2. goal(): региональный фильтр
def test_goal_khabarovsk():
    """Хабаровск (291559, -285874): цель — только ближайшие ДВ/Вост. Сибирь из lanes_ext
    (<= EXT_LANE_MAX_M), никогда brno (Европа) и никогда tehran/amman (дальние регионы)."""
    random.seed(31)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        d = put(w, "stas", *KHABAROVSK)
        assert w.is_off_map() is True
        ext = w.ext_cities
        expected = {c for c in d.lanes_ext
                    if math.hypot(ext[c][2] - d.x, ext[c][3] - d.z) <= w.EXT_LANE_MAX_M}
        assert expected, "в lanes_ext должны быть города в 150 км от Хабаровска"
        assert {ext[c][4] for c in expected} <= {"fareast", "ural_sib"}, \
            f"региональный пул не ДВ/Вост. Сибирь: {sorted(expected)}"
        for ang in range(0, 360, 30):                    # курс игрока не должен утащить цель из региона
            w.hx, w.hz = math.cos(math.radians(ang)), math.sin(math.radians(ang))
            d.goal, d.goal_for = None, None
            g = w.goal("stas")
            assert g in expected, f"курс {ang}: цель {g} вне региона {sorted(expected)}"
            assert g not in ("brno", "tehran", "amman")
        g1, g2 = w.goal("stas"), w.goal("stas")          # кэш: повтор — тот же ответ
        assert g1 == g2 and d.goal_for == (None, True)
        d.route = ["vladivostok"]                        # конец маршрута в пуле — он и есть цель
        d.goal, d.goal_for = None, None
        assert w.goal("stas") == "vladivostok"
        d.route = [(KHABAROVSK[0] + 30000.0, KHABAROVSK[1])]   # синтетический конец — без исключений
        d.goal, d.goal_for = None, None
        assert w.goal("stas") in expected
        print(f"2а) Хабаровск: цель из {sorted(expected)} (ДВ), кэш/маршрут/синтетика: OK")


def test_goal_tehiran():
    """Тегеран (184207, 41392): цель — только ближайшие БВ/Кавказ из lanes_ext, никогда vladivostok
    (vladivostok есть в lanes_ext водителя — его режет именно региональный фильтр по дистанции)."""
    random.seed(32)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        d = put(w, "boroda", *TEHRAN)
        assert w.is_off_map() is True
        ext = w.ext_cities
        expected = {c for c in d.lanes_ext
                    if math.hypot(ext[c][2] - d.x, ext[c][3] - d.z) <= w.EXT_LANE_MAX_M}
        assert expected and "tehran" in expected
        assert "vladivostok" not in expected and "khabarovsk" not in expected
        assert {ext[c][4] for c in expected} <= {"middle_east", "caucasus"}, \
            f"региональный пул не БВ/Кавказ: {sorted(expected)}"
        for ang in range(0, 360, 45):
            w.hx, w.hz = math.cos(math.radians(ang)), math.sin(math.radians(ang))
            d.goal, d.goal_for = None, None
            g = w.goal("boroda")
            assert g in expected, f"курс {ang}: цель {g} вне региона {sorted(expected)}"
            assert g != "vladivostok"
        print(f"2б) Тегеран: цель из {sorted(expected)} (БВ/Кавказ): OK")


def test_goal_berlin_vanilla():
    """Берлин (ваниль): цель — только европейские lanes, никогда lanes_ext; end в lanes -> он и есть цель."""
    random.seed(33)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        bx, bz = w.roads.xz("berlin")
        d = put(w, "stas", bx, bz)
        assert w.is_off_map() is False
        for ang in range(0, 360, 30):
            w.hx, w.hz = math.cos(math.radians(ang)), math.sin(math.radians(ang))
            d.goal, d.goal_for = None, None
            g = w.goal("stas")
            assert g in d.lanes, f"курс {ang}: ванильная цель {g} не из lanes"
            assert g not in d.lanes_ext
        d.route = ["brno"]                               # конец маршрута в lanes — он и есть цель
        d.goal, d.goal_for = None, None
        assert w.goal("stas") == "brno"
        assert w.goal("stas", has_pool=lambda c: True) == "brno"   # старый вызов/фильтр-всё — то же
        print("2в) Берлин: только европейские lanes, end=brno -> brno: OK")


def test_goal_has_pool_and_company():
    """has_pool, отвергший все lanes_ext, — честный фолбэк на d.lanes; company.cities —
    предпочтение городов сейва игрока; has_pool выбирает внутри lanes_ext."""
    random.seed(34)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        d = put(w, "stas", *KHABAROVSK)
        g = w.goal("stas", has_pool=lambda c: False)     # всё отвергнуто — фолбэк на d.lanes
        assert g in d.lanes, f"фолбэк на d.lanes: {g}"
        d.goal, d.goal_for = None, None
        g = w.goal("stas", has_pool=lambda c: c == "tehran")   # фильтр оставил один дальний город
        assert g == "tehran", g                          # (3 ближайших из оставшихся — он один)
        # company.cities: город сейва игрока в приоритете, даже против курса
        w.company = type("FakeCompany", (), {"cities": {"vladivostok"}})()
        d.goal, d.goal_for = None, None
        w.hx, w.hz = -1.0, 0.0                           # курс ПРОЧЬ от Владивостока
        assert w.goal("stas") == "vladivostok"
        w.company = type("FakeCompany", (), {"cities": {"berlin"}})()   # owned вне lanes_ext — нет вето
        d.goal, d.goal_for = None, None
        ext = w.ext_cities
        expected = {c for c in d.lanes_ext
                    if math.hypot(ext[c][2] - d.x, ext[c][3] - d.z) <= w.EXT_LANE_MAX_M}
        assert w.goal("stas") in expected
        print("2г) has_pool -> фолбэк на d.lanes / выбор tehran; company.cities -> vladivostok: OK")


# ---------------------------------------------------------------- 3. country_at()
def test_country_at():
    """Москва/Краснодар/Хабаровск -> russia, Тегеран -> iran, Берлин -> germany, абстракт -> ""."""
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        w.px, w.pz = KHABAROVSK                          # explicit-вызовы требуют живой позиции игрока
        ext = w.ext_cities
        assert w.country_at(ext["moscow"][2], ext["moscow"][3]) == "russia"
        assert w.country_at(ext["krasnodar"][2], ext["krasnodar"][3]) == "russia"
        assert w.country_at(*KHABAROVSK) == "russia"
        assert w.country_at() == "russia"                # по позиции игрока (Хабаровск)
        assert w.country_at(*TEHRAN) == "iran"
        bx, bz = w.roads.xz("berlin")
        assert w.country_at(bx, bz) == "germany"
        assert w.country_at(*ABSTRACT) == "", "абстрактная точка — честная пустая страна"
        print("3) country_at: russia/iran/germany + абстрактная точка '': OK")


# ---------------------------------------------------------------- 4. ads.py: cafes_ext + city_id
T0 = 1_000_000.0


def make_ads_dir(tmp):
    """Временный ADS_DIR: cafes.json + cafes_ext.json; ogg только у «озвученных» (1, 201, 203)."""
    d = Path(tmp) / "ads"
    d.mkdir()
    (d / "cafes.json").write_text(json.dumps({"radius_m": 25000, "cafes": [
        {"n": 1, "x": 0.0, "z": 0.0, "ru": "Берлин", "head": "h1", "city": "berlin"},
        {"n": 2, "x": 100000.0, "z": 0.0, "ru": "Кёльн", "head": "h2"}]}, ensure_ascii=False),
        encoding="utf-8")
    (d / "cafes_ext.json").write_text(json.dumps({"cafes": [
        {"n": 201, "x": KHABAROVSK[0], "z": KHABAROVSK[1],
         "ru": "Хабаровск", "head": "h201", "city": "khabarovsk"},
        {"n": 202, "x": 322999.0, "z": -275198.0,
         "ru": "Владивосток", "head": "h202", "city": "vladivostok"},
        {"n": 203, "x": KHABAROVSK[0] + 50000.0, "z": KHABAROVSK[1] - 100000.0,
         "ru": "Хабаровск-Север", "head": "h203", "city": "khabarovsk"},
        {"n": 1, "x": 5.0, "z": 5.0, "ru": "ДУБЛЬ", "head": "dup"}]}, ensure_ascii=False),
        encoding="utf-8")
    for n in (1, 201, 203):                              # 002 и 202 — НЕ озвучены (нет .ogg)
        (d / f"{n:03d}.ogg").write_bytes(b"OggS")
    return d


def ads_boot():
    """Чистый вентиль на текущем ads.ADS_DIR; -> список сыгранных файлов."""
    with ads._lock:
        ads._state["_inited"] = False
        ads._state["disabled"] = False
    ads.reset()
    played = []
    ads.init({}, play_fn=lambda path: played.append(path.name) or 5.0)
    return played


def test_ads_ext():
    random.seed(35)
    old_dir = ads.ADS_DIR
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ads.ADS_DIR = make_ads_dir(tmp)
            far = (KHABAROVSK[0] + 200000.0, KHABAROVSK[1])   # сдвиг на 200 км от координат кафе

            played = ads_boot()                          # загрузка cafes_ext рядом с cafes.json
            ns = sorted(c["n"] for c in ads._state["cafes"])
            assert ns == [1, 2, 201, 202, 203], ns
            c1 = next(c for c in ads._state["cafes"] if c["n"] == 1)
            assert c1["ru"] == "Берлин", "дубль n=1 из cafes_ext не должен перезаписывать"

            ads.tick(T0, 3000.0, 0.0, 20.0, True, False)  # старая сигнатура (без city_id) — как раньше
            assert played == ["001.ogg"], played

            played = ads_boot()                          # неозвученные пропускаются (нет .ogg)
            ads.tick(T0, 103000.0, 0.0, 20.0, True, False, city_id=None)   # рядом с кафе 2 (без ogg)
            ads.tick(T0 + 60, 322999.0, -275198.0, 20.0, True, False)      # рядом с кафе 202 (без ogg)
            assert played == [], played
            assert not any(e.startswith("ЭФИР:2") for e in ads.events()), ads.events()

            played = ads_boot()                          # city_id: кафе города заказа вне радиуса
            ads.tick(T0, far[0], far[1], 20.0, True, False, city_id=" Khabarovsk ")
            assert played == ["201.ogg"], played         # 200 км от координат — а триггер сработал

            played = ads_boot()                          # city_id НЕ воскрешает неозвученные
            ads.tick(T0, far[0], far[1], 20.0, True, False, city_id="vladivostok")
            assert played == [], played

            played = ads_boot()                          # MAX_PER_HOUR: 4 звучания за час — тишина
            with ads._lock:                              # 04.12: лимит 2 -> 4 (разбор стрима #23)
                ads._state["play_log"] = [T0 - 400.0, T0 - 300.0, T0 - 200.0, T0 - 100.0]
            ads.tick(T0, far[0], far[1], 20.0, True, False, city_id="khabarovsk")
            assert played == [], played
            assert "suppressed:201" in ads.events(), ads.events()

            played = ads_boot()                          # air_busy: очередь 1, потом доигрыш
            ads.tick(T0, far[0], far[1], 20.0, True, True, city_id="khabarovsk")
            assert played == [] and "queued:201" in ads.events(), (played, ads.events())
            ads.tick(T0 + 30, far[0], far[1], 20.0, True, False, city_id="khabarovsk")
            assert played == ["201.ogg"] and "dequeued:201" in ads.events(), (played, ads.events())

            played = ads_boot()                          # trigger_now: city_id важнее близости
            assert ads.trigger_now(T0, 0.0, 0.0, False, city_id="khabarovsk") is True
            assert played == ["201.ogg"], played
            played = ads_boot()                          # trigger_now без city_id — ближайшее (старая сигнатура)
            assert ads.trigger_now(T0, 0.0, 0.0, False) is True
            assert played == ["001.ogg"], played
            played = ads_boot()                          # trigger_now: неозвученный city_id — фолбэк на ближайшее
            assert ads.trigger_now(T0, 0.0, 0.0, False, city_id="vladivostok") is True
            assert played == ["001.ogg"], played
        print("4) ads: cafes_ext/дубли, неозвученные, city_id (+200 км), лимит, air_busy, trigger_now: OK")
    finally:
        ads.ADS_DIR = old_dir
        with ads._lock:
            ads._state["_inited"] = False


def main():
    tests = [test_cities_ext_json, test_goal_khabarovsk, test_goal_tehiran,
             test_goal_berlin_vanilla, test_goal_has_pool_and_company, test_country_at,
             test_ads_ext]
    for t in tests:
        t()
    print(f"\nВСЕ {len(tests)} ПРОВЕРОК ПРОШЛИ")


if __name__ == "__main__":
    main()
