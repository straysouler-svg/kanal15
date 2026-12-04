# -*- coding: utf-8 -*-
"""Сценарный тест off-map режима «живой трассы» (world.py) для модовых карт
(Хабаровск / Большая сборка / RusMap и др.): встречные и попутчики вне 397 городов
базовой карты, извилистая трасса, край карты (выезд из Санкт-Петербурга на восток),
summon, знания (камера/пост), save/_load, roadlife, экстремальные широты + регрессия
ванильной Европы (Берлин).

Живые состояния НЕ трогаем: world.STATE и world.HAZ подменяются временными файлами
(tempfile) ДО создания World; roadlife — state_path в temp.

  py -3 -m pyflakes cb-radio/world.py cb-radio/test_world_offmap.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_world_offmap.py
"""
import json
import math
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

# 17.11 (Испытатель): детерминизм — итерация по set в world.update зависит от PYTHONHASHSEED
# (та же цель, что в tools/sim_drive.py). Через subprocess, а не os.execv: на Windows execv
# не ждёт дочерний процесс и теряет вывод/код возврата при запуске из pipes.
if os.environ.get("PYTHONHASHSEED") != "0":
    _env = dict(os.environ, PYTHONHASHSEED="0")
    sys.exit(subprocess.call([sys.executable, "-X", "utf8", str(Path(__file__).resolve())], env=_env))

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import roadlife  # noqa: E402
import world as world_mod  # noqa: E402

KHABAROVSK = (550000.0, -45000.0)      # модовая карта: ближайший город базы ~483 км
SPB_EAST = (56000.0, -51000.0)         # выезд из Санкт-Петербурга на восток (край базовой карты)
GAME_MIN0 = 600.0                      # 10:00 игрового — день
GAME_SPEED = 17.5                      # игровое время / реальное (масштаб телеметрии ~17-19)
PLAYER_SPEED = 22.0                    # м/с (~80 км/ч)

# весь состав roadlife.MATRIX — иначе парам в roadlife не хватит водителей (w.drivers[a] напрямую)
DRIVERS = ["mihalych", "stas", "yanek", "lastochka", "boroda", "soroka", "student",
           "professor", "petrovna", "ten", "vitek", "sova", "ment", "kardan", "lisa",
           "rustam", "bahti", "vera"]
LANES = ["berlin", "magdeburg", "leipzig", "dresden", "szczecin", "rostock"]


def make_world(tmp, **world_cfg):
    """World с состоянием во временном каталоге (живые world_state.json / hazards.json не трогаем)."""
    world_mod.STATE = Path(tmp) / "world_state.json"
    world_mod.HAZ = Path(tmp) / "hazards.json"
    w = world_mod.World({"world": world_cfg},
                        {k: {"speed": 21.5, "schedule": "any", "lanes": list(LANES)} for k in DRIVERS})
    assert w.ok, "карта map/cities_full.json не загрузилась"
    return w


class Player:
    """Бот-игрок: движение с заданным курсом (для дуги курс крутит сам тест)."""

    def __init__(self, x, z, hx=1.0, hz=0.0):
        self.x, self.z, self.hx, self.hz = x, z, hx, hz

    def step(self, dt=1.0):
        self.x += self.hx * PLAYER_SPEED * dt
        self.z += self.hz * PLAYER_SPEED * dt


def tick(w, pl, gm):
    """Один тик мира (1 виртуальная секунда). -> (ev, game_min)."""
    pl.step()
    gm += GAME_SPEED / 60.0
    return w.update(pl.x, pl.z, 1.0, gm), gm


def force_meeting(w, pl, gm, tries=10):
    """Тишина в эфире -> ближайший тик со schedule_meeting (pspeed разгоняется пару тиков)."""
    w.quiet = w.quiet_s + 1.0
    for _ in range(tries):
        ev, gm = tick(w, pl, gm)
        if ev:
            return ev, gm
    return None, gm


# ---------------------------------------------------------------- 1. Хабаровск: встречи идут
def test_khabarovsk_meetings():
    """Рейс в Хабаровске (x=550000, z=-45000): off-map, страна/место честно пустые; за 45 мин
    симуляции — встречные (>=3 разных актёров, вход в зону и выход с кулдауном) и попутчики."""
    random.seed(1501)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)       # только встречные — детерминированно
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        assert w.is_off_map() is True
        assert w.country_at() == ""
        kinds, seen, left_n = set(), set(), 0
        for _ in range(2700):                            # 45 мин симуляции (бриф: 30+)
            ev, gm = tick(w, pl, gm)
            if ev:
                kinds.add(ev[1])
                assert ev[2] is None, "off-map встреча не должна называть город базовой карты"
            for k in w.entered:
                seen.add(k)
                assert w.place_of(k) is None, "место off-map актёра не выдумываем"
            for k in w.left:
                left_n += 1
                assert w.drivers[k].cooldown > 0, "вышедший из зоны — с кулдауном"
        assert "встречный" in kinds, kinds
        assert len(seen) >= 3, f"за 45 мин в зоне побывали только {sorted(seen)}"
        assert left_n >= 1
        print(f"1а) Хабаровск: встречные — {len(seen)} актёров в зоне, выходы с кулдауном: OK")

        w2 = make_world(tmp, companion_chance=1.0)      # только попутчики
        pl2 = Player(*KHABAROVSK)
        gm2 = GAME_MIN0
        w2.update(pl2.x, pl2.z, 1.0, gm2)
        kinds2, seen2 = set(), set()
        for _ in range(900):
            ev, gm2 = tick(w2, pl2, gm2)
            if ev:
                kinds2.add(ev[1])
            seen2.update(w2.entered)
        assert "попутный" in kinds2, kinds2
        assert seen2, "попутчик не вошёл в зону"
        print(f"1б) Хабаровск: попутчики — {sorted(seen2)} в зоне: OK")


# ---------------------------------------------------------------- 2. извилистая трасса
def test_curvy_offmap_oncoming():
    """Извилистая трасса вне карты (дуга, курс поворачивает суммарно на ~30°):
    встречный всё равно попадает в world.inside."""
    random.seed(1502)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        for _ in range(20):                              # разгон pspeed по прямой
            _, gm = tick(w, pl, gm)
        omega = math.radians(30.0) / 180.0               # дуга: 30° за 180 с
        ang = 0.0
        for _ in range(60):                              # 60 с по дуге до спавна (курс уже ~10°)
            ang += omega
            pl.hx, pl.hz = math.cos(ang), math.sin(ang)
            _, gm = tick(w, pl, gm)
        w.quiet = w.quiet_s + 1.0                        # спавн на следующем тике
        target, entered = None, False
        for _ in range(540):
            ang += omega
            pl.hx, pl.hz = math.cos(ang), math.sin(ang)
            ev, gm = tick(w, pl, gm)
            if ev and target is None:
                target = ev[0]
                w.quiet_s = w.meet_every_s = 1e9         # дальше не спавним — следим за ним
            if target and target in w.inside:
                entered = True
                break
        assert target is not None, "встречный не заспавнился на извилистой трассе"
        assert entered, "встречный не вошёл в зону на дуге ~30°"
        print("2) извилистая трасса (~30°): встречный в зоне: OK")


# ---------------------------------------------------------------- 3. край карты: СПб -> восток
def test_spb_east_no_dead_zone():
    """Выезд из Санкт-Петербурга на восток (x=56000, z=-51000, курс (+1, 0)): за Лугой
    _off_map_ahead() включается и встречи идут без мёртвой зоны."""
    random.seed(1503)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        pl = Player(*SPB_EAST)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        assert w.is_off_map() is False, "старт у Нарвы/Луги — ещё базовая карта"
        offmap_seen, ev_seen = False, None
        for _ in range(2400):                            # 40 мин ~ 53 км на восток
            ev, gm = tick(w, pl, gm)
            if w._off_map_ahead():
                offmap_seen = True
            if ev:
                ev_seen = ev
                break
        assert offmap_seen, "_off_map_ahead() не включился за Лугой"
        assert ev_seen is not None, "мёртвая зона: встречи на выезде из СПб не включились"
        assert ev_seen[2] is None, "встреча на краю карты — без города базовой карты"
        print(f"3) СПб -> восток: «{ev_seen[1]}» на x={w.px:.0f} без мёртвой зоны: OK")


# ---------------------------------------------------------------- 4. summon вне карты
def test_summon_offmap():
    """summon() в Хабаровске: синтетический попутный маршрут — водитель остаётся рядом
    и едет по курсу игрока, а не через всю Европу к ближайшему городу базовой карты."""
    random.seed(1504)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp)
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        for _ in range(5):
            _, gm = tick(w, pl, gm)
        key = w.summon()
        assert key is not None
        d = w.drivers[key]
        assert d.companion and any(isinstance(t, tuple) for t in d.route), d.route
        assert math.hypot(d.x - w.px, d.z - w.pz) < 3000, "summon — 2 км позади, не в Европе"
        assert w.place_of(key) is None
        x0, z0 = d.x, d.z
        for _ in range(300):                             # 5 мин езды
            _, gm = tick(w, pl, gm)
        dist = math.hypot(d.x - w.px, d.z - w.pz)
        assert dist < 30000, f"водитель уехал на {dist / 1000:.0f} км (в Европу было бы ~4800 км)"
        fwd = (d.x - x0) * w.hx + (d.z - z0) * w.hz
        assert fwd > 1000, "движется вперёд по курсу игрока, а не к городам базовой карты"
        print(f"4) summon в Хабаровске: {key} в {dist / 1000:.1f} км, движется по курсу: OK")


# ---------------------------------------------------------------- 5. знания/цель вне карты
def test_offmap_knowledge_and_goal():
    """goal/remaining_km/heading/knowledge в Хабаровске: камера (add_fine) и пост (add_tip)
    впереди игрока за встречным — честные camera/police/clear, без исключений."""
    random.seed(1505)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        ev, gm = force_meeting(w, pl, gm)
        assert ev is not None and ev[1] == "встречный"
        key = ev[0]
        d = w.drivers[key]
        dhx, dhz = w.heading(d)
        assert dhx * w.hx + dhz * w.hz < -0.9, "встречный едет навстречу"
        rem = w.remaining_km(key)
        assert rem is not None and rem > 30, rem
        g = w.goal(key)
        assert g in d.lanes, f"цель {g} — из своих направлений"
        # камера ДАЛЬШЕ встречного (он её уже проехал) — честный «camera»
        w.add_fine("camera_speeding", w.px + w.hx * 12000.0, w.pz + w.hz * 12000.0)
        assert (Path(tmp) / "hazards.json").exists(), "народная карта пишется во временный файл"
        assert w.knowledge(key) == "camera"
        # пост от игрока впереди (тоже за спиной встречного) — «police»
        w.hazards = [h for h in w.hazards if h["kind"] != "camera"]
        assert w.add_tip(13000.0) is not None
        assert w.knowledge(key) == "police"
        # чисто
        w.hazards = []
        assert w.knowledge(key) == "clear"
        print("5) знания off-map: camera/police/clear + goal/remaining_km/heading: OK")


# ---------------------------------------------------------------- 6. save/_load
def test_save_load_offmap():
    """save()/_load(): активный синтетический маршрут не персистится (route -> []),
    «битый» route из списков — терпимая загрузка без TypeError, валидный — грузится."""
    random.seed(1506)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        ev, gm = force_meeting(w, pl, gm)
        assert ev is not None
        key = ev[0]
        assert any(isinstance(t, tuple) for t in w.drivers[key].route)
        w.save()
        st_path = Path(tmp) / "world_state.json"
        st = json.loads(st_path.read_text(encoding="utf-8"))
        assert st[key]["route"] == [], "синтетический маршрут не должен персиститься"
        # «битый» route (списки вместо токенов городов) — без TypeError, запись пропускается
        st["boroda"]["route"] = [[1, 2], [3, 4]]
        st["boroda"]["x"], st["boroda"]["z"] = 1.0, 2.0
        # валидный route из городов — грузится
        st["stas"]["route"] = ["berlin", "magdeburg"]
        st["stas"]["x"], st["stas"]["z"] = 10070.2, -9774.4
        st_path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        w2 = make_world(tmp)                              # _load() в __init__
        assert w2.drivers["boroda"].x is None, "битый route пропущен (водитель получит новый рейс)"
        assert w2.drivers["stas"].route == ["berlin", "magdeburg"]
        assert w2.drivers["stas"].x == 10070.2
        print("6) save/_load: синтетика -> [], битый route пропущен, валидный загружен: OK")


# ---------------------------------------------------------------- 7. roadlife на синтетике
def test_roadlife_synthetic_route():
    """roadlife.Roadlife: тик жизни трассы с водителем на синтетическом маршруте — без исключений."""
    random.seed(1507)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        pl = Player(*KHABAROVSK)
        gm = GAME_MIN0
        w.update(pl.x, pl.z, 1.0, gm)
        ev, gm = force_meeting(w, pl, gm)
        assert ev is not None
        key = ev[0]
        d = w.drivers[key]
        assert any(isinstance(t, tuple) for t in d.route)
        rl = roadlife.Roadlife(w, {k: k for k in DRIVERS}, seed=7,
                               state_path=Path(tmp) / "roadlife_state.json")
        place = rl.between(d)
        assert isinstance(place, str) and place, place    # «трасса у …» — без KeyError по tuple
        for _ in range(12):                               # тики слоёв 1-3
            gm += 5.0
            rl.step(gm, False, False)
        # выезд на новый рейс после отдыха: остаток км считается по tuple-точкам (_job_events)
        rl._prev_route[key] = "rest"
        d.resting = 0.0
        rl._job_events(gm + 5.0)
        assert key in rl._job and rl._job[key][1] > 30
        print("7) roadlife с синтетическим маршрутом: место/тики/рейс без исключений: OK")


# ---------------------------------------------------------------- 8. экстремальные широты
def test_extreme_latitudes():
    """_lat_of/night_at на экстремальных z = ±500000 (модовые карты): зажим ±75°, без исключений."""
    assert world_mod.World._lat_of(-500000.0) == 75.0
    assert -75.0 < world_mod.World._lat_of(500000.0) < 0.0
    for z in (-500000.0, 500000.0):
        for gm in (0.0, 600.0, 1439.0):
            assert isinstance(world_mod.World.night_at(gm, z), bool)
    print("8) экстремальные широты: _lat_of зажат, night_at без исключений: OK")


# ---------------------------------------------------------------- 9. регрессия: ванильная Европа
def test_vanilla_europe_unchanged():
    """Берлин: не off-map, страна germany, schedule_meeting возвращает реальное имя города."""
    random.seed(1509)
    with tempfile.TemporaryDirectory() as tmp:
        w = make_world(tmp, companion_chance=0.0)
        bx, bz = w.roads.xz("berlin")
        mx, mz = w.roads.xz("magdeburg")
        hn = math.hypot(mx - bx, mz - bz)
        ux, uz = (mx - bx) / hn, (mz - bz) / hn
        pl = Player(bx - ux * 500.0, bz - uz * 500.0, hx=ux, hz=uz)
        gm = GAME_MIN0
        for _ in range(10):
            _, gm = tick(w, pl, gm)
        assert w.is_off_map() is False
        assert w.country_at() == "germany"
        ev = w.schedule_meeting(False)
        assert ev is not None, "в Берлине встречи должны быть"
        assert ev[2] and isinstance(ev[2], str), f"ожидалось имя города, получено {ev[2]!r}"
        place = w.place_of(ev[0])
        assert place is not None and place[1], "место актёра в Европе называется честно"
        print(f"9) Берлин: country=germany, встреча у {ev[2]} ({ev[1]}), place_of честный: OK")


def main():
    tests = [test_khabarovsk_meetings, test_curvy_offmap_oncoming, test_spb_east_no_dead_zone,
             test_summon_offmap, test_offmap_knowledge_and_goal, test_save_load_offmap,
             test_roadlife_synthetic_route, test_extreme_latitudes, test_vanilla_europe_unchanged]
    for t in tests:
        t()
    print(f"\nВСЕ {len(tests)} ПРОВЕРОК ПРОШЛИ")


if __name__ == "__main__":
    main()
