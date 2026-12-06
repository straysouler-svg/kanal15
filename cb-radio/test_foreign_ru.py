# -*- coding: utf-8 -*-
"""Юнит-тесты фиксов 05.12 (журнал Сергея, shturman v1.45):

1. intents.understand на фразах из журнала: «Кто в канале?» -> who; «Да понатыкано камер
   на каждом километре.» -> police (стем «камер » с хвостовым пробелом); «Камертон зазвенел»
   -> (None, None) («камертон» НЕ police); «Витёк, а ты куда спешишь?» -> where;
   «Граф, погавкай.» -> graf_voice (Вера); «Сова, как граф Дракула» — не vera.
2. Operator._decide при FOREIGN_LAST = ["ru", now, 0] (пулов foreign_reply/ru и
   foreign_warm/ru НЕТ) НЕ уходит в foreign_reply — реплика отдаётся нашим водителям.
3. Operator._decide при FOREIGN_LAST = ["de", now, 0] (пул foreign_reply/de есть) —
   по-прежнему уходит в foreign_reply.
4. "ru" not in LANG_SPEAKERS и guard `lang in LANG_SPEAKERS` в цикле планирования FOREIGN_ANS.

Без сети, без звука, без записи в живые state.json/bonds.json: STATE_FILE/LOG_FILE
перенаправлены в temp-каталог, PLAYER — заглушка, FOREIGN_LAST сохраняется/восстанавливается.

  build/venv/Scripts/python.exe -X utf8 cb-radio/test_foreign_ru.py
"""
import inspect
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cb_radio  # noqa: E402
import intents  # noqa: E402


class _PlayerStub:
    """Минимальный двойник Player для Operator._decide (без звука, файлов и эфира)."""

    def __init__(self):
        self.last_t = 0.0
        self.last_speaker = None
        self.cfg = {}


class TestIntents(unittest.TestCase):
    def test_journal_phrases(self):
        """Фразы журнала Сергея -> ожидаемые тема и адресат."""
        cases = [
            ("Кто в канале?", ("who", None)),
            ("Да понатыкано камер на каждом километре.", ("police", None)),
            ("Камертон зазвенел", (None, None)),     # «камер » с пробелом не ловит «камертон»
            ("Витёк, а ты куда спешишь?", ("where", "vitek")),
            ("Граф, погавкай.", ("graf_voice", "vera")),
        ]
        for text, want in cases:
            with self.subTest(text=text):
                self.assertEqual(intents.understand(text), want)

    def test_sova_graf_dracula_not_vera(self):
        """«Сова, как граф Дракула» — Граф в сравнении, адресат Сова: Кинолог не перехватывает."""
        self.assertNotEqual(intents.understand("Сова, как граф Дракула")[1], "vera")


class TestForeignRu(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._saved = (cb_radio.STATE_FILE, cb_radio.LOG_FILE, cb_radio.PLAYER,
                       list(cb_radio.FOREIGN_LAST))
        cb_radio.STATE_FILE = tmp / "state.json"     # файла нет -> Deck на дефолтах, живой не читается
        cb_radio.LOG_FILE = tmp / "cb_radio.log"     # журнал теста — в temp, не в живой cb_radio.log
        # в _log_buf могли остаться строки, накопленные до теста (import cb_radio и т.п.):
        # сбрасываем их в TEMP-журнал — буфер чист до начала теста, и ничего чужого не уйдёт
        # в живой cb_radio.log ни таймерным флашем, ни atexit(_flush_log) на выходе процесса
        cb_radio._flush_log()
        cb_radio.PLAYER = _PlayerStub()
        self.op = cb_radio.Operator(cb_radio.Deck(), None)

    def tearDown(self):
        # СТРОГО до восстановления LOG_FILE: тестовые строки уходят в temp-журнал, а _log_buf
        # пустеет — atexit(_flush_log) при выходе процесса уже не пишет ничего (буфер пуст)
        cb_radio._flush_log()
        cb_radio.STATE_FILE, cb_radio.LOG_FILE, cb_radio.PLAYER, fl = self._saved
        cb_radio.FOREIGN_LAST[:] = fl
        self._tmp.cleanup()

    def _decide(self, text):
        self.op._decide(text, False, None, time.monotonic(), True)
        return self.op.pending

    def test_ru_without_reply_pool_goes_to_ours(self):
        """ru: проезжий звучит (foreign/ru есть), но ответных пулов нет — реплика нашим, не в foreign_reply."""
        self.assertEqual(cb_radio.reaction_pool("foreign_reply", "ru"), [])
        self.assertEqual(cb_radio.reaction_pool("foreign_warm", "ru"), [])
        cb_radio.FOREIGN_LAST[:] = ["ru", time.monotonic(), 0]
        pending = self._decide("Привет!")
        self.assertIsNotNone(pending, "реплика проглочена: pending пуст (ушла проезжему без пула)")
        self.assertNotEqual(pending[1], "foreign_reply")
        self.assertEqual(pending[1], "player")       # greet — нашим водителям

    def test_de_with_reply_pool_goes_foreign(self):
        """de: пул foreign_reply/de есть — поведение прежнее, отвечает проезжий."""
        self.assertTrue(cb_radio.reaction_pool("foreign_reply", "de"))
        cb_radio.FOREIGN_LAST[:] = ["de", time.monotonic(), 0]
        pending = self._decide("Привет!")
        self.assertIsNotNone(pending)
        self.assertEqual(pending[1], "foreign_reply")
        self.assertEqual(pending[2], "de")

    def test_ru_not_in_lang_speakers_and_guard(self):
        """«ru» вне LANG_SPEAKERS; постановка FOREIGN_ANS[1] — только под guard `lang in LANG_SPEAKERS`."""
        self.assertNotIn("ru", cb_radio.LANG_SPEAKERS)
        src = inspect.getsource(cb_radio)
        self.assertRegex(src, r"if \(lang in LANG_SPEAKERS and random\.random\(\) < FOREIGN_ANS_P")


if __name__ == "__main__":
    unittest.main()
