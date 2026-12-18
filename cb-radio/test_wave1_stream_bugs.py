# -*- coding: utf-8 -*-
"""Юнит-тесты волны «стримы #25–#27» (16.12) — без сети и звука. Моки модулей cb_radio/streampeek,
живые state.json/viewers_state.json/bonds.json не трогаем (временные файлы + восстановление глобалов).

1)  #25.1 фолбэк-колода Deck.draw не обходил BONDS.lv_ok (stas/24 со lvm:0 звучал при дружбе 126)
2)  #25.2 buh_q не перебивает рекламу: ads.is_playing() — флаг активного звука рекламы
3)  #25.3 первые слоты опросов _net_worker — относительно старта воркера, не абсолютные константы
4)  #25.5 лог streambot/ru с именем WAV + дефолты stream_banter 150/240 (DEFAULT_CFG и config.json)
5)  #26.1 ночь на средних широтах не раньше 19:00 (16:59 в Польше — день), Крайний Север без зажима
6)  #26.2 «какой породы Граф?» -> graf_greet/vera
7)  #26.3 _troll_pick без двух одинаковых wav подряд (TROLL_LAST)
8)  #26.8 «размер груди/бюста» — viewer/troll, «в груди колет» — не troll
9)  #27.1 _fetch логирует причину None; buh/stream_greet без «вас очень много» при 0/None зрителях
10) #27.3 бытовое «камеры» («не будешь беспокоиться», «веб-камера») — не пост полиции
11) ревью gpt-6.3-astra (CRITICAL): main() держит безусловный import ads — buh_q без UnboundLocalError
    при ads_pilot=False; «Не переживай, впереди полиция» — НЕ бытовое (пост полиции ставим)
12) ревью (MINOR): ads._play_gen — опоздавший таймер окончания новую рекламу не глушит
13) ревью (MINOR): _troll_pick без тематического совпадения читает TROLL_LAST (lineof убран)

  py -3 -m pyflakes cb-radio/test_wave1_stream_bugs.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_wave1_stream_bugs.py
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ads  # noqa: E402
import cb_radio as cb  # noqa: E402
import intents  # noqa: E402
import streamchat  # noqa: E402
import streampeek  # noqa: E402
import world as world_mod  # noqa: E402


# ---------------------------------------------------------------- 1) #25.1 Deck lv_ok
def test_deck_fallback_respects_lv_ok():
    """Фолбэк-ветка draw() (else после if cands:) фильтрует BONDS.lv_ok — личные реплики
    (lvm) не звучат без дружбы, как в ветках выше/ниже."""
    old_state, old_bonds, old_all = cb.STATE_FILE, cb.BONDS, cb.all_phrases
    tmp = Path(tempfile.mkdtemp())
    cb.STATE_FILE = tmp / "state.json"

    class FakeBonds:
        def lv_ok(self, actor, item):
            return item != "stas/24"          # личная (lvm) реплика stas/24 — только с дружбой

        def level(self, a):
            return 1

        def calls_by_name(self, p):
            return False

        def weight(self, a, p):
            return 1.0

    try:
        cb.BONDS = FakeBonds()
        cb.all_phrases = lambda: ["stas/24", "stas/25"]
        # strict-окно закрыто целиком: оба пункта от последнего голоса (stas). Не-strict их
        # пропускает — код идёт по else-фолбэку; stas/24 — личная (lvm) реплика: lv_ok False
        st = {"left": ["stas/24", "stas/25"], "last": "stas/99", "history": []}
        roles = {"stas": {"greet": set(), "signoff": set()}}
        deck = cb.Deck()
        deck.roles = roles
        deck.allowed = None
        deck.st = dict(st, left=list(st["left"]))
        pick = deck.draw()
        assert pick == "stas/25", f"ожидали stas/25 (stas/24 без lv_ok), получили {pick!r}"
        # контроль: без BONDS фолбэк берёт первый подходящий — stas/24
        cb.BONDS = None
        deck2 = cb.Deck()
        deck2.roles = roles
        deck2.allowed = None
        deck2.st = dict(st, left=list(st["left"]))
        got2 = deck2.draw()
        assert got2 == "stas/24", got2
    finally:
        cb.STATE_FILE, cb.BONDS, cb.all_phrases = old_state, old_bonds, old_all
    print("1) deck-фолбэк чтит BONDS.lv_ok (stas/24 пропущен): OK")


# ---------------------------------------------------------------- 2) #25.2 ads.is_playing
def test_ads_is_playing():
    """Флаг активной рекламы: buh_q главного цикла ждёт, пока is_playing() True."""
    old = ads._state["_playing"]
    try:
        ads._state["_playing"] = False
        assert ads.is_playing() is False
        ads._state["_playing"] = True
        assert ads.is_playing() is True
        ads._state["_playing"] = False
        assert ads.is_playing() is False
    finally:
        ads._state["_playing"] = old
    print("2) ads.is_playing(): флаг рекламы buh не перебивает: OK")


# ---------------------------------------------------------------- 3) #25.3 первые опросы
def test_net_first_polls_relative():
    """Слоты первых опросов строго больше t0 (было: абсолютные 60.0/90.0/... — на аптайме
    Windows monotonic() в тысячах секунд залп срабатывал до session_start)."""
    t0 = 123456.0                      # правдоподобный monotonic (uptime, Windows)
    nxt = cb._net_first_polls(t0)
    assert set(nxt) == {"viewers", "chat", "subs", "sc", "pitch", "don"}, nxt
    assert all(v > t0 for v in nxt.values()), nxt
    assert nxt["viewers"] == t0 + 60.0 and nxt["chat"] == t0 + 90.0
    assert nxt["subs"] == t0 + 120.0 and nxt["sc"] == t0 + 150.0
    assert nxt["pitch"] == t0 + 200.0 and nxt["don"] == t0 + 60.0
    # session_start (фронт режима стрима) перезаписывает слоты той же схемой — до них тики не бьют
    assert all(v > t0 for v in cb._net_first_polls(t0 + 30.0).values())
    print("3) _net_first_polls: опросы относительно старта воркера (не абсолютные константы): OK")


# ---------------------------------------------------------------- 4) #25.5 streambot-лог + бантер
def test_streambot_log_and_banter_defaults():
    """_streambot_line пишет в лог имя WAV; дефолты stream_banter 150/240 в DEFAULT_CFG и config.json."""
    old_pool, old_player, old_log = cb.reaction_pool, cb.PLAYER, cb.log
    old_used, old_last = cb.STREAMBOT_USED, cb.STREAMBOT_LAST
    logs = []

    class FakePlayer:
        def file(self, path, actor=None):
            return "ok"

    try:
        cb.reaction_pool = lambda g, k: [("x_ru", Path("/r/streambot/ru/07.wav"))]
        cb.PLAYER = FakePlayer()
        cb.log = logs.append
        cb.STREAMBOT_USED = set()
        cb.STREAMBOT_LAST = [None]
        assert cb._streambot_line() is True
        assert any("07.wav" in m for m in logs), logs
    finally:
        cb.reaction_pool, cb.PLAYER, cb.log = old_pool, old_player, old_log
        cb.STREAMBOT_USED, cb.STREAMBOT_LAST = old_used, old_last
    assert cb.DEFAULT_CFG["stream_banter_min_s"] == 150, cb.DEFAULT_CFG["stream_banter_min_s"]
    assert cb.DEFAULT_CFG["stream_banter_max_s"] == 240, cb.DEFAULT_CFG["stream_banter_max_s"]
    live = json.loads((HERE / "config.json").read_text(encoding="utf-8-sig"))
    assert live["stream_banter_min_s"] == 150 and live["stream_banter_max_s"] == 240, \
        (live["stream_banter_min_s"], live["stream_banter_max_s"])
    print("4) streambot-лог с именем WAV + stream_banter 150/240 (DEFAULT_CFG и config.json): OK")


# ---------------------------------------------------------------- 5) #26.1 ночь/день
def test_night_at_midlat_floor():
    """Средние широты: ночь не раньше 18:30+сумерки (16:59 в Польше — день, 22:00 — ночь).
    Крайний Север (Исландия) без зажима: зимой в 8:00 ночь, летом в 8:00 день; полдень — день всегда."""
    W = world_mod.World
    z_pol, z_ice = -12250.0, -105000.0           # ~51°N (Польша), ~63.8°N (Исландия)
    assert W._lat_of(z_pol) < 60.0 < W._lat_of(z_ice)
    assert W.night_at(16 * 60 + 59, z_pol) is False      # инцидент #26: в игре ещё светло
    assert W.night_at(22 * 60, z_pol) is True
    winter = W._sun_hours(W._lat_of(z_ice), 350)[0] > 8.0    # декабрьская геометрия: рассвет позже 8
    if winter:
        assert W.night_at(8 * 60, z_ice) is True         # тест 22.11 (Исландия зимой в 8:00)
        assert W.night_at(15 * 60, z_ice) is True        # Крайний Север без зажима заката
    else:
        assert W.night_at(8 * 60, z_ice) is False        # летом в 8:00 на севере светло
    assert W.night_at(12 * 60, z_ice) is False           # полдень — день круглый год
    for z in (-500000.0, 500000.0):                      # экстремальные z: без исключений (регрессия)
        for gm in (0.0, 600.0, 1439.0):
            assert isinstance(W.night_at(gm, z), bool)
    print("5) night_at: средние широты — ночь не раньше 19:00; Исландия (≥60°) без зажима: OK")


# ---------------------------------------------------------------- 6) #26.2 порода Графа
def test_graf_breed_questions():
    """Вопросы о породе Графа/собаки Кинологу -> ('graf_greet', 'vera'), не player/dunno."""
    for t in ("Кинолог, какой породы Граф?", "какая порода у Графа", "Кинолог, что за порода у собаки?"):
        assert intents.understand(t) == ("graf_greet", "vera"), (t, intents.understand(t))
    print("6) «какой породы Граф?» -> graf_greet/vera: OK")


# ---------------------------------------------------------------- 7) #26.3 дедуп troll
def test_troll_pick_no_repeat():
    """Два одинаковых тролл-вопроса подряд не дают одну и ту же wav (TROLL_LAST); пул из одного
    файла — повтор разрешён."""
    old_pool, old_txt, old_last = cb.reaction_pool, cb._troll_texts, cb.TROLL_LAST
    try:
        cb.reaction_pool = lambda g, k: [("petrovna", Path("/r/viewer/troll/01.wav")),
                                         ("petrovna", Path("/r/viewer/troll/02.wav"))]
        cb._troll_texts = lambda: ["трезвый ли ты за рулём", "как успеешь на свадьбу"]
        cb.TROLL_LAST = {}
        p1 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        p2 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        p3 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        assert p1[1].name == "01.wav", p1
        assert p2[1].name == "02.wav", p2          # не повторяем последнюю
        assert p3[1].name == "01.wav", p3          # после смены — можно снова
        assert cb.TROLL_LAST["petrovna"].endswith("01.wav")
        cb.reaction_pool = lambda g, k: [("petrovna", Path("/r/viewer/troll/01.wav"))]
        p4 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        p5 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        assert p4[1] == p5[1], (p4, p5)            # один файл в пуле — повтор разрешён
    finally:
        cb.reaction_pool, cb._troll_texts, cb.TROLL_LAST = old_pool, old_txt, old_last
    print("7) _troll_pick: две одинаковые wav подряд нет; пул из 1 файла — повтор ок: OK")


# ---------------------------------------------------------------- 8) #26.8 тролл-классификатор
def test_viewer_troll_breast_size():
    """«размер груди/бюста», «сиськи», «лифчик» — troll; «в груди колет» — не troll."""
    assert streamchat.classify_viewer_kind("Петровна, какой у тебя размер груди?") == "troll"
    assert streamchat.classify_viewer_kind("какой размер бюста") == "troll"
    assert streamchat.classify_viewer_kind("покажи сиськи") == "troll"
    assert streamchat.classify_viewer_kind("надела лифчик?") == "troll"
    assert streamchat.classify_viewer_kind("Петровна, в груди колет") is None
    assert streamchat.classify_viewer_kind("Петровна, ты одета?") == "troll"      # регрессия
    print("8) «размер груди/бюста» — troll; «в груди колет» — мимо: OK")


# ---------------------------------------------------------------- 9) #27.1 fetch-диагностика + greet
class _Resp:
    def __init__(self, d):
        self.d = d

    def read(self):
        return json.dumps(self.d).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_fail_diagnostics():
    """_fetch логирует конкретную причину None через _fail_log (не молчаливый return None)."""
    old_token, old_urlopen = streampeek._token, streampeek.urllib.request.urlopen
    old_fail = streampeek._last_fail_log
    logs = []
    try:
        streampeek._token = lambda log: ("TOK", None)

        streampeek._last_fail_log = 0.0
        streampeek.urllib.request.urlopen = \
            lambda req, timeout=30: _Resp({"items": []}) if "liveBroadcasts" in req.full_url \
            else _Resp({"items": []})
        assert streampeek._fetch(logs.append) is None
        assert any("активного эфира нет" in m for m in logs), logs

        logs.clear()
        streampeek._last_fail_log = 0.0
        streampeek.urllib.request.urlopen = \
            lambda req, timeout=30: _Resp({"items": [{"id": "V1"}]}) if "liveBroadcasts" in req.full_url \
            else _Resp({"items": [{"liveStreamingDetails": {}}]})
        assert streampeek._fetch(logs.append) is None
        assert any("нет concurrentViewers" in m for m in logs), logs

        logs.clear()
        streampeek._last_fail_log = 0.0
        streampeek.urllib.request.urlopen = \
            lambda req, timeout=30: _Resp({"items": [{"id": "V1"}]}) if "liveBroadcasts" in req.full_url \
            else _Resp({"items": []})
        assert streampeek._fetch(logs.append) is None
        assert any("videos.list пуст" in m for m in logs), logs
    finally:
        streampeek._token, streampeek.urllib.request.urlopen = old_token, old_urlopen
        streampeek._last_fail_log = old_fail
    print("9) _fetch: причины None (нет эфира / нет concurrentViewers / пустой videos) в логе: OK")


def test_stream_greet_no_crowd_at_zero_viewers():
    """buh/stream_greet при зрителях 0/None — без реплик «вас очень много» (остаются другие);
    при живых зрителях пул полный; пустой greet-пул — generic."""
    old_pool, old_load, old_sp = cb.reaction_pool, cb.load_phrases, cb.streampeek.load_state
    try:
        texts = json.loads((HERE / "phrases" / "level3_eleven.json").read_text(encoding="utf-8"))
        greet = texts["reactions"]["buh"]["stream_greet"]
        cb.load_phrases = lambda: {"reactions": {"buh": {"stream_greet": greet}}}
        pool7 = [("buh", Path(f"/r/buh/stream_greet/{i:02d}.wav")) for i in range(1, len(greet) + 1)]
        generic = [("buh", Path("/r/buh/generic/01.wav"))]
        cb.reaction_pool = lambda g, k: pool7 if (g, k) == ("buh", "stream_greet") else generic
        for viewers in (None, 0):
            cb.streampeek.load_state = lambda viewers=viewers: {"viewers": viewers}
            got = cb._buh_pool("stream_greet")
            assert len(got) == len(greet) - 2, (viewers, got)   # 2 «толпы» выкинуты
            assert all("01.wav" not in x[1].name and "04.wav" not in x[1].name for x in got), got
        cb.streampeek.load_state = lambda: {"viewers": 12}
        assert len(cb._buh_pool("stream_greet")) == len(greet)
        cb.reaction_pool = lambda g, k: [] if k == "stream_greet" else generic
        cb.streampeek.load_state = lambda: {"viewers": None}
        assert cb._buh_pool("stream_greet") == generic
        # контроль дедупа buh (регрессия): обычный kind — пул как есть
        cb.reaction_pool = lambda g, k: pool7 if (g, k) == ("buh", "stream_greet") else generic
        assert cb._buh_pool("chat") == generic
    finally:
        cb.reaction_pool, cb.load_phrases, cb.streampeek.load_state = old_pool, old_load, old_sp
    print("9b) stream_greet: 0/None зрителей — без «вас очень много»; зрители есть — полный пул: OK")


# ---------------------------------------------------------------- 10) #27.3 бытовые «камеры»
def test_police_bytovoe_guard():
    """«не будешь беспокоиться за камеры» / «веб-камера» — бытовой контекст (без поста полиции);
    дорожные формы — не трогаем."""
    assert cb._police_bytovoe("не будешь беспокоиться за камеры") is True
    assert cb._police_bytovoe("веб-камера не работает") is True
    assert cb._police_bytovoe("не переживай, там камеры") is True
    assert cb._police_bytovoe("Да понатыкано камер на каждом километре.") is False
    assert cb._police_bytovoe("впереди камеры, тормози") is False
    assert cb._police_bytovoe("Проехал ментов, будьте осторожны.") is False
    assert cb._police_bytovoe("Камертон зазвенел") is False
    # ревью gpt-6.3-astra (MINOR): настоящее предупреждение о полиции — не «бытовое» (пост ставим)
    assert cb._police_bytovoe("Не переживай, впереди полиция!") is False
    assert cb._police_bytovoe("не переживай, впереди менты") is False
    assert cb._police_bytovoe("не переживай, впереди полиция и камеры") is False
    # интенты: обязательные формы — без изменений
    assert intents.understand("Да понатыкано камер на каждом километре.")[0] == "police"
    assert intents.understand("Камертон зазвенел")[0] is None
    print("10) бытовое «камеры» — не пост полиции; «не переживай, впереди полиция» — регрессия ок: OK")


# ------------------------------------------------- 11) CRITICAL: import ads в main()
def test_main_imports_ads_unconditionally():
    """ads_pilot=False (публичный дефолт): ads обязан быть привязан в main() до главного цикла —
    иначе непустой buh_q ловит UnboundLocalError каждую секунду (ревью gpt-6.3-astra, CRITICAL).
    Проверка AST: безусловный import ads в теле main() + якорь ads.is_playing()."""
    import ast
    src = (HERE / "cb_radio.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    main_fn = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "main")
    top_imports = {a.name for n in main_fn.body if isinstance(n, ast.Import) for a in n.names}
    assert "ads" in top_imports, "main() должен делать безусловный import ads до главного цикла"
    hits = [n for n in ast.walk(main_fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "is_playing" and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "ads"]
    assert hits, "в main() должен остаться вызов ads.is_playing() (buh_q)"
    print("11) main(): безусловный import ads — UnboundLocalError при ads_pilot=False исключён: OK")


# ------------------------------------------------- 12) MINOR: поколение _play_gen
def test_ads_play_gen_guard():
    """Таймер окончания ПРОШЛОЙ рекламы (после stop() или нового эфира) не сбрасывает _playing
    новой (ревью gpt-6.3-astra, MINOR). Timer подменяем фейком — звук и ожидание не нужны."""
    old_playing, old_gen, old_timer = ads._state["_playing"], ads._state["_play_gen"], ads.threading.Timer
    fired = []

    class _FakeTimer:
        def __init__(self, sec, fn):
            self.fn, self.sec = fn, sec

        def start(self):
            fired.append(self)

    try:
        ads.threading.Timer = _FakeTimer
        ads._state["_play_gen"] = 0
        ads._state["_playing"] = True
        ads._arm_finished(10.0)                 # эфир 1: поколение 1
        ads.stop()                              # пауза: _playing False, поколение 2
        ads._state["_playing"] = True
        ads._arm_finished(10.0)                 # эфир 2: поколение 3
        fired[0].fn()                           # опоздавший таймер эфира 1 (gen 1)
        assert ads._state["_playing"] is True, "таймер старого поколения погасил новую рекламу"
        ads.stop()                              # ещё пауза: поколение 4
        ads._state["_playing"] = True
        fired[1].fn()                           # таймер прерванного эфира 2 (gen 3) — уже чужой
        assert ads._state["_playing"] is True, "таймер прерванной рекламы погасил новую"
        ads._arm_finished(10.0)                 # эфир 3: поколение 5
        fired[2].fn()                           # свой таймер эфира 3
        assert ads._state["_playing"] is False
    finally:
        ads.threading.Timer = old_timer
        ads._state["_playing"], ads._state["_play_gen"] = old_playing, old_gen
    print("12) ads._play_gen: чужой таймер окончания новую рекламу не глушит: OK")


# ------------------------------------------------- 13) MINOR: troll без темы — дедуп TROLL_LAST
def test_troll_pick_no_topic_match_respects_last():
    """0 совпадений по теме: раньше line_of() обходил дедуп и мог повторить только что звучавшую
    wav (ревью gpt-6.3-astra, MINOR) — ветка теперь читает TROLL_LAST; пул из 1 файла — повтор ок."""
    old_pool, old_txt, old_last = cb.reaction_pool, cb._troll_texts, cb.TROLL_LAST
    try:
        cb.reaction_pool = lambda g, k: [("petrovna", Path("/r/viewer/troll/01.wav")),
                                         ("petrovna", Path("/r/viewer/troll/02.wav"))]
        cb._troll_texts = lambda: ["абра кадабра", "скорость света"]   # 0 пересечений с вопросом
        cb.TROLL_LAST = {"petrovna": str(Path("/r/viewer/troll/01.wav"))}
        p = cb._troll_pick("petrovna", "ты трезвый вообще?")
        assert p[1].name == "02.wav", p              # last исключён даже без тематического матча
        assert cb.TROLL_LAST["petrovna"].endswith("02.wav")
        cb.reaction_pool = lambda g, k: [("petrovna", Path("/r/viewer/troll/01.wav"))]
        p2 = cb._troll_pick("petrovna", "ты трезвый вообще?")
        assert p2[1].name == "01.wav", p2            # один файл в пуле — повтор разрешён
    finally:
        cb.reaction_pool, cb._troll_texts, cb.TROLL_LAST = old_pool, old_txt, old_last
    print("13) _troll_pick: 0 совпадений по теме — TROLL_LAST чтится (line_of убран): OK")


def main():
    tests = [test_deck_fallback_respects_lv_ok, test_ads_is_playing, test_net_first_polls_relative,
             test_streambot_log_and_banter_defaults, test_night_at_midlat_floor,
             test_graf_breed_questions, test_troll_pick_no_repeat, test_viewer_troll_breast_size,
             test_fetch_fail_diagnostics, test_stream_greet_no_crowd_at_zero_viewers,
             test_police_bytovoe_guard, test_main_imports_ads_unconditionally,
             test_ads_play_gen_guard, test_troll_pick_no_topic_match_respects_last]
    for t in tests:
        t()
    print(f"\nВСЕ {len(tests)} ПРОВЕРОК ПРОЙДЕНЫ")


if __name__ == "__main__":
    main()
