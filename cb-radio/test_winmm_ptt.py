# -*- coding: utf-8 -*-
"""Юнит-тесты фикса 06.12: heap corruption 0xc0000374 (STATUS_HEAP_CORRUPTION) в winmm.

crash.log (build/app_personal): 3 нативных падения Windows fatal exception: code 0xc0000374,
все в PTT.poll -> _scan_winmm -> _winmm_buttons -> joyGetDevCapsW по ПУСТЫМ слотам (04.12 руль
отсутствовал: «устройства: »). Фикс: единый _winmm_dll() с явными сигнатурами ctypes (mmsystem.h,
x64), joyGetPosEx раньше joyGetDevCapsW, перебор по joyGetNumDevs, joyConfigChanged убран из цикла.

Мок winmm (FakeWinmm), без реальных устройств, звука и сети:
1. _winmm_dll(): один хэндл на процесс, argtypes/restype по mmsystem.h (uJoyID = UINT_PTR на x64).
2. Структуры: sizeof(_JOYCAPSW) == 728, sizeof(_JOYINFOEX) == 52, смещения полей — как в Win32.
3. _winmm_buttons: пустой слот (joyGetPosEx != 0) — joyGetDevCapsW НЕ вызывается вообще;
   перебор ограничен joyGetNumDevs; старый вызов с явным ids — совместимость.
4. PTT._scan_winmm: joyConfigChanged не вызывается никогда (ни старт, ни повторные сканы);
   нажатие кнопки 22 через poll(); переподключение: отвал -> jid=None (пауза 3 с) -> возврат.

  py -3 -m pyflakes cb-radio/cb_radio.py cb-radio/test_winmm_ptt.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_winmm_ptt.py
"""
import ctypes
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio  # noqa: E402

WHEEL_SLOT = 2                  # руль «R5 Base» в слоте 2
WHEEL_MASK = 1 << 22            # кнопка 22 — как у Сергея (cb_radio.log 04.12: «кнопка 22, winmm»)


class FakeWinmm:
    """Двойник winmm: один руль в слоте WHEEL_SLOT, остальные слоты пустые (rc=165 — как на живой
    машине 06.12, где joyGetPosEx по всем 16 слотам вернул 165 при отсутствующем руле)."""

    def __init__(self, present=(WHEEL_SLOT,), num_devs=16):
        self.present = set(present)
        self.num_devs = num_devs
        self.buttons = 0
        self.pos_calls, self.caps_calls = [], []
        self.num_calls, self.cfg_calls = 0, 0

    def joyGetNumDevs(self):
        self.num_calls += 1
        return self.num_devs

    def joyGetPosEx(self, i, pji):
        self.pos_calls.append(i)
        if i not in self.present:
            return 165                                # JOYERR_UNPLUGGED
        ji = ctypes.cast(pji, ctypes.POINTER(cb_radio._JOYINFOEX)).contents
        ji.dwButtons = self.buttons
        return 0

    def joyGetDevCapsW(self, i, pcaps, size):
        self.caps_calls.append(i)
        if i not in self.present:
            return 2                                  # MMSYSERR_NODRIVER
        caps = ctypes.cast(pcaps, ctypes.POINTER(cb_radio._JOYCAPSW)).contents
        caps.wMid, caps.wPid = 0x0DE1, 0x0001
        return 0

    def joyConfigChanged(self, u):
        self.cfg_calls += 1
        return 0


class _PlayerStub:
    """Минимальный двойник Player для PTT._press/_release (без звука и эфира)."""

    def __init__(self):
        self.playing, self.speaker, self.cfg = False, None, {}


def make_ptt(fake):
    """PTT на winmm-бэкенде с подменённым _winmm_dll (реальная DLL и устройства не трогаются)."""
    with mock.patch.object(cb_radio, "_winmm_dll", return_value=fake):
        return cb_radio.PTT({"ptt": {"device": "r5", "button": 22, "backend": "winmm"}})


class TestWinmmPtt(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._saved = (cb_radio.STATE_FILE, cb_radio.LOG_FILE, cb_radio.PLAYER)
        cb_radio.STATE_FILE = tmp / "state.json"      # живой state.json не читается
        cb_radio.LOG_FILE = tmp / "cb_radio.log"      # журнал теста — в temp, не в живой cb_radio.log
        cb_radio._flush_log()                         # буфер чист до начала теста
        cb_radio.PLAYER = _PlayerStub()
        self._oem = mock.patch.object(cb_radio, "_oem_name", return_value="R5 Base")
        self._oem.start()

    def tearDown(self):
        self._oem.stop()
        # СТРОГО до восстановления LOG_FILE: тестовые строки уходят в temp-журнал, _log_buf пустеет —
        # atexit(_flush_log) на выходе процесса уже не пишет ничего в живой cb_radio.log
        cb_radio._flush_log()
        cb_radio.STATE_FILE, cb_radio.LOG_FILE, cb_radio.PLAYER = self._saved
        self._tmp.cleanup()

    def test_winmm_dll_singleton_and_signatures(self):
        """_winmm_dll(): один хэндл на процесс, явные argtypes/restype по mmsystem.h (x64)."""
        fake = mock.MagicMock(name="winmm")
        with mock.patch.object(cb_radio, "_WINMM_DLL", None), \
             mock.patch.object(ctypes, "WinDLL", return_value=fake) as wd:
            mm1 = cb_radio._winmm_dll()
            mm2 = cb_radio._winmm_dll()
        self.assertIs(mm1, fake)
        self.assertIs(mm2, fake)                      # второй вызов — тот же хэндл, WinDLL не перезагружается
        wd.assert_called_once_with("winmm")
        u, vp, sz = ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t
        self.assertEqual(fake.joyGetDevCapsW.argtypes, [sz, vp, u])   # uJoyID — UINT_PTR на x64
        self.assertEqual(fake.joyGetDevCapsW.restype, u)
        self.assertEqual(fake.joyGetPosEx.argtypes, [u, vp])
        self.assertEqual(fake.joyGetPosEx.restype, u)
        self.assertEqual(fake.joyConfigChanged.argtypes, [u])
        self.assertEqual(fake.joyConfigChanged.restype, u)
        self.assertEqual(fake.joyGetNumDevs.argtypes, [])
        self.assertEqual(fake.joyGetNumDevs.restype, u)

    def test_joycapsw_layout_matches_mmsystem(self):
        """Структуры — точное соответствие Win32 (mmsystem.h), естественное выравнивание, без _pack_."""
        self.assertEqual(ctypes.sizeof(cb_radio._JOYCAPSW), 728)      # Win32 JOYCAPSW на x64
        self.assertEqual(cb_radio._JOYCAPSW.szPname.offset, 4)        # wMid 2B + wPid 2B
        self.assertEqual(cb_radio._JOYCAPSW.wXmin.offset, 68)         # 68 делится на 4
        self.assertEqual(cb_radio._JOYCAPSW.szRegKey.offset, 144)     # после 19 UINT (68 + 76)
        self.assertEqual(cb_radio._JOYCAPSW.szOEMVxD.offset, 208)
        self.assertEqual(ctypes.sizeof(cb_radio._JOYINFOEX), 52)      # 13 DWORD

    def test_empty_slots_never_touch_devcaps(self):
        """Все 16 слотов пустые (условия краша 04.12): joyGetDevCapsW не вызывается НИ РАЗУ."""
        fake = FakeWinmm(present=())
        devs = cb_radio._winmm_buttons(fake)
        self.assertEqual(devs, {})
        self.assertEqual(fake.pos_calls, list(range(16)))
        self.assertEqual(fake.caps_calls, [])         # главный фикс: caps по пустым слотам не дёргаем
        self.assertEqual(fake.cfg_calls, 0)

    def test_joygetnumdevs_limits_scan(self):
        """ids не заданы: перебор ограничен min(16, joyGetNumDevs); caps — только для живого слота."""
        fake = FakeWinmm(num_devs=4)
        devs = cb_radio._winmm_buttons(fake)
        self.assertEqual(fake.pos_calls, [0, 1, 2, 3])
        self.assertEqual(fake.caps_calls, [WHEEL_SLOT])
        self.assertEqual(devs, {WHEEL_SLOT: ("R5 Base", 0)})

    def test_explicit_ids_compat(self):
        """Старый вызов _winmm_buttons(mm, ids): joyGetNumDevs не спрашиваем, слоты — как заданы."""
        fake = FakeWinmm()
        devs = cb_radio._winmm_buttons(fake, [WHEEL_SLOT, 7])
        self.assertEqual(fake.num_calls, 0)
        self.assertEqual(fake.pos_calls, [WHEEL_SLOT, 7])
        self.assertEqual(fake.caps_calls, [WHEEL_SLOT])
        self.assertEqual(devs, {WHEEL_SLOT: ("R5 Base", 0)})

    def test_scan_no_joyconfigchanged_and_reconnect(self):
        """Боевой путь: старт/сканы без joyConfigChanged; нажатие; отвал -> jid=None -> возврат."""
        fake = FakeWinmm()
        ptt = make_ptt(fake)                          # __init__ -> _start_backend -> первый _scan_winmm
        self.assertIs(ptt.mm, fake)                   # _start_backend берёт хэндл из _winmm_dll
        self.assertEqual(ptt.backend, "winmm")
        self.assertTrue(ptt.ok)
        self.assertEqual(ptt.jid, WHEEL_SLOT)         # руль найден сразу
        self.assertEqual(fake.cfg_calls, 0)           # joyConfigChanged не звучал даже на старте

        for _ in range(5):                            # горячий цикл: повторные сканы — шторма нет
            ptt._scan_winmm()
        self.assertEqual(fake.cfg_calls, 0)

        # нажатие кнопки 22 через poll() -> _press, отпускание -> _release
        fake.buttons = WHEEL_MASK
        ptt.poll()
        self.assertTrue(ptt.down)
        fake.buttons = 0
        ptt.poll()
        self.assertFalse(ptt.down)
        self.assertEqual(len(ptt.presses), 1)

        # отвал USB: joyGetPosEx(jid) -> ошибка -> jid=None, пауза 3 с до ресскана (скилл: сохранить)
        fake.present.clear()
        ptt.poll()
        self.assertIsNone(ptt.jid)
        self.assertGreater(ptt._next_scan, time.monotonic() + 2.0)
        ptt._next_scan = 0.0                          # форсируем ресскан (в бою — через 3 с)
        ptt.poll()
        self.assertIsNone(ptt.jid)                    # устройства ещё нет
        self.assertEqual(fake.cfg_calls, 0)

        # возврат устройства: скан находит руль снова — без единого joyConfigChanged
        fake.present.add(WHEEL_SLOT)
        ptt._next_scan = 0.0
        ptt.poll()
        self.assertEqual(ptt.jid, WHEEL_SLOT)
        self.assertEqual(fake.cfg_calls, 0)


if __name__ == "__main__":
    unittest.main()
