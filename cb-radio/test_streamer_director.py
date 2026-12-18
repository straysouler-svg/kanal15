# -*- coding: utf-8 -*-
"""Юнит-тесты «Режиссёра за кадром» (streamer_director.py) и его вывода в overlay.py.

Без сети, звуковой карты и живых state.json/world_state.json/bonds.json/director_state.json/config.json:
все файлы создаются только во временных каталогах (tempfile.TemporaryDirectory).

  build/venv/Scripts/python.exe -X utf8 cb-radio/test_streamer_director.py
"""
import json
import random
import sys
import tempfile
import wave
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import overlay  # noqa: E402
import streamer_director as sdmod  # noqa: E402

LIVE_NAMES = ("state.json", "bonds.json", "world_state.json", "director_state.json", "config.json")
ITEM_KEYS = {"ping", "intro", "intro_text", "hook", "id", "text", "has_mat"}


def _write_wav(path, sec=0.05, sr=48000):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(sr * sec)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * n)
    return path


def _make_root(tmp):
    """Корень песочницы с «живыми» стейтами-сторожами: модуль обязан их не трогать."""
    root = Path(tmp)
    sentinels = {}
    for name in LIVE_NAMES:
        b = f'{{"sentinel": "{name}"}}\n'.encode("utf-8")
        (root / name).write_bytes(b)
        sentinels[name] = b
    return root, sentinels


def _assert_live_untouched(root, sentinels):
    for name, b in sentinels.items():
        assert (root / name).read_bytes() == b, f"живой файл {name} изменён!"


def _make_bank(root, n_hooks=45, n_intros=3, hook_ext=".ogg", with_audio=True, ping=None):
    """Папка audio/personal_director с hooks_bank.json (+ опционально файлами звука)."""
    d = Path(root) / "audio" / "personal_director"
    d.mkdir(parents=True, exist_ok=True)
    intros = [{"id": f"intro_{i:02d}", "file": f"intro_{i:02d}", "text": f"Вступление {i}"}
              for i in range(1, n_intros + 1)]
    hooks = [{"id": i, "file": f"hook_{i:02d}", "text": f"Текст хука {i}!", "has_mat": (i % 2 == 1)}
             for i in range(1, n_hooks + 1)]
    (d / "hooks_bank.json").write_text(
        json.dumps({"intros": intros, "hooks": hooks}, ensure_ascii=False), encoding="utf-8")
    if with_audio:
        for h in hooks:
            p = d / (h["file"] + hook_ext)
            if hook_ext == ".wav":
                _write_wav(p)
            else:
                p.write_bytes(b"OggS-test-audio")
        for it in intros:
            p = d / (it["file"] + hook_ext)
            if hook_ext == ".wav":
                _write_wav(p)
            else:
                p.write_bytes(b"OggS-test-intro")
    if ping == "wav":
        _write_wav(d / "intercom_ping.wav")
    elif ping == "ogg":
        (d / "intercom_ping.ogg").write_bytes(b"OggS-ping")
    return d, intros, hooks


# ---------------------------------------------------------------- 1) деградация и тишина без данных
def test_degradation_without_bank_or_audio():
    # 1a. Публичная neutral-сборка: папки personal_director нет вообще — полная тишина, даже с log()
    with tempfile.TemporaryDirectory() as tmp:
        root, sentinels = _make_root(tmp)
        logs = []
        sd = sdmod.StreamerDirector(root, cfg=None, log=logs.append)
        assert sd.available() is False
        assert sd.on_stream_toggle(True, 100.0) is not None
        nt = sd.next_at
        assert sd.pop_ready(nt + 1, stream_on=True, driving=True, busy=False, suppressed=False) is None
        assert sd.trigger_now(500.0) is None
        assert logs == [], f"лог в публичной сборке не пуст: {logs}"
        assert not sd.state_path.exists(), "без данных не должен создавать state json"
        _assert_live_untouched(root, sentinels)

    # 1b. hooks_bank.json есть, но ни одного .ogg/.wav (состояние до рендера озвучки) -> available() == False
    with tempfile.TemporaryDirectory() as tmp:
        root, sentinels = _make_root(tmp)
        _make_bank(root, with_audio=False)
        logs = []
        sd = sdmod.StreamerDirector(root, cfg=None, log=logs.append)
        assert sd.available() is False
        sd.on_stream_toggle(True, 0.0)
        assert sd.pop_ready(1e9, stream_on=True, driving=True, busy=False, suppressed=False) is None
        assert sd.trigger_now(1e9) is None
        assert logs == [] and not sd.state_path.exists()
        _assert_live_untouched(root, sentinels)

        # аудио появляется позже (параллельный рендер) — available() сам становится True
        d = root / "audio" / "personal_director"
        (d / "hook_07.ogg").write_bytes(b"OggS-late")
        assert sd.available() is True
        item = sd.pop_ready(1e9, stream_on=True, driving=True, busy=False, suppressed=False)
        assert item is not None and item["id"] == 7 and item["hook"] == d / "hook_07.ogg"
        # хук без файла не выбирается, только реально существующий hook_07
        for _ in range(5):
            it = sd.trigger_now(1e9 + 10)
            assert it is not None and it["id"] == 7

    # 1c. битый hooks_bank.json и файл с расширением в поле file
    with tempfile.TemporaryDirectory() as tmp:
        root, _ = _make_root(tmp)
        d = root / "audio" / "personal_director"
        d.mkdir(parents=True)
        (d / "hooks_bank.json").write_text("{сломанный json", encoding="utf-8")
        logs = []
        sd = sdmod.StreamerDirector(root, log=logs.append)
        assert sd.available() is False and sd.trigger_now(0.0) is None
        assert logs == []

        _make_bank(root, n_hooks=2, n_intros=0)
        # поле file с явным .wav — тоже находится
        bank = json.loads((d / "hooks_bank.json").read_text(encoding="utf-8"))
        bank["hooks"][0]["file"] = "hook_01.wav"
        (d / "hooks_bank.json").write_text(json.dumps(bank, ensure_ascii=False), encoding="utf-8")
        sd2 = sdmod.StreamerDirector(root)
        assert sd2.available() is True
    print("1) Деградация без папки/банка/аудио (neutral молчит, поздний рендер подхватывается): OK")


# ---------------------------------------------------------------- 2) STREAM_ON=False, busy/driving/suppressed ждут
def test_stream_off_and_gates():
    with tempfile.TemporaryDirectory() as tmp:
        root, sentinels = _make_root(tmp)
        _make_bank(root, ping="wav")
        cfg = {"streamer_director_first_s": [10, 20],
               "streamer_director_min_s": 50, "streamer_director_max_s": 80}
        random.seed(2026)
        sd = sdmod.StreamerDirector(root, cfg)

        # next_at не назначен (стрим ещё не включался) — молчим даже при stream_on=True
        assert sd.next_at is None
        assert sd.pop_ready(1e9, stream_on=True, driving=True, busy=False, suppressed=False) is None

        # дефолтный first_s = [240, 360] на отдельном экземпляре без cfg
        sd_def = sdmod.StreamerDirector(root)
        sd_def.on_stream_toggle(True, 1000.0)
        assert 1240.0 <= sd_def.next_at <= 1360.0

        # on_stream_toggle(True) ставит next_at в now + uniform(first_s), on_stream_toggle(False) сбрасывает
        sd.on_stream_toggle(True, 100.0)
        assert 110.0 <= sd.next_at <= 120.0
        sd.on_stream_toggle(False, 105.0)
        assert sd.next_at is None

        # повторный вкл + STREAM_ON=False в pop_ready — молчит, used пуст, state не пишется
        sd.on_stream_toggle(True, 200.0)
        nt = sd.next_at
        assert sd.pop_ready(nt + 999, stream_on=False, driving=True, busy=False, suppressed=False) is None
        assert sd.used == set() and not sd.state_path.exists()

        # до next_at — рано; флаги busy / driving=False / suppressed=True держат хук, не сдвигая таймер
        assert sd.pop_ready(nt - 0.01, stream_on=True, driving=True, busy=False, suppressed=False) is None
        for kw in ({"busy": True}, {"driving": False}, {"suppressed": True}):
            args = {"stream_on": True, "driving": True, "busy": False, "suppressed": False}
            args.update(kw)
            assert sd.pop_ready(nt, **args) is None
            assert sd.next_at == nt, f"next_at сдвинулся на заблокированном тике {kw}"
            assert sd.used == set() and not sd.state_path.exists()

        # suppress_noise отпустило — тот же next_at срабатывает, интервал [min_s, max_s], state сохранён
        item = sd.pop_ready(nt, stream_on=True, driving=True, busy=False, suppressed=False)
        assert item is not None and item["ping"] is not None and item["ping"].name == "intercom_ping.wav"
        assert nt + 50.0 <= sd.next_at <= nt + 80.0
        assert len(sd.used) == 1 and sd.state_path.is_file()

        # trigger_now — ручной вызов в обход таймера и режима стрима; used подхватывается с диска
        sd_manual = sdmod.StreamerDirector(root, cfg)
        assert sd_manual.next_at is None and sd_manual.used == {item["id"]}
        it_man = sd_manual.trigger_now(123.0)
        assert it_man is not None and it_man["id"] != item["id"]
        assert isinstance(it_man["hook"], Path) and it_man["hook"].is_file()

        _assert_live_untouched(root, sentinels)
    print("2) STREAM_ON=False молчит; suppress_noise/busy/не-езда ждут без сгорания next_at: OK")


# ---------------------------------------------------------------- 3) цикл 45 без повторов, сброс, state json
def test_full_cycle_45_reset_and_state_file():
    with tempfile.TemporaryDirectory() as tmp:
        root, sentinels = _make_root(tmp)
        d, intros, _ = _make_bank(root, n_hooks=45, n_intros=6, hook_ext=".ogg", ping="ogg")
        intro_text_by_stem = {i["file"]: i["text"] for i in intros}
        cfg = {"streamer_director_min_s": 420, "streamer_director_max_s": 660}

        real_save = sdmod.json_store.save_json
        saved_paths = []

        def spy_save(path, obj, **kw):
            saved_paths.append(Path(path))
            return real_save(path, obj, **kw)

        sdmod.json_store.save_json = spy_save
        old_rng = random.getstate()
        random.seed(777)
        try:
            sd = sdmod.StreamerDirector(root, cfg)
            sd.on_stream_toggle(True, 10_000.0)
            now = sd.next_at
            ids1, prev_intro, last_id = [], None, None

            for step in range(45):
                item = sd.pop_ready(now, stream_on=True, driving=True, busy=False, suppressed=False)
                assert item is not None, f"шаг {step}: хук не выдан при due next_at"
                assert set(item.keys()) == ITEM_KEYS, f"ключи item: {sorted(item)}"
                assert isinstance(item["hook"], Path) and item["hook"].is_file()
                assert item["hook"].name == f"hook_{item['id']:02d}.ogg"
                assert item["id"] not in ids1, f"повтор хука {item['id']} внутри цикла из 45"
                ids1.append(item["id"])
                last_id = item["id"]
                assert item["text"] == f"Текст хука {item['id']}!"
                assert item["has_mat"] == (item["id"] % 2 == 1)
                assert item["ping"] is not None and item["ping"].name == "intercom_ping.ogg"
                assert item["intro"] is not None and item["intro"].is_file()
                assert item["intro_text"] == intro_text_by_stem[item["intro"].stem]
                if prev_intro is not None:
                    assert item["intro"].stem != prev_intro, "вступление повторилось подряд"
                prev_intro = item["intro"].stem

                # строка журнала — точный формат [HOOK_PROMPT]
                want_log = (f'[HOOK_PROMPT] #{item["id"]:02d} '
                            f'mat={"yes" if item["has_mat"] else "no"} text="{item["text"]}"')
                assert sd.format_log_line(item) == want_log

                # next_at пересчитан в [min_s, max_s]; до него pop_ready молчит и used не меняет
                old_nt = sd.next_at
                assert now + 420.0 <= old_nt <= now + 660.0
                assert sd.pop_ready(old_nt - 0.01, stream_on=True, driving=True,
                                    busy=False, suppressed=False) is None
                assert sd.next_at == old_nt and len(sd.used) == step + 1

                st_on_disk = json.loads(sd.state_path.read_text(encoding="utf-8"))
                assert set(st_on_disk["used"]) == set(sd.used) and len(st_on_disk["used"]) == step + 1
                now = old_nt

            assert len(ids1) == 45 and set(ids1) == set(range(1, 46))
            # атомарность json_store: после 2-й и далее записей рядом лежит валидный .bak
            bak = sd.state_path.with_name(sd.state_path.name + ".bak")
            assert bak.is_file() and isinstance(json.loads(bak.read_text(encoding="utf-8")), dict)

            # 46-й хук — сброс used и НЕ тот же хук, что последним (last_id)
            item46 = sd.pop_ready(now, stream_on=True, driving=True, busy=False, suppressed=False)
            assert item46 is not None and item46["id"] != last_id
            assert len(sd.used) == 1 and sd.used == {item46["id"]}
            st_after_reset = json.loads(sd.state_path.read_text(encoding="utf-8"))
            assert st_after_reset["used"] == [item46["id"]]

            # персистентность между рестартами: новый экземпляр знает used и добирает остаток цикла без повтора
            sd_re = sdmod.StreamerDirector(root, cfg)
            assert sd_re.used == {item46["id"]} and sd_re.last_id == item46["id"]
            ids2 = [item46["id"]]
            for _ in range(44):
                it = sd_re.trigger_now(50_000.0)
                assert it is not None and it["id"] not in ids2
                ids2.append(it["id"])
            assert set(ids2) == set(range(1, 46))
        finally:
            sdmod.json_store.save_json = real_save
            random.setstate(old_rng)

        assert saved_paths and all(p.name == "streamer_director_state.json" for p in saved_paths)
        leftovers = [p.name for p in root.iterdir()
                     if p.name.startswith("streamer_director_state.json.")
                     and not p.name.endswith(".bak")]
        assert not leftovers, f"временные файлы json_store остались: {leftovers}"
        _assert_live_untouched(root, sentinels)

    # ручной trigger_now отдельно: 45 вызовов подряд без таймера -> все 45, 46-й сбрасывает used != last
    with tempfile.TemporaryDirectory() as tmp:
        root, _ = _make_root(tmp)
        _make_bank(root, n_hooks=45, n_intros=0, hook_ext=".wav", ping=None)
        sd = sdmod.StreamerDirector(root, {"streamer_director_first_s": [100, 100]})
        old_rng2 = random.getstate()
        try:
            random.seed(99)
            got = [sd.trigger_now(0.0)["id"] for _ in range(45)]
        finally:
            random.setstate(old_rng2)
        assert len(set(got)) == 45 and set(got) == set(range(1, 46))
        it46 = sd.trigger_now(0.0)
        assert it46 is not None and it46["id"] != got[-1] and len(sd.used) == 1
        # без intro и без ping — поля None / пустая строка, без ошибок
        assert it46["ping"] is None and it46["intro"] is None and it46["intro_text"] == ""
        # on_stream_toggle(False) после trigger_now сбрасывает только next_at, used сохраняется
        sd.on_stream_toggle(False, 0.0)
        assert sd.next_at is None and len(sd.used) == 1

    # точная проверка форматной строки вручную (границы 1 и 45, mat yes/no)
    sd_fmt = sdmod.StreamerDirector(Path("__nonexistent_root_for_format_only__"))
    assert sd_fmt.format_log_line({"id": 1, "has_mat": True, "text": "Раз"}) == \
        '[HOOK_PROMPT] #01 mat=yes text="Раз"'
    assert sd_fmt.format_log_line({"id": 45, "has_mat": False, "text": "Сорок пять"}) == \
        '[HOOK_PROMPT] #45 mat=no text="Сорок пять"'
    print("3) Полный цикл 45 хуков без повторов, сброс без last_id, state.json/.bak, [HOOK_PROMPT]: OK")


# ---------------------------------------------------------------- 4) overlay.director() и CSS/JS
def test_overlay_director():
    old_lines = deque(overlay.STATE["lines"], maxlen=overlay.STATE["lines"].maxlen)
    old_hist = deque(overlay.STATE["history"], maxlen=overlay.STATE["history"].maxlen)
    old_seq = overlay.STATE["seq"]
    old_journal = overlay.JOURNAL[0]
    try:
        overlay.JOURNAL[0] = None
        overlay.director(7, "Пошли нахрен, друзья", has_mat=True, dur=14.0)
        l1 = overlay.STATE["lines"][-1]
        assert l1["who"] == "Режиссёр (за кадром)"
        assert l1["kind"] == "director"
        assert l1["text"] == "#07: Пошли нахрен, друзья [чистый дубль для YT!]"
        assert l1["d"] == 14.0
        assert any(x is l1 for x in overlay.STATE["history"])

        overlay.director(12, "Виртуальные дальнобойщики", has_mat=False, dur=14.0)
        l2 = overlay.STATE["lines"][-1]
        assert l2["text"] == "#12: Виртуальные дальнобойщики"   # без suffix про чистый дубль
        assert l2["kind"] == "director" and l2["d"] == 14.0

        overlay.director(3, "По умолчанию без мата")   # дефолты has_mat=False, dur=14.0
        l3 = overlay.STATE["lines"][-1]
        assert l3["text"] == "#03: По умолчанию без мата" and l3["d"] == 14.0
        assert overlay.STATE["history"][-1] is l3
    finally:
        with overlay._lock:
            overlay.STATE["lines"] = old_lines
            overlay.STATE["history"] = old_hist
            overlay.STATE["seq"] = old_seq
        overlay.JOURNAL[0] = old_journal

    page = overlay.PAGE
    for marker in (
        ".line.director .who{color:#ffd166}",
        "#cue.director .pill{border:2px solid #ffd166;box-shadow:0 0 18px rgba(255,209,102,.35)}",
        "#cue.director .tag{color:#ffd166}",
        "cur.kind==='director'",
        "l.kind==='director'&&l.d",
        "Math.max(12,l.d)",
    ):
        assert marker in page, f"в overlay.PAGE нет фрагмента {marker!r}"
    print("4) overlay.director(has_mat=True/False) + CSS/JS подсветка и dwell: OK")


# ---------------------------------------------------------------- 5) cfg, manifest, хуки в монолите
def test_cfg_manifest_and_cb_radio_wiring():
    import cb_radio as cb
    assert cb.DEFAULT_CFG["streamer_director_pilot"] is False
    assert cb.DEFAULT_CFG["streamer_director_first_s"] == [240, 360]
    assert cb.DEFAULT_CFG["streamer_director_min_s"] == 420
    assert cb.DEFAULT_CFG["streamer_director_max_s"] == 660
    # старые пилоты и константы не задеты
    assert cb.DEFAULT_CFG["director_pilot"] is False
    assert cb.DEFAULT_CFG["return_back_pilot"] is False

    manifest = json.loads((HERE / "runtime_modules.json").read_text(encoding="utf-8"))
    assert "streamer_director" in manifest["root"]
    assert "streamer_director" not in manifest["tools"]

    src = (HERE / "cb_radio.py").read_text(encoding="utf-8")
    for frag in (
        "streamer_director.StreamerDirector(ROOT, cfg, log=log)",
        "stream_dir.on_stream_toggle(STREAM_ON[0], now)",
        "sd_item = stream_dir.pop_ready(now, stream_on=STREAM_ON[0], driving=(st == \"driving\"), busy=False, suppressed=bool(DIRECTOR and cfg.get(\"director_pilot\") and DIRECTOR.suppress_noise(now)))",
        "OVERLAY.director(sd_item[\"id\"], sd_item[\"text\"], sd_item[\"has_mat\"], dur=14.0)",
        "log(stream_dir.format_log_line(sd_item))",
        "next_at = max(next_at, driving_s + 25)",
    ):
        assert frag in src, f"в cb_radio.py не найден хук {frag!r}"
    print("5) DEFAULT_CFG (pilot=False), runtime_modules.json, хуки cb_radio.py: OK")


def main():
    test_degradation_without_bank_or_audio()
    test_stream_off_and_gates()
    test_full_cycle_45_reset_and_state_file()
    test_overlay_director()
    test_cfg_manifest_and_cb_radio_wiring()
    print("ВСЕ ТЕСТЫ STREAMER_DIRECTOR ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
