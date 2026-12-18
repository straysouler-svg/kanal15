# -*- coding: utf-8 -*-
"""Юнит-тесты стоп-крана автозакрытия рации при выходе из игры (exit_with_game).

Без запуска игры, звука, сети и живых config.json/state.json: GameExitWatch гоняется на
синтетическом времени, gamecheck.any_game_running — с моком снимка процессов.

  build/venv/Scripts/python.exe -X utf8 cb-radio/test_exit_with_game.py
  pytest cb-radio/test_exit_with_game.py
"""
import ctypes
import sys
from ctypes import wintypes
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio  # noqa: E402
import gamecheck  # noqa: E402

GameExitWatch = cb_radio.GameExitWatch


def test_cfg_and_game_exes():
    assert cb_radio.DEFAULT_CFG["exit_with_game"] is True
    assert cb_radio.DEFAULT_CFG["exit_with_game_delay_s"] == 12.0
    assert gamecheck.GAME_EXE == "eurotrucks2.exe"
    assert gamecheck.GAME_EXES == ("eurotrucks2.exe", "amtrucks.exe")


def test_1_started_before_game_never_quits():
    w = GameExitWatch()
    for t in range(0, 121, 3):
        assert w.step(float(t), "no_game", False, True, 12.0) is False
        assert w.seen_game is False
        assert w.gone_since is None


def test_2_game_in_menu_arms_watch_without_quitting():
    w = GameExitWatch()
    assert w.step(0.0, "no_game", True, True, 12.0) is False
    assert w.seen_game is True
    assert w.gone_since is None
    for t in range(3, 121, 3):
        assert w.step(float(t), "no_game", True, True, 12.0) is False


def test_3_driving_to_menu_or_loading_does_not_quit():
    w = GameExitWatch()
    assert w.step(0.0, "driving", True, True, 12.0) is False
    assert w.seen_game is True
    assert w.step(1.0, "engine_off", True, True, 12.0) is False
    assert w.step(2.0, "paused", True, True, 12.0) is False
    for t in range(3, 121, 3):
        assert w.step(float(t), "no_game", True, True, 12.0) is False
        assert w.gone_since is None


def test_4_closed_less_than_delay_not_yet():
    w = GameExitWatch()
    w.step(0.0, "driving", True, True, 12.0)
    assert w.step(10.0, "no_game", False, True, 12.0) is False
    assert w.gone_since == 10.0
    assert w.step(21.99, "no_game", False, True, 12.0) is False
    w2 = GameExitWatch()
    w2.step(0.0, "driving", True, True, 30.0)
    w2.step(5.0, "no_game", False, True, 30.0)
    assert w2.step(34.9, "no_game", False, True, 30.0) is False


def test_5_closed_at_or_after_delay_quits():
    w = GameExitWatch()
    w.step(0.0, "driving", True, True, 12.0)
    assert w.step(10.0, "no_game", False, True, 12.0) is False
    assert w.step(22.0, "no_game", False, True, 12.0) is True
    w2 = GameExitWatch()
    w2.step(0.0, "driving", True, True, 12.0)
    w2.step(5.0, "no_game", False, True, 12.0)
    assert w2.step(17.01, "no_game", False, True, 12.0) is True


def test_6_process_returns_before_delay_resets_timer():
    w = GameExitWatch()
    w.step(0.0, "driving", True, True, 12.0)
    assert w.step(10.0, "no_game", False, True, 12.0) is False
    assert w.step(20.0, "no_game", False, True, 12.0) is False
    assert w.step(21.0, "no_game", True, True, 12.0) is False
    assert w.gone_since is None
    assert w.step(25.0, "no_game", False, True, 12.0) is False
    assert w.gone_since == 25.0
    assert w.step(36.99, "no_game", False, True, 12.0) is False
    assert w.step(37.0, "no_game", False, True, 12.0) is True


def test_7_disabled_resets_and_reenable_starts_over():
    w = GameExitWatch()
    w.step(0.0, "driving", True, True, 12.0)
    assert w.step(1.0, "no_game", False, True, 12.0) is False
    assert w.gone_since == 1.0
    assert w.step(5.0, "no_game", False, False, 12.0) is False
    assert w.gone_since is None
    for t in range(6, 120, 5):
        assert w.step(float(t), "no_game", False, False, 12.0) is False
        assert w.gone_since is None
    # повторное включение: отсчёт delay_s начинается заново с момента включения (20.0)
    assert w.step(20.0, "no_game", False, True, 12.0) is False
    assert w.gone_since == 20.0
    assert w.step(31.99, "no_game", False, True, 12.0) is False
    assert w.step(32.0, "no_game", False, True, 12.0) is True


def test_8_snapshot_error_none_neither_arms_nor_triggers():
    w = GameExitWatch()
    for t in range(0, 200, 5):
        assert w.step(float(t), "no_game", None, True, 12.0) is False
        assert w.seen_game is False
        assert w.gone_since is None
    # уже взведённый стоп-кран: сбой снимка (None) никогда не даёт True даже спустя часы
    w.step(1.0, "driving", True, True, 12.0)
    for t in range(2, 4000, 7):
        assert w.step(float(t), "no_game", None, True, 12.0) is False
    # сбой посреди отсчёта тоже не триггерит выход
    w2 = GameExitWatch()
    w2.step(0.0, "driving", True, True, 12.0)
    w2.step(10.0, "no_game", False, True, 12.0)
    assert w2.step(11.0, "no_game", None, True, 12.0) is False


class _FakeK:
    """Минимальный двойник kernel32 для CreateToolhelp32Snapshot / Process32* / CloseHandle."""

    def __init__(self, names=(), snap=123, fail_after_first=False):
        self.names = list(names)
        self.snap = snap
        self.fail_after_first = fail_after_first
        self.idx = 0
        self.closed = []

    def CreateToolhelp32Snapshot(self, kind, pid):
        return self.snap

    def _put(self, ref):
        pe = ctypes.cast(ref, ctypes.POINTER(gamecheck._PE)).contents
        pe.szExeFile = self.names[self.idx]

    def Process32FirstW(self, snap, ref):
        self.idx = 0
        if not self.names:
            return 0
        self._put(ref)
        return 1

    def Process32NextW(self, snap, ref):
        if self.fail_after_first:
            raise OSError("снимок процессов сломался")
        self.idx += 1
        if self.idx >= len(self.names):
            return 0
        self._put(ref)
        return 1

    def CloseHandle(self, snap):
        self.closed.append(snap)
        return 1


def test_any_game_running_with_mocks():
    for name in ("eurotrucks2.exe", "EUROTRUCKS2.EXE", "amtrucks.exe", "AmTrucks.Exe"):
        k = _FakeK(["explorer.exe", name, "chrome.exe"])
        with mock.patch.object(gamecheck, "_k", k):
            assert gamecheck.any_game_running() is True
        assert k.closed == [123]

    k = _FakeK(["explorer.exe", "chrome.exe"])
    with mock.patch.object(gamecheck, "_k", k):
        assert gamecheck.any_game_running() is False
    assert k.closed == [123]

    for bad_snap in (0, wintypes.HANDLE(-1).value):
        k = _FakeK(["eurotrucks2.exe"], snap=bad_snap)
        with mock.patch.object(gamecheck, "_k", k):
            assert gamecheck.any_game_running() is None
        assert k.closed == []

    k = _FakeK(["explorer.exe", "amtrucks.exe"], fail_after_first=True)
    with mock.patch.object(gamecheck, "_k", k):
        assert gamecheck.any_game_running() is None
    assert k.closed == [123]


if __name__ == "__main__":
    tests = [fn for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"OK: {len(tests)} tests")
