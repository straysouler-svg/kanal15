# -*- coding: utf-8 -*-
"""Юнит-тесты бэкенда mic_gate (04.12): USB-тангента FamousAudio Usb Audio Device
(VID_1B3F&PID_2008), кнопка в цепи микрофона — нажатие определяется по сигналу микрофона.

Пороги — по замерам 04.12: покой rms ~1e-5 / peak 3e-5..6e-5; нажатие peak 0.66..0.72;
удержание в тишине rms 0.0015..0.0019; речь rms 0.0098..0.0703; отпускание peak 0.54..0.91
с мгновенным спадом в покой.

Без звука, файлов и сети: PTT.feed_mic_block гоняем синтетическими 50-мс блоками напрямую,
события проверяем в _ev_q (poll() не вызываем — он трогает PLAYER/sd).

  build/venv/Scripts/python.exe -m pyflakes cb-radio/cb_radio.py cb-radio/test_mic_gate.py
  build/venv/Scripts/python.exe -X utf8 -m unittest discover -s cb-radio -p "test_mic_gate.py" -v
"""
import queue
import sys
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio  # noqa: E402

SR = 44100
BLOCK_N = 2205          # 50 мс при 44100 Гц — как блоки Ears (sr // 20)
MIC_GATE_CFG = {"ptt": {"device": "mic_gate", "button": 0, "backend": "mic_gate"}}


def const_block(level):
    """50 мс постоянного уровня: rms == peak == level."""
    return np.full(BLOCK_N, level, dtype=np.float32)


def click_block(peak, base=1e-5):
    """50 мс покоя с одиночным щелчком peak посередине (как щелчок тангенты)."""
    b = np.full(BLOCK_N, base, dtype=np.float32)
    b[BLOCK_N // 2] = peak
    return b


def drain(ptt):
    """Все накопленные события тангенты из очереди (down/up), в порядке поступления."""
    ev = []
    while True:
        try:
            ev.append(ptt._ev_q.get_nowait())
        except queue.Empty:
            return ev


class _FakeEars:
    """Минимальный двойник Ears для проверки цепляния гейта (без микрофона и ASR)."""

    def __init__(self):
        self.on_block = None
        self.mic_gate = False


class TestMicGate(unittest.TestCase):
    def test_feed_mic_block_state_machine(self):
        """Автомат mic_gate на синтетических 50-мс блоках: нажатие/удержание/отпускание."""
        ptt = cb_radio.PTT(MIC_GATE_CFG)
        self.assertEqual(ptt.backend, "mic_gate")
        self.assertTrue(ptt.ok)
        self.assertEqual(drain(ptt), [])

        # покой (rms/peak ~1e-5) — ни одного события
        for _ in range(5):
            ptt.feed_mic_block(const_block(1e-5), SR)
        self.assertEqual(drain(ptt), [])
        self.assertFalse(ptt._gate_down)

        # нажатие (щелчок peak=0.7) -> "down"
        ptt.feed_mic_block(click_block(0.7), SR)
        self.assertEqual(drain(ptt), ["down"])
        self.assertTrue(ptt._gate_down)

        # удержание в тишине (rms=0.0015 — тишина с открытым конденсатором) 10 блоков: НЕ отпускается
        for _ in range(10):
            ptt.feed_mic_block(const_block(0.0015), SR)
        self.assertEqual(drain(ptt), [])
        self.assertTrue(ptt._gate_down)

        # удержание с речью (rms=0.05): НЕ отпускается
        for _ in range(5):
            ptt.feed_mic_block(const_block(0.05), SR)
        self.assertEqual(drain(ptt), [])
        self.assertTrue(ptt._gate_down)

        # отпускание: щелчок peak=0.8, затем 2 тихих блока — ещё держим, 3-й тихий — "up"
        ptt.feed_mic_block(click_block(0.8), SR)
        self.assertEqual(drain(ptt), [])
        ptt.feed_mic_block(const_block(1e-5), SR)
        ptt.feed_mic_block(const_block(1e-5), SR)
        self.assertEqual(drain(ptt), [])           # 2 блока < 3 — дебаунс ещё не вышел
        self.assertTrue(ptt._gate_down)
        ptt.feed_mic_block(const_block(1e-5), SR)
        self.assertEqual(drain(ptt), ["up"])
        self.assertFalse(ptt._gate_down)

        # повторное нажатие — цикл работает снова
        ptt.feed_mic_block(click_block(0.7), SR)
        self.assertEqual(drain(ptt), ["down"])
        self.assertTrue(ptt._gate_down)

    def test_feed_mic_block_quiet_room_hold_no_double_click(self):
        """Регрессия 06.12: тихое удержание (rms 0.00009..0.00016 / peak 0.00040..0.00073) со старым
        порогом quiet (rms < 0.0002 / peak < 0.001) проваливалось в quiet за 3 блока -> ложный "up",
        а щелчок отпускания при поднятом гейте давал новый "down"+"up" — двойное срабатывание
        звуков тангенты (вкл+выкл при нажатии и снова вкл+выкл при отпускании)."""
        ptt = cb_radio.PTT(MIC_GATE_CFG)
        self.assertEqual(ptt.backend, "mic_gate")
        self.assertTrue(ptt.ok)
        self.assertEqual(drain(ptt), [])

        # покой (замер 06.12: rms ~1.5e-5 / peak 3.1e-5) — ни одного события
        ptt.feed_mic_block(click_block(3.1e-5, base=1.5e-5), SR)
        self.assertEqual(drain(ptt), [])
        self.assertFalse(ptt._gate_down)

        # щелчок нажатия (peak=0.47, замер 06.12: 0.101..0.474) -> "down"
        ptt.feed_mic_block(click_block(0.47), SR)
        self.assertEqual(drain(ptt), ["down"])
        self.assertTrue(ptt._gate_down)

        # 20 блоков (1 с) тихого удержания уровней замера 06.12 — НЕ отпускается, событий нет
        for _ in range(20):
            ptt.feed_mic_block(click_block(0.00040, base=0.00009), SR)
        self.assertEqual(drain(ptt), [])           # никакого ложного "up"
        self.assertTrue(ptt._gate_down)

        # щелчок отпускания (peak=0.8) при опущенном гейте — БЕЗ повторного "down"
        ptt.feed_mic_block(click_block(0.8), SR)
        self.assertEqual(drain(ptt), [])
        self.assertTrue(ptt._gate_down)

        # 2 блока покоя (rms ~1.5e-5 / peak 6.1e-5) — дебаунс ещё не вышел
        ptt.feed_mic_block(click_block(6.1e-5, base=1.5e-5), SR)
        ptt.feed_mic_block(click_block(6.1e-5, base=1.5e-5), SR)
        self.assertEqual(drain(ptt), [])
        self.assertTrue(ptt._gate_down)

        # 3-й блок покоя — "up"
        ptt.feed_mic_block(click_block(6.1e-5, base=1.5e-5), SR)
        self.assertEqual(drain(ptt), ["up"])
        self.assertFalse(ptt._gate_down)

    def test_clean_mic_gate_audio(self):
        """Чистка записи mic_gate: DC/щелчки конденсатора и хвостовая тишина срезаются, речь цела."""
        click_n = int(0.08 * SR)                   # щелчок 80 мс
        sine_n = int(1.2 * SR)                     # «речь» 1.2 с
        zeros_n = int(0.15 * SR)                   # хвостовая тишина 150 мс (дебаунс отпускания)
        t = np.arange(sine_n, dtype=np.float32) / SR
        buf = np.concatenate([
            np.full(click_n, -0.06, np.float32),   # DC-смещение щелчка включения
            0.15 * np.sin(2 * np.pi * 440 * t),    # синус 440 Гц амплитудой 0.15
            np.full(click_n, 0.06, np.float32),    # DC-смещение щелчка выключения
            np.zeros(zeros_n, np.float32),
        ]).astype(np.float32)

        y = cb_radio._clean_mic_gate_audio(buf, SR)
        self.assertEqual(y.dtype, np.float32)
        self.assertLess(len(y), len(buf))          # хвост и щелчки реально срезаны
        peak = float(np.max(np.abs(y)))
        rms = float(np.sqrt(np.mean(y * y)))
        mean = float(np.mean(y))
        self.assertLess(peak, 0.25)                # щелчки/DC ушли, осталась синусоида ~0.15
        self.assertGreater(rms, 0.05)              # «речь» не пострадала (синус 0.15 -> rms ~0.106)
        self.assertLess(abs(mean), 0.01)           # DC-смещение убрано ФВЧ

        # граничные случаи — без падений
        empty = cb_radio._clean_mic_gate_audio(np.zeros(0, np.float32), SR)
        self.assertEqual(len(empty), 0)
        self.assertEqual(empty.dtype, np.float32)
        short = np.full(100, 0.1, np.float32)      # ~2 мс — короче любого среза
        y_short = cb_radio._clean_mic_gate_audio(short, SR)
        self.assertEqual(len(y_short), 100)
        self.assertEqual(y_short.dtype, np.float32)
        y_nosr = cb_radio._clean_mic_gate_audio(short, 0)   # sr<=0 — как есть, float32
        self.assertEqual(len(y_nosr), 100)
        self.assertEqual(y_nosr.dtype, np.float32)

    def test_rebind_syncs_ears_gate(self):
        """rebind() туда-сюда mic_gate <-> keyboard цепляет/отцепляет ears.on_block и ears.mic_gate."""
        ptt = cb_radio.PTT(MIC_GATE_CFG)
        ears = _FakeEars()
        try:
            # присвоение ушей при активном mic_gate — гейт сразу цепляется (property setter)
            ptt.ears = ears
            self.assertTrue(ears.mic_gate)
            self.assertEqual(ears.on_block, ptt.feed_mic_block)
            self.assertEqual(ptt.describe(), "USB-тангента (по микрофону)")

            # mic_gate -> keyboard: гейт отцепляется
            ptt.rebind({"device": "keyboard", "button": "v"})
            self.assertEqual(ptt.backend, "keyboard")
            self.assertTrue(ptt.ok)
            self.assertFalse(ears.mic_gate)
            self.assertIsNone(ears.on_block)

            # keyboard -> mic_gate: гейт цепляется снова (rebind -> _sync_ears_gate)
            ptt.rebind({"device": "mic_gate", "button": 0, "backend": "mic_gate"})
            self.assertEqual(ptt.backend, "mic_gate")
            self.assertTrue(ears.mic_gate)
            self.assertEqual(ears.on_block, ptt.feed_mic_block)
            self.assertEqual(ptt.describe(), "USB-тангента (по микрофону)")

            # смена ушей: старые отцепляются, новые цепляются; None — всё отцеплено
            ears2 = _FakeEars()
            ptt.ears = ears2
            self.assertFalse(ears.mic_gate)
            self.assertIsNone(ears.on_block)
            self.assertTrue(ears2.mic_gate)
            self.assertEqual(ears2.on_block, ptt.feed_mic_block)
            ptt.ears = None
            self.assertFalse(ears2.mic_gate)
            self.assertIsNone(ears2.on_block)
        finally:
            # не оставляем висящий pynput-слушатель, если тест упал на keyboard-бэкенде
            if ptt.listener is not None:
                try:
                    ptt.listener.stop()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
