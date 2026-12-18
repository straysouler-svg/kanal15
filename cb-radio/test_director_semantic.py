# -*- coding: utf-8 -*-
"""Юнит-тесты Ступени 1 (director.py) и Ступени 2 (intent_semantic.py) + хуков cb_radio.py.

Без сети, звука и живых state.json/world_state.json/bonds.json/config.json:
все состояния и semantic_fallback.log пишутся только во временные каталоги.

  py -3 -m pyflakes cb-radio/test_director_semantic.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_director_semantic.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio as cb  # noqa: E402
import director as dmod  # noqa: E402
import intent_semantic as sem  # noqa: E402
import intents  # noqa: E402
import json_store  # noqa: E402


# ---------------------------------------------------------------- 1) AbsenceTracker
def test_absence_tracker_all_branches():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # первый запуск: файла нет -> пишет last_seen_ts, возвращает None
        p1 = tmp / "first.json"
        tr = dmod.AbsenceTracker(p1)
        assert tr.check_return(1_000_000.0) is None
        saved = json.loads(p1.read_text(encoding="utf-8"))
        assert saved["last_seen_ts"] == 1_000_000.0
        # touch не чаще раза в 300 с
        assert tr.touch(1_000_100.0) is False
        assert tr.touch(1_000_299.9) is False
        assert tr.touch(1_000_300.0) is True
        assert json.loads(p1.read_text(encoding="utf-8"))["last_seen_ts"] == 1_000_300.0

        # все 5 веток + границы порогов
        cases = [
            (0.0, None), (5.0, None), (19.999, None),
            (20.0, "d1"), (48.0, "d1"), (71.999, "d1"),
            (72.0, "d3"), (200.0, "d3"), (335.999, "d3"),
            (336.0, "m1"), (700.0, "m1"), (1439.999, "m1"),
            (1440.0, "m2plus"), (24.0 * 90, "m2plus"),
        ]
        t0 = 1_700_000_000.0
        for idx, (hours, expected) in enumerate(cases):
            st = tmp / f"case_{idx}.json"
            json_store.save_json(st, {"v": 1, "last_seen_ts": t0})
            tracker = dmod.AbsenceTracker(st)
            got = tracker.check_return(t0 + hours * 3600.0)
            assert got == expected, f"hours={hours}: ожидали {expected}, получили {got}"
            # pending_return_tier держится до проигрывания/сброса; touch обновляет last_seen_ts,
            # но не гасит pending_return_tier в памяти; после clear_pending() повторно не срабатывает
            if expected is not None:
                assert tracker.check_return(t0 + hours * 3600.0 + 60.0) == expected
                tracker.touch(t0 + hours * 3600.0 + 400.0)
                assert tracker.pending_return_tier == expected
                assert tracker.clear_pending() == expected
                assert tracker.pending_return_tier is None
                assert tracker.check_return(t0 + hours * 3600.0 + 500.0) is None

        # битый основной файл восстанавливается из .bak (json_store), без исключений
        pb = tmp / "bak.json"
        json_store.save_json(pb, {"v": 1, "last_seen_ts": t0 - 30 * 3600.0})
        json_store.save_json(pb, {"v": 1, "last_seen_ts": t0 - 30 * 3600.0})   # создаёт .bak
        pb.write_text("{битый json", encoding="utf-8")
        tr_bak = dmod.AbsenceTracker(pb, log=lambda _m: None)
        assert tr_bak.check_return(t0) == "d1"
    print("1) AbsenceTracker: первый запуск, все 5 веток, touch 300с, .bak: OK")


# ---------------------------------------------------------------- 2) Director: кривая темпа
def test_director_tempo_curve():
    with tempfile.TemporaryDirectory() as tmp:
        d = dmod.Director(tmp)
        assert d.gap_multiplier(0.0) == 1.0
        assert d.suppress_noise(0.0) is False
        # все 6 пиковых событий: +0.35..+0.60 и тихое окно now + 110 с;
        # после окна подавление остаётся только если tension >= 0.55 (help/crash)
        for kind in ("fine", "crash", "no_lights", "avoid_sleeping", "rude", "help"):
            d = dmod.Director(tmp)
            d.on_event(kind, 100.0)
            assert 0.35 <= d.tension <= 0.60, (kind, d.tension)
            assert d.quiet_after_peak_until == 210.0
            assert d.suppress_noise(209.9) is True
            assert d.suppress_noise(210.1) is (d.tension >= 0.55)
            if d.tension >= 0.55:
                d.tick(220.0, 10.0, pspeed=25.0, driving=True)
                assert d.tension < 0.55 and d.suppress_noise(220.0) is False

        # штраф -> fine_recent 180 с
        d.on_event("fine", 100.0)
        assert "fine_recent" in d.context_flags(279.9)
        assert "fine_recent" not in d.context_flags(280.0)

        # плавное затухание tension и рост boredom на ровной езде
        d = dmod.Director(tmp)
        d.on_event("crash", 0.0)
        t0 = d.tension
        d.tick(10.0, 10.0, pspeed=25.0, driving=True)
        assert 0.0 < d.tension < t0
        assert d.boredom > 0.0
        # ровная езда 130 с -> boredom >= 0.65, сжимает паузу к 0.75x
        for i in range(13):
            d.tick(20.0 + i * 10.0, 10.0, pspeed=25.0, driving=True)
        assert d.boredom >= 0.65, d.boredom
        assert 0.75 <= d.gap_multiplier(150.0) < 1.0
        # обычная фраза/сценка снижает boredom
        b_before = d.boredom
        d.on_event("phrase", 151.0)
        assert d.boredom == max(0.0, b_before - dmod.BOREDOM_PHRASE_DROP)
        d.on_event("scene", 152.0)
        assert d.boredom < b_before - dmod.BOREDOM_PHRASE_DROP

        # скука -> 0.75x, напряжение -> 1.45x, всегда в [0.75, 1.45]
        d.boredom, d.tension = 1.0, 0.0
        assert d.gap_multiplier(200.0) == 0.75
        d.boredom, d.tension = 0.0, 1.0
        assert d.gap_multiplier(200.0) == 1.45
        assert d.suppress_noise(200.0) is True       # tension >= 0.55
        d.boredom, d.tension = 1.0, 1.0
        assert 0.75 <= d.gap_multiplier(200.0) <= 1.45
    print("2) Director: кривая tension/boredom, gap_multiplier [0.75, 1.45], suppress_noise: OK")


# ---------------------------------------------------------------- 3) Director: сигналы и context_flags
def test_director_signals_and_context():
    with tempfile.TemporaryDirectory() as tmp:
        d = dmod.Director(tmp)
        # пробка: 0.5 <= pspeed <= 6.0 дольше 45 с
        d.tick(10.0, 44.0, pspeed=3.0, driving=True)
        assert "jam_recent" not in d.context_flags(10.0)
        d.tick(11.0, 1.5, pspeed=3.0, driving=True)
        assert "jam_recent" in d.context_flags(11.0)
        # держится ещё JAM_RECENT_S после выезда из пробки, потом остывает
        d.tick(30.0, 10.0, pspeed=25.0, driving=True)
        assert "jam_recent" in d.context_flags(100.0)
        assert "jam_recent" not in d.context_flags(200.0)

        # стоянка: pspeed < 1.0 дольше 30 с
        d = dmod.Director(tmp)
        d.tick(10.0, 29.0, pspeed=0.0, driving=True)
        assert d.stopped is False
        d.tick(11.0, 1.5, pspeed=0.2, driving=True)
        assert d.stopped is True
        d.tick(12.0, 1.0, pspeed=0.0, driving=False)
        assert d.stopped is False and d.stopped_s == 0.0

        # ночное окно 23:00..05:00 по game_min % 1440
        for gmin, night in ((22 * 60 + 59, False), (23 * 60, True), (24 * 60 + 30, True),
                            (4 * 60 + 59, True), (5 * 60, False), (12 * 60, False), (3 * 1440 + 1385, True)):
            d.tick(20.0, 1.0, pspeed=20.0, game_min=gmin, driving=True)
            assert d.night is night, gmin
            assert ("night" in d.context_flags(20.0)) is night

        # дождь (wipers) и моргание дальним (нарастающий фронт lights_high)
        d = dmod.Director(tmp)
        d.tick(10.0, 1.0, wipers=True, lights_high=False, pspeed=20.0)
        assert "rain" in d.context_flags(10.0)
        d.tick(50.0, 1.0, wipers=False, lights_high=False, pspeed=20.0)
        assert "rain" not in d.context_flags(50.0)   # дворники выключены >30 с назад
        d.tick(60.0, 1.0, lights_high=True, pspeed=20.0)
        t_after_flash = d.tension
        assert t_after_flash > 0.10 and d.last_high_beam_at == 60.0
        d.tick(61.0, 1.0, lights_high=True, pspeed=20.0)   # удержание — не новый фронт
        assert d.last_high_beam_at == 60.0
        d.tick(62.0, 1.0, lights_high=False, pspeed=20.0)
        d.tick(63.0, 1.0, lights_high=True, pspeed=20.0)   # повторное моргание — новый фронт
        assert d.last_high_beam_at == 63.0

        # опциональные поля на будущее (без новых оффсетов телеметрии)
        d.tick(70.0, 1.0, pspeed=20.0, low_fuel=True, hazards=True, park_brake=True)
        assert "low_fuel" in d.context_flags(70.0)
        assert d.hazards is True and d.park_brake is True
        flags = d.context_flags(70.0)
        assert set(flags) <= {"rain", "night", "fine_recent", "jam_recent", "low_fuel"}
        assert flags == tuple(f for f in dmod.CONTEXT_FLAGS if f in flags)
    print("3) Director: пробка 45с, стоянка 30с, ночь 23-05, штраф 180с, дождь, дальний, context_flags: OK")


# ---------------------------------------------------------------- 4) Utility-скоринг
def test_director_utility_scoring():
    with tempfile.TemporaryDirectory() as tmp:
        d = dmod.Director(tmp)
        roles = {}
        assert d.score_item("stas/05", ["stas"], roles, 0.0) == 0.0
        # скука >= 0.65: -0.45 сценкам и историям (рассказчикам)
        d.boredom = 0.70
        assert d.score_item("scene/12", ["stas", "boroda"], roles, 0.0) == -0.45
        assert d.score_item("mihalych/08", ["mihalych"], roles, 0.0) == -0.45
        assert d.score_item("stas/05", ["stas"], roles, 0.0) == 0.0
        # ночь: буст ночных актёров ten/sova/lisa
        d.boredom = 0.0
        d.night = True
        for a in ("ten", "sova", "lisa"):
            assert d.score_item(f"{a}/03", [a], roles, 0.0) == -0.20
        assert d.score_item("stas/05", ["stas"], roles, 0.0) == 0.0
        # напряжение >= 0.50: +0.40 только длинным сценкам (>=6 реплик)
        d.night = False
        d.tension = 0.55
        long_actors = ["stas", "sova", "ten", "lisa", "boroda", "mihalych"]
        assert d.score_item("scene/long", long_actors, roles, 0.0) == 0.40
        assert d.score_item("scene/short", ["stas", "sova"], roles, 0.0) == 0.0
        # комбинация не выходит за [-0.6, +0.6]
        d.boredom = 1.0
        d.night = True
        assert d.score_item("scene/long", long_actors, roles, 0.0) == -0.25   # -0.45 - 0.20 + 0.40
        assert -0.6 <= d.score_item("scene/short", ["sova"], roles, 0.0) <= 0.6
    print("4) Director.score_item: скука -0.45, ночь -0.20, длинная сценка +0.40, диапазон [-0.6,+0.6]: OK")


# ---------------------------------------------------------------- 5) Микро-арки рейса
def test_director_hooks():
    with tempfile.TemporaryDirectory() as tmp:
        d = dmod.Director(tmp)
        assert d.pop_due_callback(0.0) is None
        d.register_hook("cb_rain", "sova", 100.0, delay_s=1200.0, cond="rain")
        d.register_hook("cb_night", "ten", 100.0, delay_s=60.0, cond="night")
        # cb_rain: условие rain выполнено, но delay_s ещё не вышел; cb_night: ещё не созрел (150 < 160)
        d.tick(150.0, 1.0, wipers=True, game_min=23 * 60 + 10, pspeed=20.0)
        assert d.pop_due_callback(150.0) is None
        # оба созрели по времени, но ни rain, ни night не выполнены
        d.tick(200.0, 1.0, wipers=False, game_min=12 * 60, pspeed=20.0)
        assert d.pop_due_callback(200.0) is None
        # дождь пошёл после созревания — cb_rain срабатывает один раз, cb_night ждёт ночь
        d.tick(1400.0, 1.0, wipers=True, game_min=12 * 60, pspeed=20.0)
        cb1 = d.pop_due_callback(1400.0)
        assert cb1 is not None and cb1["tag"] == "cb_rain" and cb1["actor"] == "sova"
        assert d.pop_due_callback(1400.0) is None
        # наступила ночь — cb_night срабатывает
        d.tick(1500.0, 1.0, wipers=False, game_min=23 * 60 + 30, pspeed=20.0)
        cb_n = d.pop_due_callback(1500.0)
        assert cb_n is not None and cb_n["tag"] == "cb_night" and cb_n["actor"] == "ten"
        # callable-условие (dest) + просроченный хук (>1 ч) очищается даже при истинном условии
        d.dest = "berlin"
        d.register_hook("cb_dest", "stas", 2000.0, delay_s=10.0,
                        cond=lambda dr, _now: dr.dest == "berlin")
        d.register_hook("cb_old", "stas", 0.0, delay_s=10.0, cond="night")
        cb2 = d.pop_due_callback(2011.0)
        assert cb2 is not None and cb2["tag"] == "cb_dest"
        d.tick(4000.0, 1.0, wipers=False, game_min=23 * 60 + 30, pspeed=20.0)
        assert d.pop_due_callback(4000.0) is None
        assert d.hooks == []
    print("5) Director: register_hook / pop_due_callback (delay, cond rain/night/callable, TTL): OK")


# ---------------------------------------------------------------- 6) Deck.draw хук
def test_deck_draw_integration():
    old_state, old_bonds, old_all = cb.STATE_FILE, cb.BONDS, cb.all_phrases
    old_dir, old_cfg, old_acts = cb.DIRECTOR, cb.PLAYER.cfg, cb.actors_of
    logs = []
    old_log = cb.log
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        try:
            cb.log = logs.append
            cb.STATE_FILE = tmp / "state.json"
            cb.BONDS = None
            cb.all_phrases = lambda: ["stas/05", "scene/01"]
            cb.actors_of = lambda item: ["sova", "ten", "stas", "boroda", "lisa", "vitek"] if item.startswith("scene/") else [item.split("/")[0]]
            roles = {"stas": {"greet": set(), "signoff": set()},
                     "sova": {"greet": set(), "signoff": set()}}
            # spoken stas=0, sova=1 при весе sova=3.0: stas/05 = 0.0 < scene/01 = 0.333 -> без Режиссёра stas/05
            cb.PLAYER.cfg = {"director_pilot": False}
            cb.DIRECTOR = dmod.Director(tmp)
            cb.DIRECTOR.boredom = 1.0
            deck = cb.Deck()
            deck.roles = roles
            deck.weights = {"stas": 1.0, "sova": 3.0}
            deck.spoken = {"sova": 1}
            deck.st = {"left": ["stas/05", "scene/01"], "last": None, "history": []}
            assert deck.draw() == "stas/05"
            # включаем director_pilot: boredom=1.0 даёт scene/01 бонус -0.45 (0.333 - 0.45 = -0.117) -> scene/01
            cb.PLAYER.cfg = {"director_pilot": True}
            deck2 = cb.Deck()
            deck2.roles = roles
            deck2.weights = {"stas": 1.0, "sova": 3.0}
            deck2.spoken = {"sova": 1}
            deck2.st = {"left": ["stas/05", "scene/01"], "last": None, "history": []}
            assert deck2.draw() == "scene/01"
            # DIRECTOR = None при включённом пилоте — не падает
            cb.DIRECTOR = None
            deck3 = cb.Deck()
            deck3.roles = roles
            deck3.weights = {"stas": 1.0, "sova": 3.0}
            deck3.spoken = {"sova": 1}
            deck3.st = {"left": ["stas/05", "scene/01"], "last": None, "history": []}
            assert deck3.draw() == "stas/05"
        finally:
            cb.STATE_FILE, cb.BONDS, cb.all_phrases = old_state, old_bonds, old_all
            cb.DIRECTOR, cb.PLAYER.cfg, cb.actors_of = old_dir, old_cfg, old_acts
            cb.log = old_log
    assert cb.DEFAULT_CFG["director_pilot"] is False
    assert cb.DEFAULT_CFG["semantic_intent_pilot"] is False
    assert cb.DEFAULT_CFG["return_back_pilot"] is False
    print("6) Deck.draw: DIRECTOR=None не ломает колоду, director_pilot=True учитывает score_item: OK")


# ---------------------------------------------------------------- fake backend для Ступени 2
class _FakeEncoderSession:
    """Подменяет ONNX-сессию: encode(segments) -> заранее заданные векторы по тексту сегмента."""

    def __init__(self, table):
        self.table = table

    def encode(self, segments):
        return [self.table[s] for s in segments]


def _exact_bank(scores):
    """Запрос q = [1, 0, ...] (единица) и единичные центроиды c_i = [s_i, sqrt(1 - s_i^2) на оси i+1]:
    косинус q·c_i равен s_i ТОЧНО для любых s_i в [0, 1] (включая 0.80 vs 0.79)."""
    n = len(scores)
    q = [1.0] + [0.0] * n
    centroids = []
    for i, s in enumerate(scores):
        c = [float(s)] + [0.0] * n
        c[i + 1] = max(0.0, 1.0 - float(s) ** 2) ** 0.5
        centroids.append(c)
    return q, centroids


def _ortho_query(scores):
    """Запрос к ортогональным единичным центроидам e_i: косинус к e_i = scores[i] (sum(s_i^2) <= 1)."""
    v = [float(s) for s in scores]
    rem = max(0.0, 1.0 - sum(x * x for x in v))
    return v + [rem ** 0.5]


def _sem_with_scores(full_scores, clause_scores=None, *,
                     names=("weather", "road", "rude", "help", "swear", "hush", "stream_on"),
                     context_flags=(), log_path=None):
    text = "Полная фраза"
    if clause_scores is None:
        q, centroids = _exact_bank(full_scores)
        table = {text: q}
    else:
        n = len(full_scores)
        centroids = [[1.0 if i == j else 0.0 for i in range(n + 1)] for j in range(n)]
        q, qc = _ortho_query(full_scores), _ortho_query(clause_scores)
        prefix = "полная фраза с очень длинным вступлением про рейс по трассе"
        clause = "клауза одна про ночную трассу"
        text = prefix + ", " + clause
        table = {text: q, prefix: q, clause: qc}
    return sem.semantic_intent(text, context_flags=context_flags, session=_FakeEncoderSession(table),
                               centroids=centroids, intent_names=list(names), log_path=log_path), text


# ---------------------------------------------------------------- 7) Клаузы, пороги, RISKY/BLOCKED, лог
def test_semantic_clauses_thresholds_and_safety():
    # короткая фраза (<12 слов) не режется
    short = "Сова, как там у тебя дела в ночном рейсе?"
    assert sem.phrase_segments(short) == [short]
    # длинная фраза (>=12 слов) режется по всем разделителям; куски <4 слов отбрасываются
    long_text = ("Михалыч, расскажи как ты провёл зиму в Сибири; было ли очень холодно ночами, "
                 "и помнишь ли ты тот старый мост через реку а дорога была ужасная "
                 "но мы всё равно доехали или искали объезд когда снег завалил перевал если не считать волков")
    segs = sem.phrase_segments(long_text)
    assert segs[0] == long_text
    assert len(segs) >= 5, segs
    assert all(len(c.split()) >= 4 for c in segs[1:])
    assert not any(c == "Михалыч" for c in segs)
    for delim in (", ", "; ", " и ", " а ", " но ", " или ", " когда ", " если "):
        parts = sem.split_clauses(f"первое длинное предложение про дорогу{delim}второе длинное предложение про дождь")
        assert len(parts) == 2, (delim, parts)

    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "semantic_fallback.log"
        # max между полной фразой и клаузой: полная фраза размыта, клауза даёт точный weather
        res, _ = _sem_with_scores([0.60, 0.59, 0, 0, 0, 0, 0], [0.99, 0.01, 0, 0, 0, 0, 0], log_path=log_path)
        assert res["clauses"] == 3
        assert res["accepted"] is True and res["intent"] == "weather"
        assert res["score"] == 0.99 and res["score2"] == 0.59

        # TAU = 0.75: 0.74 отклоняется, 0.76 с большим margin принимается
        res, _ = _sem_with_scores([0.74, 0.10, 0, 0, 0, 0, 0], log_path=log_path)
        assert res["accepted"] is False and res["reason"] == "low_score" and res["score"] == 0.74
        res, _ = _sem_with_scores([0.76, 0.10, 0, 0, 0, 0, 0], log_path=log_path)
        assert res["accepted"] is True and res["intent"] == "weather"

        # MARGIN = 0.02: 0.80 vs 0.79 -> margin 0.01 < 0.02 -> отказ
        res, _ = _sem_with_scores([0.80, 0.79, 0, 0, 0, 0, 0], log_path=log_path)
        assert res["accepted"] is False and res["reason"] == "low_margin"
        res, _ = _sem_with_scores([0.80, 0.77, 0, 0, 0, 0, 0], log_path=log_path)
        assert res["accepted"] is True

        # RISKY_INTENTS: rude/help/swear требуют margin >= 0.04, hush >= 0.05
        names = ["weather", "road", "rude", "help", "swear", "hush", "stream_on"]
        for idx, req in ((2, 0.04), (3, 0.04), (4, 0.04), (5, 0.05)):
            for margin, expected in ((req - 0.005, False), (req + 0.005, True)):
                scores = [0.0] * 7
                scores[idx] = 0.80
                scores[0] = 0.80 - margin
                res, _ = _sem_with_scores(scores, names=tuple(names), log_path=log_path)
                assert res["top1"] == names[idx] and res["margin"] == round(margin, 4)
                assert res["accepted"] is expected, (names[idx], margin, res)

        # BLOCKED_INTENTS: stream/stream_on/stream_off запрещены даже при score=0.99
        for blocked in ("stream", "stream_on", "stream_off"):
            bnames = [blocked, "weather", "road"]
            res, _ = _sem_with_scores([0.99, 0.10, 0.0], names=tuple(bnames), log_path=log_path)
            assert res["top1"] == blocked and res["score"] == 0.99
            assert res["accepted"] is False and res["intent"] is None and res["reason"] == "blocked"

        # CONTEXT_PRIMARY: +0.08 только профильному интенту при активном флаге (чужой флаг не бустит)
        ctx_names = ["weather", "road", "life_route", "night", "police_rules"]
        expected_map = {"low_fuel": "life_route", "rain": "weather", "night": "night",
                        "fine_recent": "police_rules", "jam_recent": "road"}
        for flag, target in sem.CONTEXT_PRIMARY.items():
            assert target == (expected_map[flag],)
            t_idx = ctx_names.index(target[0])
            other_idx = 1 if t_idx == 0 else 0
            scores = [0.0] * len(ctx_names)
            scores[other_idx] = 0.73       # лидирует без буста, но ниже TAU -> отказ
            scores[t_idx] = 0.70           # профильный интент чуть ниже
            r0, _ = _sem_with_scores(scores, names=tuple(ctx_names), log_path=log_path)
            assert r0["top1"] != target[0] and r0["accepted"] is False
            wrong_flag = "night" if flag != "night" else "rain"
            rw, _ = _sem_with_scores(scores, names=tuple(ctx_names), context_flags=(wrong_flag,), log_path=log_path)
            assert rw["top1"] != target[0]
            r1, _ = _sem_with_scores(scores, names=tuple(ctx_names), context_flags=(flag,), log_path=log_path)
            assert r1["top1"] == target[0] and r1["accepted"] is True, (flag, r0, r1)
            assert r1["score"] == round(0.70 + 0.08, 4)

        # пограничные (0.68 <= score < 0.75) и принятые пишутся в лог, тихие (<0.68) — нет
        _sem_with_scores([0.50, 0.10, 0, 0, 0, 0, 0], log_path=log_path)
        _sem_with_scores([0.70, 0.10, 0, 0, 0, 0, 0], log_path=log_path)
        lines = [json.loads(x) for x in log_path.read_text(encoding="utf-8").splitlines()]
        assert any(x.get("score1") == 0.70 and x.get("accepted") is False for x in lines)
        assert not any(x.get("score1") == 0.50 for x in lines)

        # кап размера лога: файл > MAX_LOG_BYTES обрезается до хвоста, остаётся валидным JSONL
        log_path.write_bytes(b'{"pad": 1}\n' * (sem.MAX_LOG_BYTES // 10 + 100))
        assert log_path.stat().st_size > sem.MAX_LOG_BYTES
        sem._write_log({"event": "after_cap"}, log_path)
        assert log_path.stat().st_size < sem.MAX_LOG_BYTES
        tail = [json.loads(x) for x in log_path.read_text(encoding="utf-8").splitlines()]
        assert tail[-1] == {"event": "after_cap"}
    print("7) intent_semantic: клаузы >=12/>=4 слов, TAU/MARGIN, RISKY/BLOCKED, CONTEXT_PRIMARY +0.08, лог: OK")


# ---------------------------------------------------------------- 8) Мягкая деградация без модели
def test_semantic_degradation_without_model():
    old_dirs, old_log_file = sem._candidate_model_dirs, sem.LOG_FILE
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        log_path = tmp / "sem.log"
        try:
            sem._candidate_model_dirs = lambda: [tmp / "no_such_model"]
            sem.LOG_FILE = tmp / "avail.log"
            assert sem.find_model_files() is None
            # путь 1: первый вызов — semantic_intent(log_path=...), ровно 1 лог на повторные вызовы
            sem._reset_cache()
            for _ in range(3):
                res = sem.semantic_intent("Михалыч, как дела?", log_path=log_path)
                assert res["accepted"] is False and res["intent"] is None
                assert res["reason"] == "unavailable"
            lines = log_path.read_text(encoding="utf-8").splitlines()
            assert len(lines) == 1, f"ожидали ровно 1 лог деградации, получили {len(lines)}"
            assert json.loads(lines[0])["event"] == "degraded"
            # путь 2: первый вызов — available() без модели, False + 1 лог, повторные не спамят
            sem._reset_cache()
            assert sem.available() is False
            assert sem.available() is False
            assert len(sem.LOG_FILE.read_text(encoding="utf-8").splitlines()) == 1
        finally:
            sem._candidate_model_dirs = old_dirs
            sem.LOG_FILE = old_log_file
            sem._reset_cache()
    print("8) intent_semantic: деградация без модели -> available()=False, 1 лог, без исключений: OK")


# ---------------------------------------------------------------- 9) Сцепка Director <-> Ступень 2 и op._decide
def test_director_semantic_coupling_and_decide():
    names = ["weather", "road", "life_route", "night", "police_rules"]
    # фраза без буста даёт life_route 0.72 (< TAU 0.75) против weather 0.70 -> отказ;
    # с флагом low_fuel от Режиссёра life_route получает +0.08 -> 0.80, margin 0.10 -> принят!
    q_text = "Сколько ещё тянуть до заправки"
    vec, centroids = _exact_bank([0.70, 0.0, 0.72, 0.0, 0.0])
    enc = _FakeEncoderSession({q_text: vec})
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        log_path = tmp / "sem.log"
        d = dmod.Director(tmp)
        d.tick(100.0, 1.0, pspeed=20.0, low_fuel=False)
        r0 = sem.semantic_intent(q_text, context_flags=d.context_flags(100.0),
                                 session=enc, centroids=centroids,
                                 intent_names=names, log_path=log_path)
        assert r0["accepted"] is False
        d.tick(101.0, 1.0, pspeed=20.0, low_fuel=True)
        r1 = sem.semantic_intent(q_text, context_flags=d.context_flags(101.0),
                                 session=enc, centroids=centroids,
                                 intent_names=names, log_path=log_path)
        assert r1["accepted"] is True and r1["intent"] == "life_route"

        # хук op._decide: только при intent is None, semantic_intent_pilot=True и не GUEST_QUIET
        old_cfg, old_dir, old_log = cb.PLAYER.cfg, cb.DIRECTOR, cb.log
        old_sem_fn = sem.semantic_intent
        old_state = cb.STATE_FILE
        calls = []
        cb.log = lambda _m, **_kw: None
        with tempfile.TemporaryDirectory() as tmp2:
            try:
                cb.STATE_FILE = Path(tmp2) / "state.json"
                cb.DIRECTOR = dmod.Director(tmp2)
                deck = cb.Deck()
                op = cb.Operator(deck)
                op.on_air = True

                def spy(text, context_flags=()):
                    calls.append((text, tuple(context_flags)))
                    return {"accepted": True, "intent": "life_route", "score": 0.81, "margin": 0.09}

                sem.semantic_intent = spy
                # 1) пилот выключен -> не вызывается
                cb.PLAYER.cfg = {"semantic_intent_pilot": False}
                op._decide("Борода, слушай какую штуку вчера придумал", False, None, 100.0, True)
                assert calls == []
                # 2) пилот включён, Ступень 1 нашла интент -> не вызывается
                cb.PLAYER.cfg = {"semantic_intent_pilot": True}
                op._decide("Борода, как дела?", False, None, 101.0, True)
                assert calls == []
                # 3) пилот включён, Ступень 1 вернула None -> вызывается, контекст от DIRECTOR
                _now = time.monotonic()
                cb.DIRECTOR.tick(_now, 1.0, wipers=True, pspeed=20.0)
                op._decide("Борода, слушай какую штуку вчера придумал", False, None, _now, True)
                assert len(calls) == 1 and calls[0][1] == ("rain",), calls
                assert op.pending is not None and op.pending[1] == "intent" and op.pending[2] == "life_route"
                # 4) GUEST_QUIET (чат/гость) -> не вызывается
                cb.GUEST_QUIET[0] += 1
                try:
                    op._decide("Борода, слушай какую штуку вчера придумал", False, None, 103.0, True)
                finally:
                    cb.GUEST_QUIET[0] -= 1
                assert len(calls) == 1
            finally:
                cb.PLAYER.cfg, cb.DIRECTOR, cb.log = old_cfg, old_dir, old_log
                cb.STATE_FILE = old_state
                sem.semantic_intent = old_sem_fn
    print("9) Сцепка Director->context_flags->intent_semantic и хук op._decide (пилот/GUEST_QUIET): OK")


# ---------------------------------------------------------------- 10) Смоук на реальной ONNX-модели
def test_real_onnx_smoke():
    stand = HERE.parent / "build" / "semantic_intent_stand"
    if not (stand / "models" / "rubert-tiny2-int8" / "onnx" / "rubert-tiny2-int8.onnx").exists():
        print("10) ONNX смоук: модель стенда не найдена — SKIP")
        return
    sem._reset_cache()
    found = sem.find_model_files()
    assert found is not None and found[2].name == "prototypes_rubert-tiny2-int8_cls_raw.npz", found
    assert sem.available() is True
    ev = json.loads((stand / "eval_sets.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        log_path = Path(tmp) / "semantic_fallback.log"
        # известные перифразы (Ступень 1 возвращает None) спасаются реальной моделью
        for q, expected in (
            ("Мир вам, мужики, доброго дня всем на канале!", "greet"),
            ("Премного тебе признателен за доброе слово, брат!", "thanks"),
            ("Ты сам-то живой или за тебя железо отвечает?", "bot"),
            ("Не опускай руки, брат, ты сильный, всё преодолеем!", "support"),
        ):
            assert intents.understand(q)[0] is None, q
            res = sem.semantic_intent(q, log_path=log_path)
            assert res["accepted"] is True and res["intent"] == expected, (q, res)

        # полный прогон 50 позитивов vs 50 негативов при tau=0.75, margin=0.02
        tp = fp_pos = fp_neg = 0
        for item in ev["paraphrase_test"]:
            r = sem.semantic_intent(item["q"], log_path=log_path)
            if r["accepted"]:
                if r["intent"] == item["expected_intent"]:
                    tp += 1
                else:
                    fp_pos += 1
        for item in ev["negatives_test"]:
            r = sem.semantic_intent(item["q"], log_path=log_path)
            if r["accepted"]:
                fp_neg += 1
        recall = tp / len(ev["paraphrase_test"])
        precision = tp / max(1, tp + fp_pos + fp_neg)
        fpr = fp_neg / len(ev["negatives_test"])
        assert recall >= 0.30, (tp, fp_pos, fp_neg)
        assert precision >= 0.70, (tp, fp_pos, fp_neg)
        assert fpr <= 0.06, (tp, fp_pos, fp_neg)

        # контекстный буст low_fuel на реальной модели переворачивает eta -> life_route
        q_fuel = "Сколько ещё нам тянуть до ближайшей колонки?"
        assert intents.understand(q_fuel)[0] is None
        r_base = sem.semantic_intent(q_fuel, log_path=log_path)
        r_ctx = sem.semantic_intent(q_fuel, context_flags=("low_fuel",), log_path=log_path)
        assert r_ctx["top1"] == "life_route" and r_ctx["accepted"] is True
        assert r_ctx["score"] > r_base["score"]

        # длинная фраза >=12 слов: клаузная нарезка работает на реальном ONNX
        q_long = ("Ласточка, у тебя в кабине плечики для одежды висят на стенке, чтобы куртки не мялись?")
        assert len(q_long.split()) >= 12 and intents.understand(q_long)[0] is None
        r_long = sem.semantic_intent(q_long, log_path=log_path)
        assert r_long["clauses"] >= 2 and r_long["score"] > 0.70

    # живой лог cb-radio/semantic_fallback.log тестами не создаётся
    assert not (HERE / "semantic_fallback.log").exists()
    sem._reset_cache()
    print(f"10) Реальный ONNX rubert-tiny2-int8: TP={tp}/50, FP_pos={fp_pos}, FP_neg={fp_neg} "
          f"(Recall={recall:.2f}, Precision={precision:.3f}, FPR={fpr:.2f}), ctx low_fuel, клаузы: OK")


def main():
    test_absence_tracker_all_branches()
    test_director_tempo_curve()
    test_director_signals_and_context()
    test_director_utility_scoring()
    test_director_hooks()
    test_deck_draw_integration()
    test_semantic_clauses_thresholds_and_safety()
    test_semantic_degradation_without_model()
    test_director_semantic_coupling_and_decide()
    test_real_onnx_smoke()
    print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
