# -*- coding: utf-8 -*-
"""Юнит-тесты read-only API GET /telemetry (контракт v2): overlay.py, parse_scs_telemetry, Player.voice_level.

Без звука, без запуска игры, без живых config.json/state.json и портов 47823:
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_telemetry_api.py
  pytest cb-radio/test_telemetry_api.py
"""
import copy
import http.client
import json
import math
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio  # noqa: E402  (первым: ставит OPENBLAS/OMP/MKL_NUM_THREADS=1 до загрузки numpy)
import overlay  # noqa: E402
import numpy as np  # noqa: E402

_INITIAL_TELEM = copy.deepcopy(overlay.TELEMETRY)
_TOP_KEYS = {"v", "ts", "state", "speed_kmh", "speed_limit_kmh", "gear", "brake", "rain",
             "lights_high", "blinker_left", "blinker_right", "fuel_low", "rest_low",
             "rpm", "park_brake", "cruise_on", "cruise_kmh", "lights_low", "lights_hazard",
             "lights_beacon", "wear_max", "fuel_range_km", "trailer_attached", "cargo_mass_t",
             "night", "radio", "events"}
_RADIO_KEYS = {"speaking", "speaker_label", "voice_level", "player_ptt", "nearby", "speaking_kind"}
_EVENT_KEYS = {"horn_seq", "fine_seq", "bump_seq", "delivered_seq", "refuel_seq", "toll_seq",
               "ferry_seq", "flash_seq", "bond_seq", "chat_seq",
               "repair_seq", "donation_seq", "kerchunk_seq"}
_BOOL_KEYS = ("rain", "lights_high", "blinker_left", "blinker_right", "fuel_low", "rest_low",
              "park_brake", "cruise_on", "lights_low", "lights_hazard", "lights_beacon",
              "trailer_attached", "night")


def _reset_telem():
    with overlay._lock:
        overlay.TELEMETRY.clear()
        overlay.TELEMETRY.update(copy.deepcopy(_INITIAL_TELEM))


def test_01_schema_and_defaults():
    _reset_telem()
    snap = overlay.telemetry_snapshot()
    assert set(snap) == _TOP_KEYS
    assert set(snap["radio"]) == _RADIO_KEYS
    assert set(snap["events"]) == _EVENT_KEYS
    assert snap["v"] == 2
    assert snap["state"] == "no_game"
    assert snap["speed_kmh"] == 0.0 and snap["speed_limit_kmh"] == 0.0 and snap["brake"] == 0.0
    assert snap["gear"] == 0 and isinstance(snap["gear"], int)
    assert snap["rpm"] == 0 and isinstance(snap["rpm"], int)
    assert snap["cruise_kmh"] == 0.0 and snap["wear_max"] == 0.0
    assert snap["fuel_range_km"] == 0.0 and snap["cargo_mass_t"] == 0.0
    for k in _BOOL_KEYS:
        assert snap[k] is False
    r = snap["radio"]
    assert r["speaking"] == "" and r["speaker_label"] == "" and r["voice_level"] == 0.0
    assert r["player_ptt"] is False and r["nearby"] == 0 and isinstance(r["nearby"], int)
    assert r["speaking_kind"] == ""
    for k in _EVENT_KEYS:
        assert snap["events"][k] == 0 and isinstance(snap["events"][k], int)
    # 18.12 (Испытатель): ts == 0.0 до первого апдейта; snapshot сам ts не трогает
    assert snap["ts"] == 0.0

    # снимок — копия (включая вложенные словари): правка снимка не меняет TELEMETRY
    snap["state"] = "driving"
    snap["radio"]["speaking"] = "x"
    snap["events"]["horn_seq"] = 99
    fresh = overlay.telemetry_snapshot()
    assert fresh["state"] == "no_game" and fresh["radio"]["speaking"] == "" and fresh["events"]["horn_seq"] == 0

    # ts: после telemetry_update/telemetry_event — свежий; snapshot без апдейта его не перезаписывает
    overlay.telemetry_update(state="driving")
    assert overlay.telemetry_snapshot()["ts"] > 0.0
    ts_a = overlay.telemetry_snapshot()["ts"]
    time.sleep(0.02)
    assert overlay.telemetry_snapshot()["ts"] == ts_a
    overlay.telemetry_event("bump")
    assert overlay.telemetry_snapshot()["ts"] >= ts_a


def test_02_update_labels_and_events():
    _reset_telem()
    saved_names = dict(overlay._NAMES)
    try:
        overlay._NAMES["vera"] = "Вера (Лиса)"
        overlay.telemetry_update(state="driving", speed_kmh=88.88, speed_limit_kmh=79.96, gear=7,
                                 brake=1.8, rain=True, lights_high=True, blinker_left=True,
                                 blinker_right=False, fuel_low=True, rest_low=True,
                                 rpm=2456.7, park_brake=True, cruise_on=True, cruise_kmh=82.36,
                                 lights_low=True, lights_hazard=True, lights_beacon=True,
                                 wear_max=0.777, fuel_range_km=412.36, trailer_attached=True,
                                 cargo_mass_t=17.66, night=True,
                                 speaking="vera", voice_level=1.5, player_ptt=True, nearby=3,
                                 speaking_kind="radio")
        s = overlay.telemetry_snapshot()
        assert s["v"] == 2 and s["state"] == "driving"
        assert s["speed_kmh"] == 88.9 and s["speed_limit_kmh"] == 80.0 and s["gear"] == 7
        assert s["brake"] == 1.0 and s["rain"] is True and s["lights_high"] is True
        assert s["blinker_left"] is True and s["blinker_right"] is False
        assert s["fuel_low"] is True and s["rest_low"] is True
        assert s["rpm"] == 2457 and isinstance(s["rpm"], int)
        assert s["park_brake"] is True and s["cruise_on"] is True and s["cruise_kmh"] == 82.4
        assert s["lights_low"] is True and s["lights_hazard"] is True and s["lights_beacon"] is True
        assert s["wear_max"] == 0.78 and s["fuel_range_km"] == 412.4 and s["cargo_mass_t"] == 17.7
        assert s["trailer_attached"] is True and s["night"] is True
        r = s["radio"]
        assert r["speaking"] == "vera" and r["speaker_label"] == "Вера"
        assert r["voice_level"] == 1.0 and r["player_ptt"] is True and r["nearby"] == 3
        assert r["speaking_kind"] == "radio"

        # v2: отрицательные >=0-полей зажимаются в 0, rpm/nearby >= 0, wear_max в [0, 1]
        overlay.telemetry_update(cruise_kmh=-3.5, fuel_range_km=-1.0, cargo_mass_t=-2.0,
                                 speed_limit_kmh=-5.0, wear_max=1.8, rpm=-10, nearby=-2, gear=-3)
        s = overlay.telemetry_snapshot()
        assert s["cruise_kmh"] == 0.0 and s["fuel_range_km"] == 0.0 and s["cargo_mass_t"] == 0.0
        assert s["speed_limit_kmh"] == 0.0 and s["wear_max"] == 1.0
        assert s["rpm"] == 0 and s["gear"] == -3   # gear может быть -1 (задняя)
        assert s["radio"]["nearby"] == 0

        # voice_level/brake в [0, 1] и округление до 2 знаков; смена speaking пересчитывает label
        overlay.telemetry_update(speaking="vera", voice_level=-0.2, brake=-1.0)
        r = overlay.telemetry_snapshot()["radio"]
        assert r["speaker_label"] == "Вера" and r["voice_level"] == 0.0
        assert overlay.telemetry_snapshot()["brake"] == 0.0
        overlay.telemetry_update(brake=0.456, voice_level=0.123)
        s = overlay.telemetry_snapshot()
        assert s["brake"] == 0.46 and s["radio"]["voice_level"] == 0.12

        # авто-резолв из _NAMES / фолбэк на speaking, сброс пустого speaking -> ""
        overlay.telemetry_update(speaking="unknown_actor")
        r = overlay.telemetry_snapshot()["radio"]
        assert r["speaker_label"] == "unknown_actor"
        overlay.telemetry_update(speaking="vera", speaker_label="Явное имя")
        assert overlay.telemetry_snapshot()["radio"]["speaker_label"] == "Явное имя"
        overlay.telemetry_update(speaking="vera", speaker_label="")   # пустой label -> авто-резолв
        assert overlay.telemetry_snapshot()["radio"]["speaker_label"] == "Вера"
        overlay.telemetry_update(speaking="")
        r = overlay.telemetry_snapshot()["radio"]
        assert r["speaking"] == "" and r["speaker_label"] == ""
        assert r["speaking_kind"] == ""          # v2: пустой speaking сбросил и вид речи
        assert overlay.telemetry_snapshot()["speed_kmh"] == 88.9      # частичное обновление

        # события: все 13 имён, атомарный инкремент своего *_seq
        assert set(overlay.telemetry_snapshot()["events"].values()) == {0}
        for name in ("horn", "fine", "bump", "delivered", "refuel", "toll", "ferry", "flash",
                     "bond", "chat", "repair", "donation", "kerchunk"):
            overlay.telemetry_event(name)
        overlay.telemetry_event("horn")
        overlay.telemetry_event("unknown_event")
        overlay.telemetry_event("")
        ev = overlay.telemetry_snapshot()["events"]
        assert ev == {"horn_seq": 2, "fine_seq": 1, "bump_seq": 1, "delivered_seq": 1,
                      "refuel_seq": 1, "toll_seq": 1, "ferry_seq": 1, "flash_seq": 1,
                      "bond_seq": 1, "chat_seq": 1, "repair_seq": 1, "donation_seq": 1,
                      "kerchunk_seq": 1}
    finally:
        overlay._NAMES.clear()
        overlay._NAMES.update(saved_names)
        _reset_telem()


def _http_req(port, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, resp.read()
    finally:
        conn.close()


def test_03_http_get_and_options():
    _reset_telem()
    saved_names = dict(overlay._NAMES)
    saved_journal = overlay.JOURNAL[0]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    overlay.stop()   # на случай если тест запустили поверх уже поднятого сервера
    try:
        with tempfile.TemporaryDirectory() as td:
            pj = Path(td) / "phrases.json"
            pj.write_text(json.dumps(
                {"actors": {"vera": {"name": "Вера (Лиса)", "phrases": []}}, "scenes": {}, "reactions": {}},
                ensure_ascii=False), encoding="utf-8")
            srv = overlay.start(port, str(pj), log=lambda *a: None)
            assert srv is not None, "overlay.start не поднял сервер на свободном порту"
            try:
                overlay.telemetry_update(state="driving", speed_kmh=54.04, speaking="vera")

                code, hdrs, body = _http_req(port, "GET", "/telemetry")
                assert code == 200
                assert hdrs.get("cache-control") == "no-store"
                assert hdrs.get("access-control-allow-origin") == "*"
                assert hdrs.get("access-control-allow-methods") == "GET, OPTIONS"
                assert hdrs.get("content-type") == "application/json; charset=utf-8"
                assert int(hdrs.get("content-length", "-1")) == len(body)
                d = json.loads(body.decode("utf-8"))
                assert set(d) == _TOP_KEYS and set(d["radio"]) == _RADIO_KEYS and set(d["events"]) == _EVENT_KEYS
                assert d["v"] == 2 and d["state"] == "driving" and d["speed_kmh"] == 54.0
                assert d["radio"]["speaking"] == "vera" and d["radio"]["speaker_label"] == "Вера"
                assert d["radio"]["speaking_kind"] == ""
                assert isinstance(d["ts"], (int, float)) and d["ts"] > 1_600_000_000

                # 18.12 (Испытатель): два GET подряд без апдейтов — одинаковый ts (свежесть = момент апдейта)
                code2, _, body2 = _http_req(port, "GET", "/telemetry")
                assert code2 == 200
                d2 = json.loads(body2.decode("utf-8"))
                assert d2["ts"] == d["ts"]

                code, hdrs, body = _http_req(port, "OPTIONS", "/telemetry")
                assert code == 204 and body == b""
                assert hdrs.get("access-control-allow-origin") == "*"
                assert hdrs.get("access-control-allow-methods") == "GET, OPTIONS"
                assert hdrs.get("access-control-allow-headers") == "Content-Type"
                assert hdrs.get("content-length") == "0"

                code, hdrs, body = _http_req(port, "OPTIONS", "/telemetry?foo=bar")
                assert code == 204 and hdrs.get("access-control-allow-origin") == "*"

                code, hdrs, body = _http_req(port, "OPTIONS", "/state")
                assert code == 405 and hdrs.get("content-length") == "0" and body == b""
            finally:
                overlay.stop()
    finally:
        overlay.stop()
        overlay.JOURNAL[0] = saved_journal
        overlay._NAMES.clear()
        overlay._NAMES.update(saved_names)
        _reset_telem()


def test_04_parse_scs_telemetry():
    parse = cb_radio.parse_scs_telemetry
    assert parse(b"") == {}
    assert parse(b"\0" * 1589) == {}

    buf = bytearray(1590)
    struct.pack_into("<f", buf, 948, 25.0)        # speed 25 м/с -> 90.0 км/ч
    struct.pack_into("<f", buf, 1068, 20.0)       # speedLimit 20 м/с -> 72.0 км/ч
    struct.pack_into("<i", buf, 504, 4)           # gear
    struct.pack_into("<i", buf, 500, 25)          # restStop (минуты) -> rest_low
    struct.pack_into("<f", buf, 1036, 0.01)       # wearEngine
    struct.pack_into("<f", buf, 1040, 0.03)       # wearTransmission
    struct.pack_into("<f", buf, 1044, 0.02)       # wearCabin
    struct.pack_into("<f", buf, 1048, 0.05)       # wearChassis
    struct.pack_into("<f", buf, 1052, 0.04)       # wearWheels
    struct.pack_into("<f", buf, 952, 2456.0)      # engineRpm
    struct.pack_into("<f", buf, 988, 22.5)        # cruiseControlSpeed 22.5 м/с -> 81.0 км/ч
    struct.pack_into("<f", buf, 1008, 1200.0)     # fuelRange
    struct.pack_into("<f", buf, 748, 18000.0)     # cargoMass 18000 кг -> 18.0 т
    buf[1566] = 1                                # parkBrake
    buf[1589] = 1                                # cruiseControl
    buf[1583] = 1                                # lightsLow
    buf[1588] = 1                                # lightsHazard
    buf[1585] = 1                                # lightsBeacon
    buf[1586] = 1                                # lightsBrake
    buf[1577] = 1                                # wipers -> rain
    buf[1584] = 1                                # lightsBeamHigh
    buf[1578] = 1                                # blinkerLeftActive (правый 1579 = 0)
    buf[1570] = 1                                # fuelWarning

    d = parse(bytes(buf))
    assert d["speed_kmh"] == 90.0 and d["speed_limit_kmh"] == 72.0
    assert d["gear"] == 4 and d["brake"] == 1.0 and isinstance(d["brake"], float)
    assert d["rain"] is True and d["lights_high"] is True
    assert d["blinker_left"] is True and d["blinker_right"] is False and d["fuel_low"] is True
    assert d["rest_low"] is True and abs(d["wear_max"] - 0.05) < 1e-6
    assert d["rpm"] == 2456 and isinstance(d["rpm"], int)
    assert d["park_brake"] is True and d["cruise_on"] is True and d["cruise_kmh"] == 81.0
    assert d["lights_low"] is True and d["lights_hazard"] is True and d["lights_beacon"] is True
    assert d["fuel_range_km"] == 1200.0 and d["cargo_mass_t"] == 18.0
    assert d["job_delivered"] is False
    assert d["toll_ev"] is False and d["ferry_ev"] is False and d["refuel_ev"] is False
    assert d["trailer_attached"] is False

    # задняя передача строго через lightsReverse @1587 (не через wipers @1577), speed берёт abs
    b2 = bytearray(buf)
    struct.pack_into("<i", b2, 504, 0)
    struct.pack_into("<f", b2, 948, -12.5)
    assert parse(bytes(b2))["gear"] == 0 and parse(bytes(b2))["speed_kmh"] == 45.0
    b2[1587] = 1
    d2 = parse(bytes(b2))
    assert d2["gear"] == -1 and d2["rain"] is True and d2["rpm"] == 2456

    # speedLimit >= 0, rest_low: 0 < rest_stop < 60, wear_max в [0, 1] и берёт максимум из 5 износов
    b3 = bytearray(b2)
    b3[1587] = 0
    struct.pack_into("<f", b3, 1068, -10.0)
    assert parse(bytes(b3))["speed_limit_kmh"] == 0.0
    for rest, exp in ((0, False), (1, True), (59, True), (60, False), (-5, False)):
        struct.pack_into("<i", b3, 500, rest)
        assert parse(bytes(b3))["rest_low"] is exp
    b3[1586] = 0
    assert parse(bytes(b3))["brake"] == 0.0
    struct.pack_into("<f", b3, 1044, -0.5)
    struct.pack_into("<f", b3, 1048, 2.5)
    assert parse(bytes(b3))["wear_max"] == 1.0
    for off in (1036, 1040, 1048, 1052):          # все 5 износов <= 0 -> wear_max 0.0
        struct.pack_into("<f", b3, off, -0.1)
    assert parse(bytes(b3))["wear_max"] == 0.0

    # NaN/Inf -> 0.0 (каждое float-поле независимо)
    for bad in (float("nan"), float("inf"), float("-inf")):
        bb = bytearray(buf)
        struct.pack_into("<f", bb, 948, bad)
        struct.pack_into("<f", bb, 1068, bad)
        struct.pack_into("<f", bb, 1044, bad)
        struct.pack_into("<f", bb, 1048, bad)
        struct.pack_into("<f", bb, 1036, bad)
        struct.pack_into("<f", bb, 1040, bad)
        struct.pack_into("<f", bb, 1052, bad)
        struct.pack_into("<f", bb, 988, bad)
        struct.pack_into("<f", bb, 1008, bad)
        struct.pack_into("<f", bb, 748, bad)
        struct.pack_into("<f", bb, 952, bad)
        dd = parse(bytes(bb))
        assert dd["speed_kmh"] == 0.0 and dd["speed_limit_kmh"] == 0.0 and dd["wear_max"] == 0.0
        assert dd["cruise_kmh"] == 0.0 and dd["fuel_range_km"] == 0.0 and dd["cargo_mass_t"] == 0.0
        assert dd["rpm"] == 0
        assert all(math.isfinite(dd[k]) for k in ("speed_kmh", "speed_limit_kmh", "wear_max",
                                                  "brake", "cruise_kmh", "fuel_range_km", "cargo_mass_t"))
    bb = bytearray(buf)
    struct.pack_into("<f", bb, 1044, float("nan"))
    struct.pack_into("<f", bb, 1048, 0.25)
    assert abs(parse(bytes(bb))["wear_max"] - 0.25) < 1e-6

    # job_delivered @4303 читается только при len(buf) >= 4304
    assert parse(bytes(bytearray(4303)))["job_delivered"] is False
    b4304 = bytearray(4304)
    b4304[:1590] = buf
    assert parse(bytes(b4304))["job_delivered"] is False
    b4304[4303] = 1
    assert parse(bytes(b4304))["job_delivered"] is True

    # v2: toll @4305 (>=4306), refuel @4308 (>=4309) на буфере 4309
    assert parse(bytes(bytearray(4305)))["toll_ev"] is False
    assert parse(bytes(bytearray(4308)))["refuel_ev"] is False
    b4309 = bytearray(4309)
    b4309[:1590] = buf
    d = parse(bytes(b4309))
    assert d["toll_ev"] is False and d["refuel_ev"] is False
    assert d["ferry_ev"] is False and d["trailer_attached"] is False
    b4309[4305] = 1                                   # tollgate
    b4309[4308] = 1                                   # refuel
    d = parse(bytes(b4309))
    assert d["toll_ev"] is True and d["refuel_ev"] is True
    assert d["ferry_ev"] is False and d["trailer_attached"] is False

    # v2: ferry @4306/@4307 (>=4308) и прицеп @6080 (>=6081) на буфере 6084
    assert parse(bytes(bytearray(4307)))["ferry_ev"] is False
    assert parse(bytes(bytearray(6080)))["trailer_attached"] is False
    b6084 = bytearray(6084)
    b6084[:1590] = buf
    b6084[4306] = 1                                   # ferry
    b6084[6080] = 1                                   # trailer[0].attached
    d = parse(bytes(b6084))
    assert d["ferry_ev"] is True and d["trailer_attached"] is True
    b6084[4306] = 0
    b6084[4307] = 1                                   # train тоже считается ferry
    assert parse(bytes(b6084))["ferry_ev"] is True


def test_05_player_voice_level():
    p = cb_radio.Player()
    assert p._env is None and p.playing is False
    assert p.voice_level() == 0.0 and p.voice_level(123.0) == 0.0

    sr = 48000
    t = np.arange(sr, dtype=np.float32) / float(sr)
    data = (0.25 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
    orig = data.copy()
    p._build_env(data, sr)
    assert np.array_equal(data, orig), "_build_env не должен менять звук"
    assert p._env is not None and len(p._env) == 10
    assert all(0.0 <= x <= 1.0 for x in p._env)

    p.playing = True
    p._env_t0 = 1000.0
    for now in (1000.0, 1000.05, 1000.25, 1000.95):
        v = p.voice_level(now)
        assert isinstance(v, float) and 0.0 < v <= 1.0
    # now=None -> time.monotonic() - _env_t0
    p._env_t0 = time.monotonic()
    assert 0.0 < p.voice_level() <= 1.0

    # фолбэк 0.55: вне диапазона огибающей или огибающей нет, пока playing=True
    assert p.voice_level(1000.0 + 999.0) == 0.55
    p._env = None
    assert p.voice_level(1000.05) == 0.55

    # после остановки — строго 0.0
    p._build_env(data, sr)
    p.playing = False
    assert p.voice_level(1000.05) == 0.0 and p.voice_level() == 0.0

    # короткий/пустой звук и сбойный sr — без исключений
    p._build_env(np.zeros(10, dtype=np.float32), sr)
    assert p._env is None or len(p._env) == 0
    p._build_env(data, 0)
    assert p._env is None


def test_06_nan_inf_sanitized_and_strict_http():
    _reset_telem()
    # NaN/Inf/-Inf/None -> 0.0 (каждое float-поле независимо)
    overlay.telemetry_update(state="driving", speed_kmh=float("nan"), speed_limit_kmh=float("inf"),
                             brake=float("-inf"), voice_level=float("nan"), gear=3)
    s = overlay.telemetry_snapshot()
    assert s["ts"] > 0.0
    assert s["speed_kmh"] == 0.0 and s["speed_limit_kmh"] == 0.0
    assert s["brake"] == 0.0 and s["radio"]["voice_level"] == 0.0
    assert s["gear"] == 3                          # не-float поля санитизация не трогает
    overlay.telemetry_update(speed_kmh=None, voice_level=None)
    s = overlay.telemetry_snapshot()
    assert s["speed_kmh"] == 0.0 and s["radio"]["voice_level"] == 0.0
    overlay.telemetry_event("horn")
    assert overlay.telemetry_snapshot()["ts"] > 0.0

    # v2: nan/inf/10**400 в int- и >=0-полях -> 0 / 0.0 (OverflowError перехвачен в _finite)
    overlay.telemetry_update(gear=float("nan"), nearby=float("inf"), rpm=10 ** 400,
                             cargo_mass_t=float("-inf"), cruise_kmh=float("nan"),
                             wear_max=float("inf"), fuel_range_km=float("-inf"))
    s = overlay.telemetry_snapshot()
    assert s["gear"] == 0 and isinstance(s["gear"], int)
    assert s["radio"]["nearby"] == 0 and isinstance(s["radio"]["nearby"], int)
    assert s["rpm"] == 0 and isinstance(s["rpm"], int)
    assert s["cargo_mass_t"] == 0.0 and s["cruise_kmh"] == 0.0
    assert s["fuel_range_km"] == 0.0 and s["wear_max"] == 0.0   # Inf/NaN -> default, затем зажим [0, 1]

    # строгий разбор ответа HTTP: NaN/Inf не должны пройти (сервер шлёт allow_nan=False)
    saved_names = dict(overlay._NAMES)
    saved_journal = overlay.JOURNAL[0]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_sock:
        s_sock.bind(("127.0.0.1", 0))
        port = s_sock.getsockname()[1]
    overlay.stop()
    try:
        with tempfile.TemporaryDirectory() as td:
            pj = Path(td) / "phrases.json"
            pj.write_text(json.dumps({"actors": {}, "scenes": {}, "reactions": {}}, ensure_ascii=False),
                          encoding="utf-8")
            srv = overlay.start(port, str(pj), log=lambda *a: None)
            assert srv is not None
            try:
                overlay.telemetry_update(state="driving", speed_kmh=float("nan"), brake=float("inf"),
                                         gear=float("nan"), nearby=float("inf"), rpm=10 ** 400,
                                         cargo_mass_t=float("-inf"))
                code, hdrs, body = _http_req(port, "GET", "/telemetry")
                assert code == 200
                bad = []

                def _bad(x):
                    bad.append(x)
                    return x

                d = json.loads(body.decode("utf-8"), parse_constant=_bad)
                assert not bad, f"NaN/Inf просочились в ответ /telemetry: {bad}"
                assert d["speed_kmh"] == 0.0 and d["brake"] == 0.0
                assert d["gear"] == 0 and d["radio"]["nearby"] == 0 and d["rpm"] == 0 and d["cargo_mass_t"] == 0.0
            finally:
                overlay.stop()
    finally:
        overlay.stop()
        overlay.JOURNAL[0] = saved_journal
        overlay._NAMES.clear()
        overlay._NAMES.update(saved_names)
        _reset_telem()


def test_07_player_file_on_tick_telemetry():
    """Активная реплика Player.file(): /telemetry видит speaking/voice_level во время проигрывания
    (on_tick -> overlay.telemetry_update, sd.play/sf.read замоканы) и пустоту сразу после конца."""
    _reset_telem()
    p = cb_radio.Player()
    p.cfg = {"volume": 1.0, "device": None, "require_engine_on": False}

    def _tick(now, st, force=False):
        overlay.telemetry_update(state="driving",
                                 speaking=(p.speaker or "") if p.playing else "",
                                 voice_level=p.voice_level(now))

    p.on_tick = _tick
    sr = 48000
    t = np.arange(int(sr * 0.3), dtype=np.float32) / float(sr)
    data = (0.5 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)

    saved_play, saved_read = cb_radio.sd.play, cb_radio.sf.read
    saved_bark, saved_contra = cb_radio._mix_graf_bark, cb_radio._contra_groups
    cb_radio.sd.play = lambda *a, **k: None
    cb_radio.sf.read = lambda path, dtype="float32": (data.copy(), sr)
    cb_radio._mix_graf_bark = lambda d, s, rel: d
    cb_radio._contra_groups = lambda: []
    result = {}
    try:
        th = threading.Thread(target=lambda: result.setdefault("r", p.file("/tmp/k15_test.wav", "vera")),
                              daemon=True)
        th.start()
        deadline = time.monotonic() + 5.0
        during = None
        while time.monotonic() < deadline and th.is_alive():
            snap = overlay.telemetry_snapshot()
            if snap["radio"]["speaking"] == "vera" and snap["radio"]["voice_level"] > 0.0:
                during = snap
                break
            time.sleep(0.01)
        th.join(10)
        assert result.get("r") == "ok", f"Player.file -> {result.get('r')!r}"
        assert during is not None, "во время реплики /telemetry не увидел speaking='vera' и voice_level>0"
        after = overlay.telemetry_snapshot()
        assert after["radio"]["speaking"] == "" and after["radio"]["voice_level"] == 0.0
        assert after["ts"] > 0.0
    finally:
        cb_radio.sd.play, cb_radio.sf.read = saved_play, saved_read
        cb_radio._mix_graf_bark, cb_radio._contra_groups = saved_bark, saved_contra
        p.on_tick = None
        _reset_telem()


def test_08_truck_telemetry_boundaries():
    """Fines.truck_telemetry(): <1590 — {} без чтения; 2000 — читает 2000; 32768 — читает 6084;
    короткие сегменты читаются по sz; исключение -> {}."""
    f = cb_radio.Fines()
    saved_size, saved_at = cb_radio._view_size, cb_radio.ctypes.string_at
    reads = []
    size_box = [0]
    try:
        cb_radio._view_size = lambda p: size_box[0]

        def _at(p, n):
            reads.append(n)
            return b"\0" * n

        cb_radio.ctypes.string_at = _at
        f._p = 4096                       # фейковый view (int — с моками _view_size/string_at ок)

        size_box[0] = 1589
        reads.clear()
        assert f.truck_telemetry() == {} and reads == []        # короткий сегмент — не читаем вообще

        size_box[0] = 2000
        reads.clear()
        res = f.truck_telemetry()
        assert reads == [2000] and res.get("speed_kmh") == 0.0 and res.get("job_delivered") is False

        size_box[0] = 4309
        reads.clear()
        res = f.truck_telemetry()
        assert reads == [4309] and res.get("refuel_ev") is False and res.get("trailer_attached") is False

        size_box[0] = 6083
        reads.clear()
        assert f.truck_telemetry() is not None and reads == [6083]   # v2: меньше капа 6084 — читаем по sz

        size_box[0] = 32768
        reads.clear()
        res = f.truck_telemetry()
        assert reads == [6084] and res.get("speed_kmh") == 0.0   # чтение ограничено 6084 (v2: прицеп @6080)
        assert res.get("refuel_ev") is False and res.get("trailer_attached") is False

        def _boom(p, n):
            raise RuntimeError("boom")

        cb_radio.ctypes.string_at = _boom
        size_box[0] = 4400
        assert f.truck_telemetry() == {}                        # сбой чтения — тихий {}
    finally:
        cb_radio._view_size, cb_radio.ctypes.string_at = saved_size, saved_at
        f._p = None


def test_09_speaking_kind_and_overlay_events():
    """v2: said/foreign/ad ставят radio.speaking_kind; bond()/chat() инкрементят свои *_seq."""
    _reset_telem()
    saved_text = dict(overlay._TEXT)
    try:
        overlay._TEXT["reactions/buh/test/01"] = "проверка"
        overlay.said("reactions/buh/test/01", "buh", dur=1.0)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "phone"

        overlay._TEXT["level3/x_ru_test/01"] = "иностранная реплика"
        overlay.said("level3/x_ru_test/01", "x_ru_test", dur=1.0)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "foreign"

        overlay._TEXT["level3/vera/01"] = "приём"
        overlay.said("level3/vera/01", "vera", dur=1.0)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "radio"

        overlay.foreign("английском")
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "foreign"
        overlay.ad("Служба доставки")
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "ad"

        b0 = overlay.telemetry_snapshot()["events"]["bond_seq"]
        overlay.bond("Лиса: теперь вы приятели")
        c0 = overlay.telemetry_snapshot()["events"]["chat_seq"]
        overlay.chat("twitch", "зритель", "Михалыч")
        ev = overlay.telemetry_snapshot()["events"]
        assert ev["bond_seq"] == b0 + 1 and ev["chat_seq"] == c0 + 1

        # пустой speaking сбрасывает speaking_kind, только если сам speaking_kind не передан
        overlay.telemetry_update(speaking="vera", speaking_kind="radio")
        overlay.telemetry_update(speaking="")
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == ""
        overlay.telemetry_update(speaking="vera", speaking_kind="radio")
        overlay.telemetry_update(speaking="", speaking_kind="ad")
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "ad"
    finally:
        overlay._TEXT.clear()
        overlay._TEXT.update(saved_text)
        _reset_telem()


def test_10_speaking_active_and_mascot_events():
    """18.12 (Испытатель MAJOR): speaking_kind при actor=None (buh/донат/иностранец) и рекламе
    держится, пока speaking_active=True, и сбрасывается при speaking_active=False; события маскота."""
    _reset_telem()
    saved_text = dict(overlay._TEXT)
    try:
        overlay._TEXT["reactions/buh/donation/01"] = "Спасибо за донат"
        d0 = overlay.telemetry_snapshot()["events"]["donation_seq"]
        overlay.said("reactions/buh/donation/01", None)
        r = overlay.telemetry_snapshot()["radio"]
        assert r["speaking_kind"] == "phone"
        assert overlay.telemetry_snapshot()["events"]["donation_seq"] == d0 + 1

        # actor=None: push_telemetry шлёт speaking="", но speaking_active=True — вид речи живёт
        overlay.telemetry_update(speaking="", speaking_active=True)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "phone"
        # служебный speaking_active не попадает в TELEMETRY
        assert "speaking_active" not in overlay.telemetry_snapshot()
        assert "speaking_active" not in overlay.telemetry_snapshot()["radio"]

        # иностранец: foreign_reply зовёт said(..., actor), затем PLAYER.file(_foreign.wav) с actor=None
        overlay._TEXT["level3/x_ru_test/01"] = "иностранная реплика"
        overlay.said("level3/x_ru_test/01", "x_ru_test")
        overlay.said("", None)      # _rel(_foreign.wav) вне audio/ -> пустой rel, said() выходит сразу
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "foreign"
        overlay.telemetry_update(speaking="", speaking_active=True)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "foreign"
        overlay.foreign("финском")
        overlay.telemetry_update(speaking="", speaking_active=True)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "foreign"

        # реклама: speaking="" + speaking_active=True (ads.is_playing()) — вид 'ad' не стирается
        overlay.ad("Служба доставки", dur=3.0)
        overlay.telemetry_update(speaking="", speaking_active=True)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == "ad"

        # конец воспроизведения: speaking_active=False сбрасывает speaking_kind
        overlay.telemetry_update(speaking="", speaking_active=False)
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == ""
        # обратная совместимость: без speaking_active (None) пустой speaking тоже сбрасывает
        overlay.said("reactions/buh/donation/01", None)
        overlay.telemetry_update(speaking="")
        assert overlay.telemetry_snapshot()["radio"]["speaking_kind"] == ""

        # события маскота: repair / kerchunk / donation инкрементят свои *_seq
        ev0 = overlay.telemetry_snapshot()["events"]
        overlay.telemetry_event("repair")
        overlay.telemetry_event("kerchunk")
        overlay.telemetry_event("donation")
        ev1 = overlay.telemetry_snapshot()["events"]
        assert ev1["repair_seq"] == ev0["repair_seq"] + 1
        assert ev1["kerchunk_seq"] == ev0["kerchunk_seq"] + 1
        assert ev1["donation_seq"] == ev0["donation_seq"] + 1
    finally:
        overlay._TEXT.clear()
        overlay._TEXT.update(saved_text)
        _reset_telem()


if __name__ == "__main__":
    tests = [fn for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"OK: {len(tests)} tests")
