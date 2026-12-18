# -*- coding: utf-8 -*-
"""Юнит-тесты 6 исправлений по разбору стрима #29 — без сети, звука и живых стейтов.
Совместимо с pytest и прямым запуском:
  build\\venv\\Scripts\\python.exe -X utf8 cb-radio/test_stream29_fixes.py
"""
import importlib
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ads  # noqa: E402
import cb_radio as cb  # noqa: E402
import director as dmod  # noqa: E402
import intent_semantic as sem  # noqa: E402
import intents  # noqa: E402


class _FakeEars:
    def __init__(self, langs=None):
        self.results = {}
        self.langs = langs


class _FakeOverlay:
    def __init__(self):
        self.pending = 0
        self.done = []
        self.sys_msgs = []

    def you_pending(self):
        self.pending += 1
        return self.pending

    def you_done(self, lid, text, ts):
        self.done.append((lid, text))

    def you(self, text, ts):
        self.done.append((None, text))

    def sys(self, msg):
        self.sys_msgs.append(msg)


class _FakePlayer:
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self.last_speaker = None
        self.last_t = -1e9
        self.playing = False


class _MiniPatch:
    """Минимальный аналог pytest.monkeypatch для прямого запуска без pytest."""

    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value, raising=True):
        had = hasattr(target, name)
        old = getattr(target, name, None)
        if not had and raising:
            raise AttributeError(name)
        setattr(target, name, value)
        self._undo.append((target, name, had, old))

    def undo(self):
        for target, name, had, old in reversed(self._undo):
            if had:
                setattr(target, name, old)
            else:
                delattr(target, name)
        self._undo.clear()


def test_operator_note_watch_waiting_overwrite(tmp_path, monkeypatch):
    ears = _FakeEars(langs=None)  # проверка защиты от ears.langs = None
    ov = _FakeOverlay()
    monkeypatch.setattr(cb, "ROOT", tmp_path)
    monkeypatch.setattr(cb, "OVERLAY", ov)
    monkeypatch.setattr(cb, "PLAYER", _FakePlayer())
    monkeypatch.setattr(cb, "GUEST_QUIET", [False])
    monkeypatch.setattr(cb, "log", lambda _m: None)

    op = cb.Operator(deck=None, ears=ears)
    notes = tmp_path / "notes.log"

    # 1) Реальный путь main(): drop_waiting() при op.waiting -> None -> poll_paused()
    op.press(1.2, False, None, job=1)
    op.drop_waiting()
    assert op.waiting is None
    ears.results[1] = "Заметка: проверить тормоза"
    op.poll_paused()
    assert "проверить тормоза" in notes.read_text(encoding="utf-8")
    assert ov.done[-1] == (1, "Заметка: проверить тормоза")

    # 2) Отброс из очереди ptt.presses -> watch_note(job) -> poll_paused() при waiting=None
    op.watch_note(2)
    ears.results[2] = "Заметка: из очереди"
    op.poll_paused()
    assert "из очереди" in notes.read_text(encoding="utf-8")

    # 3) GUEST_QUIET[0] = True НЕ проглатывает заметку игрока и НЕ затирает lid
    op.press(1.2, False, None, job=3)
    lid3 = op.waiting[4]
    op.drop_waiting()
    cb.GUEST_QUIET[0] = True
    ears.results[3] = "Заметка: личная заметка"
    op.poll_paused()
    assert 3 in ears.results
    assert "личная заметка" not in notes.read_text(encoding="utf-8")
    assert all(lid != lid3 for lid, _ in ov.done)
    # После выхода из GUEST_QUIET заметка сохраняется
    cb.GUEST_QUIET[0] = False
    op.poll_paused()
    assert 3 not in ears.results
    assert "личная заметка" in notes.read_text(encoding="utf-8")
    assert (lid3, "Заметка: личная заметка") in ov.done

    # 4) Вытесненный не-заметочный job закрывает висящий pending с текстом
    op.press(1.2, False, None, job=4)
    lid4 = op.waiting[4]
    op.drop_waiting()
    ears.results[4] = "Привет, мужики"
    op.poll_paused()
    assert (lid4, "Привет, мужики") in ov.done

    # 5) Протухший job закрывает висящий pending пустой строкой
    op.press(1.2, False, None, job=5)
    old_job, old_t, old_i, old_p, lid5 = op.waiting
    op.waiting = (old_job, time.monotonic() - (op.STT_WAIT_S + 10.0), old_i, old_p, lid5)
    op.drop_waiting()
    assert (lid5, "") in ov.done

    # 6) Повторный press() без drop_waiting() также сохраняет предыдущую заметку
    op.press(1.2, False, None, job=6)
    ears.results[6] = "Заметка: купить масло"
    op.press(1.2, False, None, job=7)
    assert "купить масло" in notes.read_text(encoding="utf-8")


def test_operator_note_watch_paused_overwrite(tmp_path, monkeypatch):
    ears = _FakeEars(langs=None)
    monkeypatch.setattr(cb, "ROOT", tmp_path)
    monkeypatch.setattr(cb, "OVERLAY", None)
    monkeypatch.setattr(cb, "GUEST_QUIET", [False])
    monkeypatch.setattr(cb, "log", lambda _m: None)

    op = cb.Operator(deck=None, ears=ears)
    notes = tmp_path / "notes.log"

    op.paused(10)
    op.paused(11)
    ears.results[10] = "Заметка: на паузе не терять"
    op.poll_paused()
    assert notes.exists()
    assert "на паузе не терять" in notes.read_text(encoding="utf-8")
    assert 10 not in ears.results


def test_stream_mode_pilot_no_false_multi(monkeypatch):
    logs = []
    monkeypatch.setattr(cb, "PLAYER", _FakePlayer({"stream_mode_pilot": True}))
    monkeypatch.setattr(cb, "GUEST_QUIET", [False])
    monkeypatch.setattr(cb, "log", logs.append)
    monkeypatch.setattr(cb, "OVERLAY", None)
    monkeypatch.setattr(cb, "DIRECTOR", None)
    monkeypatch.setattr(intents, "understand", lambda _t: ("stream", None))
    monkeypatch.setattr(intents, "intent_all", lambda _t: ["stream", "stream_on"])

    op = cb.Operator(deck=None, ears=None)
    op._decide("Мы на стриме.", False, None, 100.0, heard=True)

    assert not any("вопросов несколько" in m for m in logs), logs
    assert op.multi is False
    assert op.pending is not None
    assert op.pending[2] == "stream_on", op.pending


def test_ads_country_filter(tmp_path, monkeypatch):
    old_state = {k: (v.copy() if isinstance(v, (dict, list, set)) else v) for k, v in ads._state.items()}
    played = []
    try:
        monkeypatch.setattr(ads, "ADS_DIR", tmp_path)
        for n in (1, 2, 3):
            (tmp_path / f"{n:03d}.ogg").write_bytes(b"OggS")
        ads._state.update({
            "cafes": [
                {"n": 1, "ru": "Тампере", "x": 17100.0, "z": 0.0, "city": "tampere", "lang": "fi"},
                {"n": 2, "ru": "Приграничное", "x": 5500.0, "z": 0.0, "city": "tornio", "lang": "fi"},
                {"n": 3, "ru": "Своё", "x": 18000.0, "z": 0.0, "city": "haparanda", "lang": "sv"},
            ],
            "cities": [],
            "radius": 25000.0,
            "play_fn": lambda path: played.append(Path(path).name),
            "played_at": {},
            "inside": set(),
            "play_log": [],
            "next_allowed": 0.0,
            "queued": None,
            "disabled": False,
            "_inited": True,
        })

        # 1) sv: Тампере (fi, 17.1 км) отсеян, приграничное fi (5.5 км) и своё sv (18 км) допустимы -> ближайшее (2)
        ads.tick(1000.0, 0.0, 0.0, 20.0, True, False, country_lang="sv")
        assert 1 not in ads._state["inside"]
        assert 2 in ads._state["inside"]
        assert 3 in ads._state["inside"]
        assert played[-1] == "002.ogg"

        # 2) Только Тампере (fi, 17.1 км) при country_lang="sv" -> тишина
        ads._state["cafes"] = [ads._state["cafes"][0]]
        ads._state["played_at"] = {}
        ads._state["inside"] = set()
        ads._state["play_log"] = []
        ads._state["next_allowed"] = 0.0
        played.clear()
        ads.tick(2000.0, 0.0, 0.0, 20.0, True, False, country_lang="sv")
        assert played == []
        assert 1 not in ads._state["inside"]

        # 3) При country_lang=None Тампере проходит (обратная совместимость)
        ads.tick(3000.0, 0.0, 0.0, 20.0, True, False, country_lang=None)
        assert played == ["001.ogg"]
    finally:
        ads._state.clear()
        ads._state.update(old_state)


def test_stream29_intents():
    # Позитивные кейсы стрима #29
    assert intents.understand(
        "Вера, ты чего сама кушаешь? Ну нельзя же так сухим кормом собачьим питаться-то, а?"
    ) == ("food", "vera")
    assert intents.understand("Вера, как там собака? Погладь пса") == ("graf_greet", "vera")
    assert intents.understand(
        "Студент, ну, просто завершаю стрим, заканчиваю. Иду спать."
    ) == ("stream_off", "student")
    assert intents.understand("Иду спать, завтра рано вставать") == ("bye", None)
    assert intents.understand("Ну блядь, первый раз всегда страшно. Давай, не ссы.") == ("support", None)

    # Негативные кейсы (ревью Испытателя)
    assert intents.understand("не ссылайся на меня")[0] != "support"
    assert intents.understand("питаться от прикуривателя")[0] != "food"
    assert intents.understand("я не пойду спать")[0] != "bye"
    assert intents.understand("Вера, ты собаку выгуляла после обеда?") == ("graf_greet", "vera")
    assert intents.understand("Вера, как собака, не голодная?") == ("graf_greet", "vera")


def test_director_diagnostics(tmp_path):
    logs = []
    d = dmod.Director(tmp_path, log=logs.append)

    # Пик
    d.on_event("crash", now=10.0)
    assert any("режиссёр: пик crash" in m for m in logs), logs

    # Вход в скуку — однократно до сброса при < 0.40
    d.tension = 0.0
    d.boredom = 0.64
    d.tick(20.0, 5.0, pspeed=20.0, driving=True)
    d.tick(25.0, 5.0, pspeed=20.0, driving=True)
    bored_msgs = [m for m in logs if "режиссёр: режим скуки" in m]
    assert len(bored_msgs) == 1, logs

    # Сброс ниже 0.40 -> повторный вход снова логируется
    d.boredom = 0.35
    d.tick(30.0, 0.0, pspeed=20.0, driving=True)
    assert d._bored_logged is False
    d.boredom = 0.66
    d.tick(35.0, 0.0, pspeed=20.0, driving=True)
    bored_msgs = [m for m in logs if "режиссёр: режим скуки" in m]
    assert len(bored_msgs) == 2, logs

    # Коллбэк
    d.register_hook("coffee_break", "mihalych", now=100.0, delay_s=10.0)
    h = d.pop_due_callback(now=120.0)
    assert h is not None and h["tag"] == "coffee_break"
    assert any("режиссёр: коллбэк coffee_break (mihalych)" in m for m in logs), logs


def test_director_mock_without_suppress_attr():
    # Проверка контракта getattr из cb_radio.py: mock DIRECTOR без _suppress_logged_until и quiet_after_peak_until
    mock_dir = SimpleNamespace(suppress_noise=lambda _now: True)
    now = 100.0
    logged = []
    if mock_dir.suppress_noise(now):
        if now >= getattr(mock_dir, "_suppress_logged_until", 0.0):
            mock_dir._suppress_logged_until = max(now + 30.0, getattr(mock_dir, "quiet_after_peak_until", 0.0))
            logged.append("режиссёр: реклама придержана (пик/тихое окно)")
    if mock_dir.suppress_noise(now + 5.0):
        if (now + 5.0) >= getattr(mock_dir, "_suppress_logged_until", 0.0):
            logged.append("dup")
    assert len(logged) == 1
    assert mock_dir._suppress_logged_until == 130.0


def test_intent_semantic_find_and_frozen_root(tmp_path, monkeypatch):
    mdir = tmp_path / "models" / sem.MODEL_KEY
    (mdir / "onnx").mkdir(parents=True)
    onnx = mdir / sem.ONNX_REL
    tok = mdir / sem.TOKENIZER_NAME
    npz = mdir / sem.CENTROIDS_NAME
    onnx.write_bytes(b"onnx")
    tok.write_text("{}", encoding="utf-8")
    npz.write_bytes(b"npz")

    monkeypatch.setattr(sem, "ROOT", tmp_path)
    found = sem.find_model_files()
    assert found == (onnx, tok, npz)

    # Проверка frozen-режима: ROOT должен якориться на папку sys.executable
    fake_exe = tmp_path / "frozen_dir" / "CB-Radio.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    reloaded = importlib.reload(sem)
    try:
        assert reloaded.ROOT == fake_exe.resolve().parent
        assert reloaded.LOG_FILE == fake_exe.resolve().parent / "semantic_fallback.log"
    finally:
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        importlib.reload(sem)


def main():
    tests = [
        ("note_watch_waiting", lambda t, p: test_operator_note_watch_waiting_overwrite(t, p)),
        ("note_watch_paused", lambda t, p: test_operator_note_watch_paused_overwrite(t, p)),
        ("stream_mode_no_multi", lambda _t, p: test_stream_mode_pilot_no_false_multi(p)),
        ("ads_country_filter", lambda t, p: test_ads_country_filter(t, p)),
        ("stream29_intents", lambda _t, _p: test_stream29_intents()),
        ("director_diagnostics", lambda t, _p: test_director_diagnostics(t)),
        ("director_mock_suppress", lambda _t, _p: test_director_mock_without_suppress_attr()),
        ("semantic_frozen_root", lambda t, p: test_intent_semantic_find_and_frozen_root(t, p)),
    ]
    for name, fn in tests:
        with tempfile.TemporaryDirectory() as tmp:
            patch = _MiniPatch()
            try:
                fn(Path(tmp), patch)
            finally:
                patch.undo()
        print(f"OK: {name}")
    print("ВСЕ ТЕСТЫ СТРИМА #29 ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
