# -*- coding: utf-8 -*-
"""Мок-тесты пилота «Чат отвечает трассе» (stream_chat_reply_pilot) — без сети и звука:
parse_irc_line, _irc_command (RECONNECT), streampeek.chat_tick(on_messages=...), ChatRouter
(позывные/команды/кулдауны/«заметка»/hush/адресат buh/логи принято-протухло-неизвестная),
safe_author, ads.trigger_now, интервал CHAT_REPLY_POLL_EVERY_S; 06.12 (разбор стрима #24):
интенты (менты/здоровье/Бух после add_secrets), backoff опроса чата 20->40->80->120,
viewer/reply как подводка (pending не затирается, buh not_heard/ack -> dunno).
Состояние — временные файлы, живое не трогаем.

  py -3 -m pyflakes cb-radio/streamchat.py cb-radio/test_streamchat.py
  build/venv/Scripts/python.exe -X utf8 cb-radio/test_streamchat.py
"""
import io
import sys
import tempfile
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ads  # noqa: E402
import intents  # noqa: E402
import streamchat  # noqa: E402
import streampeek  # noqa: E402


# ---------------------------------------------------------------- parse_irc_line
def test_parse_irc_line():
    line = ("@badge-info=;badges=;color=#FF69B4;display-name=Some_User;id=abc-123;"
            "mod=0;room-id=123 :some_user!some_user@some_user.tmi.twitch.tv "
            "PRIVMSG #kanal15 :Привет, Михалыч!")
    ev = streamchat.parse_irc_line(line)
    assert ev == {"platform": "twitch", "author": "Some_User",
                  "text": "Привет, Михалыч!", "id": "abc-123"}, ev
    # без тегов — автор из префикса (nick)
    ev = streamchat.parse_irc_line(":nick!nick@nick.tmi.twitch.tv PRIVMSG #chan :hello there\r\n")
    assert ev == {"platform": "twitch", "author": "nick", "text": "hello there", "id": ""}, ev
    # анэскейп тегов: \s -> пробел, \: -> «;»
    ev = streamchat.parse_irc_line(
        "@display-name=John\\sDoe\\:x;id=1 :j!j@j.tmi.twitch.tv PRIVMSG #c :yo")
    assert ev["author"] == "John Doe;x", ev
    # пустое сообщение, PING, JOIN, мусор -> None
    assert streamchat.parse_irc_line("@id=1 :j!j@j PRIVMSG #c :   ") is None
    assert streamchat.parse_irc_line("PING :tmi.twitch.tv") is None
    assert streamchat.parse_irc_line(":j!j@j JOIN #c") is None
    assert streamchat.parse_irc_line("") is None
    assert streamchat.parse_irc_line(None) is None
    print("1) parse_irc_line: теги/nick/анэскейп/пустые/PING/JOIN: OK")


# ---------------------------------------------------------------- safe_author
def test_safe_author():
    assert streamchat.safe_author("Some_User-1") == "Some_User-1"
    assert streamchat.safe_author("  Ольга   Валя  ") == "Ольга Валя"
    assert streamchat.safe_author("!!!###") == "Зритель"
    assert streamchat.safe_author("") == "Зритель"
    assert streamchat.safe_author(None) == "Зритель"
    long = streamchat.safe_author("abcdefghijklmnopqr stuvwxyz")
    assert len(long) <= 18 and long == "abcdefghijklmnopqr", long
    # управляющие/эмодзи вырезаются, инъекций в оверлей нет
    assert streamchat.safe_author("<b>hack</b>\n\r") == "bhackb"
    print("2) safe_author: фильтр/схлопывание/18 символов/«Зритель»: OK")


# ---------------------------------------------------------------- streampeek.chat_tick(on_messages)
class YtMock:
    """fetch(endpoint, params) для chat_tick: liveBroadcasts -> videos -> liveChat/messages."""

    def __init__(self, pages):
        self.pages = list(pages)     # очередь ответов liveChat/messages
        self.msg_params = []         # params каждого вызова liveChat/messages

    def __call__(self, endpoint, params):
        if endpoint == "liveBroadcasts":
            return {"items": [{"id": "vid1"}]}
        if endpoint == "videos":
            return {"items": [{"liveStreamingDetails": {"activeLiveChatId": "chat123"}}]}
        if endpoint == "liveChat/messages":
            self.msg_params.append(dict(params))
            page = self.pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page
        raise AssertionError(endpoint)


def _msg(i, text, author="Зритель Тест", mtype="textMessageEvent"):
    return {"id": f"m{i}", "type": mtype,
            "snippet": {"displayMessage": text},
            "authorDetails": {"displayName": author}}


def test_chat_tick_on_messages(tmp):
    logs, got = [], []
    st_f = Path(tmp) / "viewers_state.json"
    streampeek.STATE_F = st_f
    st = streampeek.session_start({"seed": 1}, now=0.0)
    assert st["chat_page_token"] is None and st["chat_primed"] is False \
        and st["chat_poll_min_s"] == 0.0, st
    mock = YtMock([
        {"items": [_msg(i, f"сообщение {i}") for i in range(5)],   # история до старта
         "nextPageToken": "tok1", "pollingIntervalMillis": 8000},
        {"items": [_msg(10, "Михалыч, как дела?", author="Ольга"),
                   _msg(11, "донат", mtype="superChatEvent"),      # не текст — мимо
                   _msg(12, "")],                                  # пустое — мимо
         "nextPageToken": "tok2"},
    ])
    on_msgs = lambda ms: got.extend(ms)
    ev = streampeek.chat_tick(now=1000.0, log=logs.append, state_f=st_f, fetch=mock,
                              on_messages=on_msgs)
    assert ev == "first", ev                              # возврат 1:1 (первое сообщение сессии)
    assert got == [], got                                 # история НЕ ушла зрителям в эфир
    assert any("история до старта пропущена (5 сообщений)" in m for m in logs), logs
    st = streampeek.load_state()
    assert st["chat_primed"] is True and st["chat_page_token"] == "tok1", st
    assert st["chat_poll_min_s"] == 8.0, st               # pollingIntervalMillis -> секунды
    assert streampeek.last_chat_poll_min_s() == 8.0
    assert "pageToken" not in mock.msg_params[0], mock.msg_params[0]
    assert mock.msg_params[0]["part"] == "snippet,authorDetails", mock.msg_params[0]

    ev = streampeek.chat_tick(now=1000.0 + 20, log=logs.append, state_f=st_f, fetch=mock,
                              on_messages=on_msgs)
    assert ev is None, ev                                 # 3 сообщения < CHAT_ACTIVE_N, first уже был
    assert mock.msg_params[1].get("pageToken") == "tok1", mock.msg_params[1]
    assert got == [{"platform": "youtube", "id": "m10", "author": "Ольга",
                    "text": "Михалыч, как дела?"}], got   # только textMessageEvent с текстом
    st = streampeek.load_state()
    assert st["chat_page_token"] == "tok2", st            # nextPageToken сохранён
    print("3) chat_tick: priming/история мимо эфира, pageToken, pollingInterval, authorDetails: OK")


def test_chat_tick_http_error_resets(tmp):
    logs = []
    st_f = Path(tmp) / "viewers_state.json"
    streampeek.STATE_F = st_f
    streampeek.session_start({"seed": 1}, now=0.0)
    err = urllib.error.HTTPError("http://x", 404, "Not Found", {},
                                 io.BytesIO(b'{"error":{"errors":[{"reason":"liveChatNotFound"}]}}'))
    mock = YtMock([{"items": [_msg(1, "привет")], "nextPageToken": "tok1"}, err])
    streampeek.chat_tick(now=1000.0, log=logs.append, state_f=st_f, fetch=mock,
                         on_messages=lambda ms: None)
    st = streampeek.load_state()
    assert st["chat_page_token"] == "tok1" and st["chat_primed"] is True, st
    ev = streampeek.chat_tick(now=1020.0, log=logs.append, state_f=st_f, fetch=mock,
                              on_messages=lambda ms: None)
    assert ev is None, ev
    st = streampeek.load_state()
    assert st["chat_id"] is None and st["chat_page_token"] is None \
        and st["chat_primed"] is False, st                # 404 — полный сброс кэша чата
    assert any("HTTP 404" in m for m in logs), logs
    print("4) chat_tick: HTTP 404 -> сброс chat_id/page_token/primed: OK")


# ---------------------------------------------------------------- ChatRouter
def _msg_t(text, author="Зритель", platform="twitch", mid=""):
    return {"platform": platform, "id": mid, "author": author, "text": text}


def test_router_parse_and_filters():
    r = streamchat.ChatRouter()
    # позывной -> actor
    assert r.ingest(_msg_t("Михалыч, как дела?", author="Оля", mid="a1"), 1000.0) is True
    ev = r.pending[-1]
    assert ev["kind"] == "actor" and ev["who"] == "mihalych" and ev["target"] == "mihalych", ev
    assert ev["platform"] == "twitch" and ev["author"] == "Оля" and ev["ts"] == 1000.0, ev
    # болтовня без адресата, боты, «заметка», стрим-команды, пустое — игнор
    assert r.ingest(_msg_t("привет всем, как дела?"), 1001.0) is False
    assert r.ingest(_msg_t("Михалыч, как дела?", author="Nightbot"), 1001.0) is False
    assert r.ingest(_msg_t("Михалыч, как дела?", author="StreamElements"), 1001.0) is False
    assert r.ingest(_msg_t("Михалыч, заметка: купить молоко"), 1001.0) is False
    assert r.ingest(_msg_t("Михалыч, мы на стриме"), 1001.0) is False
    assert r.ingest(_msg_t("Михалыч, стрим закончился"), 1001.0) is False
    assert r.ingest(_msg_t("   "), 1001.0) is False
    # дубликат id — один раз
    assert r.ingest(_msg_t("Ласточка, привет", mid="dup1"), 1002.0) is True
    assert r.ingest(_msg_t("Ласточка, привет", mid="dup1"), 1003.0) is False
    # «!»-команды
    assert r.parse_action("!реклама") == {"kind": "ad", "who": None, "text": "!реклама",
                                          "target": "!реклама"}
    assert r.parse_action("!ads привет")["kind"] == "ad"
    rc = r.parse_action("!кто тут?")
    assert rc == {"kind": "rollcall", "who": None, "text": "кто в эфире",
                  "target": "!перекличка"}, rc
    assert r.parse_action("!мистика")["kind"] == "mystic"
    jk = r.parse_action("!шутка")
    assert jk == {"kind": "joke", "who": None, "text": "расскажи анекдот",
                  "target": "!анекдот"}, jk
    bu = r.parse_action("!бухгалтерия")
    assert bu == {"kind": "buh", "who": "buh", "text": "бухгалтерия, как дела",
                  "target": "Бухгалтерии"}, bu
    # 02.12 (ревью): после «!»-команды без адресата подставляем «бухгалтерия, …» —
    # op._decide должен увидеть адресата buh (подробно — test_router_buh_addressee)
    assert r.parse_action("!бух где мои деньги")["text"] == "бухгалтерия, где мои деньги"
    assert r.parse_action("Бухгалтерия, как дела?")["kind"] == "buh"   # позывной офиса
    # allow_roast
    assert streamchat.ChatRouter(allow_roast=True).parse_action("Михалыч, иди нахуй")["kind"] == "actor"
    assert streamchat.ChatRouter(allow_roast=False).parse_action("Михалыч, иди нахуй") is None
    assert streamchat.ChatRouter(allow_roast=False).parse_action("Михалыч, чушь несёшь") is None
    assert streamchat.ChatRouter(allow_roast=False).parse_action("Михалыч, как дела?") is not None
    print("5) ChatRouter: позывные/игноры/боты/дедуп/«!»-команды/allow_roast: OK")


def test_router_pop_commit_cooldowns():
    logs = []
    r = streamchat.ChatRouter(global_cool_s=35.0, user_cool_s=120.0, actor_cool_s=90.0,
                              ad_cool_s=300.0, mystic_cool_s=300.0, rollcall_cool_s=180.0,
                              max_age_s=45.0)
    t = 10000.0
    # протухшее событие выкидывается
    r.ingest(_msg_t("Михалыч, как дела?", author="Старик"), t - 100.0)
    assert r.pop_ready(t, log=logs.append) is None and not r.pending
    # actor вне зоны: удалён, лог, глобальный кулдаун НЕ сожжён
    r.ingest(_msg_t("Михалыч, как дела?", author="Оля"), t)
    assert r.pop_ready(t, in_range_fn=lambda w: False, log=logs.append) is None
    assert any("mihalych вне зоны — пропуск" in m for m in logs), logs
    assert r.last_global < 0 and not r.pending
    # !байка днём: удалена, лог, глобальный кулдаун НЕ сожжён; ночью — играет
    r.ingest(_msg_t("!байка", author="Оля"), t)
    assert r.pop_ready(t, is_night_fn=lambda: False, log=logs.append) is None
    assert any("!байка днём — пропуск" in m for m in logs), logs
    assert r.last_global < 0 and not r.pending
    r.ingest(_msg_t("!байка", author="Оля"), t)
    ev = r.pop_ready(t, is_night_fn=lambda: True, log=logs.append)
    assert ev and ev["kind"] == "mystic", ev
    r.commit(ev, t)
    assert r.last_global == t
    # глобальный кулдаун: сразу после commit — тишина даже для другого события/зрителя
    r.ingest(_msg_t("!перекличка", author="Петя"), t + 1)
    assert r.pop_ready(t + 1, log=logs.append) is None
    # после глобального кулдауна первое подходящее (Петя, rollcall) играет
    ev = r.pop_ready(t + 36, log=logs.append)
    assert ev and ev["kind"] == "rollcall" and ev["author"] == "Петя", ev
    r.commit(ev, t + 36)
    # rollcall cooldown: следующая перекличка (другой зритель) раньше 180 с — ждёт, не удаляется
    r.ingest(_msg_t("!перекличка", author="Вася"), t + 80)
    assert r.pop_ready(t + 80, log=logs.append) is None and len(r.pending) == 1
    # user cooldown: Оля (commit в t) на user-cool 120 — её событие ждёт; другой зритель играет
    r2 = streamchat.ChatRouter(global_cool_s=35.0, user_cool_s=120.0, actor_cool_s=90.0)
    r2.ingest(_msg_t("Михалыч, как дела?", author="Оля"), t)
    ev = r2.pop_ready(t, in_range_fn=lambda w: True)
    r2.commit(ev, t)
    r2.ingest(_msg_t("Стас, как дела?", author="Оля"), t + 40)   # другой актёр, но user cool
    assert r2.pop_ready(t + 40, in_range_fn=lambda w: True) is None
    assert len(r2.pending) == 1                                    # событие ждёт, не удалено
    r2.ingest(_msg_t("Стас, привет", author="Петя"), t + 41)
    ev = r2.pop_ready(t + 41, in_range_fn=lambda w: True)          # Петя — можно
    assert ev and ev["who"] == "stas" and ev["author"] == "Петя", ev
    r2.commit(ev, t + 41)
    # actor cooldown: Михалыч отвечал в t — Вася к нему же раньше 90 с ждёт, позже — играет
    r2.ingest(_msg_t("Михалыч, а правда?", author="Вася"), t + 50)
    assert r2.pop_ready(t + 80, in_range_fn=lambda w: True) is None   # actor cool 90
    ev = r2.pop_ready(t + 95, in_range_fn=lambda w: True)             # 95 >= 90 — можно
    assert ev and ev["who"] == "mihalych" and ev["author"] == "Вася", ev
    print("6) ChatRouter: протухшие/зона/день-ночь/глобальный/user/actor/rollcall кулдауны: OK")


# ---------------------------------------------------------------- ads.trigger_now
def test_ads_trigger_now():
    played = []
    ads.reset()
    ads.init({}, play_fn=lambda path: played.append(path) or 5.0)
    with ads._lock:
        ads._state["cafes"] = [{"n": 1, "x": 0.0, "z": 0.0, "ru": "Альфа"},
                               {"n": 2, "x": 1000.0, "z": 0.0, "ru": "Бета"}]
    t = 50000.0
    # занятой эфир — отказ
    assert ads.trigger_now(t, 900.0, 0.0, True) is False
    # ближайшее кафе (n=2 в 100 м), оверлей/звук — через play_fn, длительность 5 с
    assert ads.trigger_now(t, 900.0, 0.0, False) is True
    assert played and played[-1].name == "002.ogg", played
    assert ads._state["played_at"][2] == t
    assert "CHAT_AD:2" in ads.events(), ads.events()
    assert ads._state["_playing"] is True                  # dur>0 — щит/флаг как в tick()
    # повторный вызов, пока играет, — отказ
    assert ads.trigger_now(t + 1, 900.0, 0.0, False) is False
    with ads._lock:
        ads._state["_playing"] = False
    # приоритет не игравших 1800 с: n=2 только что звучала — берём n=1, хоть она и дальше
    assert ads.trigger_now(t + 10, 900.0, 0.0, False) is True
    assert played[-1].name == "001.ogg", played
    # без координат — случайный выбор из не игравших (обе играли <1800 с назад — из всех)
    with ads._lock:
        ads._state["_playing"] = False
    assert ads.trigger_now(t + 20, None, None, False) is True
    print("7) ads.trigger_now: занятость/ближайшее/свежесть 1800 с/CHAT_AD/щит: OK")


# ---------------------------------------------------------------- _irc_command / RECONNECT (ревью 02.12)
def test_irc_command_reconnect():
    # PRIVMSG с капсовым RECONNECT в ТЕКСТЕ — сообщение зрителя, а НЕ команда: сокет не рвём
    priv = ("@id=x1;display-name=Kapitan :kapitan!kapitan@kapitan.tmi.twitch.tv "
            "PRIVMSG #kanal15 :RECONNECT это просто слово")
    assert streamchat._irc_command(priv) == "PRIVMSG"
    ev = streamchat.parse_irc_line(priv)
    assert ev and ev["text"] == "RECONNECT это просто слово" and ev["author"] == "Kapitan", ev
    # настоящая команда RECONNECT от сервера — с :prefix и с @tags
    assert streamchat._irc_command(":tmi.twitch.tv RECONNECT") == "RECONNECT"
    assert streamchat._irc_command("@msg-id=1 :tmi.twitch.tv RECONNECT") == "RECONNECT"
    assert streamchat._irc_command("PING :tmi.twitch.tv") == "PING"
    assert streamchat._irc_command(":j!j@j JOIN #c") == "JOIN"
    print("8) _irc_command: RECONNECT в тексте PRIVMSG — не команда; :tmi.twitch.tv RECONNECT — команда: OK")


# ---------------------------------------------------------------- «заметка»/hush мимо чата (ревью 02.12)
def test_router_notes_and_hush_ignored():
    r = streamchat.ChatRouter()
    # формы слова «заметка» (как note_of в cb_radio) — служебная диктовка игрока, не для чата
    assert intents.understand("Михалыч, заметку: купить молоко")[1] == "mihalych"   # адресат есть,
    assert r.parse_action("Михалыч, заметку: купить молоко") is None                # но это заметка
    assert r.parse_action("Михалыч, заметки на полях") is None
    assert r.parse_action("Михалыч, заметка: позвонить диспетчеру") is None
    # «помолчим» (hush) — личный режим тишины игрока, чатом не запускается
    assert intents.understand("михалыч, помолчим") == ("hush", "mihalych")
    assert r.parse_action("михалыч, помолчим") is None
    print("9) ChatRouter: «заметку/заметки/заметка» и «помолчим» (hush) — игнор: OK")


# ---------------------------------------------------------------- !бух <текст>: адресат buh (ревью 02.12)
def test_router_buh_addressee():
    r = streamchat.ChatRouter()
    bu = r.parse_action("!бух где мои деньги")
    assert bu["kind"] == "buh" and bu["who"] == "buh", bu
    assert bu["text"] == "бухгалтерия, где мои деньги", bu
    # адресат сохраняется: op._decide разберёт текст как обращение к бухгалтерии
    assert intents.understand(bu["text"])[1] == "buh", intents.understand(bu["text"])
    # адресат уже есть в тексте после команды — не дублируем
    bu2 = r.parse_action("!бух бухгалтерия, как дела")
    assert bu2["text"] == "бухгалтерия, как дела", bu2
    assert intents.understand(bu2["text"])[1] == "buh"
    # без текста — прежняя заглушка
    assert r.parse_action("!людмила")["text"] == "бухгалтерия, как дела"
    print("10) ChatRouter: !бух <текст> — адресат buh сохраняется для op._decide: OK")


# ---------------------------------------------------------------- classify_viewer_kind (02.12, пул reactions.viewer)
def test_classify_viewer_kind():
    ck = streamchat.classify_viewer_kind
    # подкол стримера в 3-м лице (косяки вождения) -> roast_driver
    assert ck("Чат, посмотри, как он в поворот зашёл!") == "roast_driver"
    assert ck("отругай его, он на бордюр залетел") == "roast_driver"
    assert ck("Как он перелетел через отбойник?! Стример, ты что творишь") == "roast_driver"
    assert ck("наш водитель опять притёрся, в миллиметре от фуры") == "roast_driver"
    assert ck("За такой стиль вождения надо отобрать тангенту") == "roast_driver"
    assert ck("три эвакуатора за рейс — это наш пилот") == "roast_driver"
    # четвёртая стена (экран/зрители/игра) -> fourth_wall
    assert ck("Вас тут сотни людей смотрят, вы зрителей видите?") == "fourth_wall"
    assert ck("Вы вообще живые ли? Ты вообще человек?") == "fourth_wall"
    assert ck("Это же виртуальная кабина, в этой игре всё пиксельное") == "fourth_wall"
    assert ck("Весь чат видел, как ты в папке смету прятал") == "fourth_wall"
    # интент bot четвёртую стену НЕ включает (вопрос про самих персонажей); еда/болтовня -> None
    assert ck("Ты бот? Вы виртуальные роботы?", "bot") is None
    assert ck("Михалыч, где поесть, суп есть?", "food") is None
    assert ck("Михалыч, как дела?", "how_are_you") is None
    assert ck("") is None and ck(None) is None
    # подкол важнее стены: маркеры roast перекрывают маркеры экрана
    assert ck("Зрители, посмотри как он в поворот зашёл") == "roast_driver"
    # 04.12 (разбор стрима #23): подкол/провокация в адрес самого водителя -> troll
    assert ck("Петровна, ты одета?") == "troll"
    assert ck("Михалыч, где красные труселя?") == "troll"
    assert ck("Ты вообще трезвый?") == "troll"
    # обычный вопрос про еду — НЕ подкол («ты поел»/«поела» — с границей слова)
    assert ck("Михалыч, где поесть, суп есть?") is None
    # приоритет roast_driver и fourth_wall выше troll
    assert ck("Зрители, посмотри как он в поворот зашёл, пьяный") == "roast_driver"
    assert ck("Весь чат видел, ты выпил?") == "fourth_wall"
    print("11) classify_viewer_kind: roast_driver/fourth_wall/troll/bot->None/приоритет подкола: OK")


# ---------------------------------------------------------------- parse_action: поле viewer_kind (02.12)
def test_parse_action_viewer_kind():
    r = streamchat.ChatRouter()
    a = r.parse_action("Михалыч, посмотри, как он в поворот зашёл!")
    assert a["kind"] == "actor" and a["who"] == "mihalych", a
    assert a["viewer_kind"] == "roast_driver", a
    w = r.parse_action("Ласточка, вас тут сотни людей смотрят?")
    assert w["who"] == "lastochka" and w["viewer_kind"] == "fourth_wall", w
    p = r.parse_action("Михалыч, как дела?")
    assert p["viewer_kind"] is None and p["intent"] == "how_are_you", p
    # обратная совместимость: старые поля на месте и не изменились
    assert set(p) >= {"kind", "who", "intent", "text", "target"}, p
    # «!»-команды viewer_kind не несут — get() даёт None (страховка в cb_radio)
    assert r.parse_action("!перекличка").get("viewer_kind") is None
    print("12) parse_action: viewer_kind (roast/wall/None), старые поля не тронуты: OK")


# ---------------------------------------------------------------- intents.py: 5 фиксов экзамена-100 (02.12)
def test_intents_exam100_fixes():
    u = intents.understand
    # 1. «покататься» — не прощание; настоящее «пока» работает как раньше
    assert u("покататься бы вечерком")[0] != "bye", u("покататься бы вечерком")
    assert u("Пока, Михалыч") == ("bye", "mihalych")
    assert u("Давай пока") == ("bye", None)
    # 2. «супермаркете» — не еда; настоящий суп — food
    assert u("в супермаркете очередь")[0] != "food", u("в супермаркете очередь")
    assert u("Михалыч, где суп поесть?") == ("food", "mihalych")
    # 3. «баранка» — не живность; баран/барана/баранов — traffic_local
    assert u("баранка с маком")[0] != "traffic_local", u("баранка с маком")
    assert u("Михалыч, баран на дорогу вышел") == ("traffic_local", "mihalych")
    assert u("Кто-нибудь видел барана?")[0] == "traffic_local"
    assert u("на трассе баранов видел")[0] == "traffic_local"
    # 4. «Сова, как граф Дракула» — Кинолог (vera) НЕ перехватывает; адресат — Сова
    i4, w4 = u("Сова, как граф Дракула")
    assert not (i4 or "").startswith("graf"), (i4, w4)
    assert w4 == "sova", (i4, w4)
    assert u("Кинолог, как Граф?") == ("graf_greet", "vera")    # адресат-Вера — по-прежнему Граф
    assert u("Привет, Граф!") == ("graf_greet", "vera")         # без адресата — тоже Граф
    # 5. «Самарканд, про дураков» — swear, но адресат СОХРАНЁН (дружбу swear не снижает)
    assert u("Самарканд, расскажи притчу про дураков за рулём") == ("swear", "rustam")
    # без адресата — как раньше (swear, None); прямая брань в адрес — rude, не swear
    assert u("Шел медведь по лесу, зашел на мину и сгорел нахуй") == ("swear", None)
    assert u("Палыч, иди нахуй") == ("rude", "ment")
    # 6. 04.12 (разбор стрима #23): вставные слова между глаголом и «музыку» — белый список;
    # «прибавь газу, музыка тихая» — НЕ music_up («газу» не вставка); «по национальности» — nationality
    assert u("Сова, убавь, пожалуйста, музыку у себя") == ("music_down", "sova")
    assert u("прибавь газу, музыка тихая")[0] != "music_up", u("прибавь газу, музыка тихая")
    assert u("Янэк. А ты кто по национальности?") == ("nationality", "yanek")
    print("13) intents экзамен-100: покататься/супермаркет/баранка/Сова-граф/Самарканд-swear/"
          "музыка-gap/национальность: OK")


# ---------------------------------------------------------------- логирование ingest/pop_ready + интервал опроса (03.12)
def test_router_logging_and_poll_interval():
    # 03.12 (разбор стрима #22): youtube-чат под ответы опрашивается раз в 12 с (было 20)
    assert streampeek.CHAT_REPLY_POLL_EVERY_S == 12, streampeek.CHAT_REPLY_POLL_EVERY_S
    # 03.12: событие чата живёт 90 с (было 45) — ответ не протухает, пока эфир занят
    assert streamchat.ChatRouter().max_age_s == 90.0
    logs = []
    r = streamchat.ChatRouter()
    # принятое событие — строка в лог: платформа, очищенный ник, вид и цель обращения
    assert r.ingest(_msg_t("Михалыч, как дела?", author="Оля", platform="youtube"),
                    1000.0, log=logs.append) is True
    assert any("чат-эфир: принято youtube:Оля → actor:mihalych" in m for m in logs), logs
    # неизвестная «!»-команда — отказ + строка в лог (болтовня без «!» молча игнорируется)
    assert r.ingest(_msg_t("!неизвестная", author="Петя"), 1001.0, log=logs.append) is False
    assert any("чат-эфир: неизвестная команда от Петя — пропуск" in m for m in logs), logs
    n_logs = len(logs)
    assert r.ingest(_msg_t("просто болтовня без адресата"), 1002.0, log=logs.append) is False
    assert len(logs) == n_logs, logs                       # без «!» — без строки о неизвестной команде
    # протухшее событие (> max_age_s) выбрасывается со строкой в лог
    logs.clear()
    assert r.pop_ready(1000.0 + 91, log=logs.append) is None and not r.pending
    assert any("чат-эфир: протухло (>90 с) youtube:Оля → mihalych" in m for m in logs), logs
    # без log= — молча, обратная совместимость вызовов
    r2 = streamchat.ChatRouter()
    assert r2.ingest(_msg_t("Михалыч, как дела?", author="Оля"), 1000.0) is True
    assert r2.pop_ready(1000.0 + 91) is None and not r2.pending
    print("14) ChatRouter/streampeek: логи принято/неизвестная/протухло, POLL 12 с, max_age 90 с: OK")


# ---------------------------------------------------------------- фиксы стрима #23 (04.12)
def test_router_stream23_fixes():
    # новые дефолтные кулдауны ChatRouter (были 35/120/90; max_age прежний)
    r = streamchat.ChatRouter()
    assert r.global_cool_s == 20.0, r.global_cool_s
    assert r.user_cool_s == 45.0, r.user_cool_s
    assert r.actor_cool_s == 35.0, r.actor_cool_s
    assert r.max_age_s == 90.0, r.max_age_s
    # хвостовая пунктуация первого токена не мешает «!»-команде
    jk = r.parse_action("!анекдот!")
    assert jk == {"kind": "joke", "who": None, "text": "расскажи анекдот",
                  "target": "!анекдот"}, jk
    rc = r.parse_action("!перекличка?")
    assert rc == {"kind": "rollcall", "who": None, "text": "кто в эфире",
                  "target": "!перекличка"}, rc
    # «!» + обращение по позывному — разбирается без ведущего «!», адресат доезжает
    a = r.parse_action("!Студент, куда едешь?")
    assert a["kind"] == "actor" and a["who"] == "student" and a["intent"] == "where", a
    assert a["text"] == "Студент, куда едешь?", a
    g = r.parse_action("!Янек привет!")
    assert g["kind"] == "actor" and g["who"] == "yanek", g
    # неизвестная «!»-команда — по-прежнему None (ingest логирует «неизвестная команда»)
    assert r.parse_action("!баланс") is None
    logs = []
    assert r.ingest(_msg_t("!баланс", author="Петя"), 1000.0, log=logs.append) is False
    assert any("чат-эфир: неизвестная команда от Петя — пропуск" in m for m in logs), logs
    # голый «!» / «!» с пробелами — игнор без падений
    assert r.parse_action("!") is None
    assert r.parse_action("!  ") is None
    print("15) ChatRouter стрим #23: дефолты 20/45/35/90, «!анекдот!», «!перекличка?», "
          "«!Студент, куда едешь?», неизвестная «!баланс»: OK")


# ---------------------------------------------------------------- intents.py: фиксы стрима #24 (06.12)
def test_intents_stream24_fixes():
    u = intents.understand
    # 06.12 (ревью): add_secrets мутирует глобальные таблицы intents — сохраняем и восстанавливаем
    # в finally, чтобы тест не загрязнял соседние
    saved_intents = intents.INTENTS[:]
    saved_istem = intents._INTENT_STEMS
    saved_nstem = intents._NAME_STEMS
    try:
        # фикс обязан держаться ПОСЛЕ add_secrets (в бою секреты добавляются всегда): стем «мент »
        # (police) с хвостовым пробелом не должен маскироваться под имя ment — иначе предупреждение
        # о полиции терялось (уходило в bye/game_world/None)
        intents.add_secrets([["secret_probe24", ["проба заслона"]]])
        assert u("Проехал ментов, будьте осторожны.")[0] == "police", u("Проехал ментов, будьте осторожны.")
        assert u("Э-э, менты вот под мостом, будьте осторожны, не превышайте.")[0] == "police"
        # «как <вставные слова> здоровье» — health (regex), а не how_are_you по стему «как твоё»
        assert u("Борода, как твоё там здоровье?") == ("health", "boroda")
        # «Бух» — обращение к бухгалтерии целым словом; «буханка»/«люди» — НЕ обращение
        assert intents.addressee("Бух, когда корпоратив?") == "buh"
        assert u("Бух, когда корпоратив?")[1] == "buh"
        assert intents.addressee("Буханка хлеба на стоянке") is None
        assert intents.addressee("Люди на трассе") is None
    finally:
        intents.INTENTS[:] = saved_intents
        intents._INTENT_STEMS = saved_istem
        intents._NAME_STEMS = saved_nstem
    print("16) intents стрим #24 (после add_secrets): менты/ментов->police, «как твоё там здоровье?»"
          "->health/boroda, «Бух»->buh, «буханка»/«люди» — не адресат: OK")


# ---------------------------------------------------------------- backoff опроса чата (06.12, стрим #24)
class YtBackoffMock:
    """fetch для сценария backoff: mode 'no_air' — liveBroadcasts пуст (эфира нет);
    'live' — эфир есть (liveBroadcasts -> videos -> liveChat/messages из очереди страниц)."""

    def __init__(self):
        self.mode = "no_air"
        self.msg_pages = []

    def __call__(self, endpoint, params):
        if endpoint == "liveBroadcasts":
            return {"items": []} if self.mode == "no_air" else {"items": [{"id": "vid1"}]}
        if endpoint == "videos":
            return {"items": [{"liveStreamingDetails": {"activeLiveChatId": "chat123"}}]}
        if endpoint == "liveChat/messages":
            page = self.msg_pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page
        raise AssertionError(endpoint)


def _err403():
    return urllib.error.HTTPError("http://x", 403, "Forbidden", {},
                                  io.BytesIO(b'{"error":{"errors":[{"reason":"liveChatEnded"}]}}'))


def test_chat_backoff_stream24(tmp):
    logs = []
    st_f = Path(tmp) / "viewers_state.json"
    saved_state_f = streampeek.STATE_F        # 06.12 (ревью): глобал восстанавливаем в finally
    streampeek.STATE_F = st_f
    try:
        streampeek.session_start({"seed": 1}, now=0.0)
        streampeek._chat_backoff_reset()          # модульный глобал — изоляция от соседних тестов
        mock = YtBackoffMock()
        assert streampeek.last_chat_backoff_s() == 0.0
        # эфира нет (пустой liveBroadcasts): backoff растёт 20 -> 40 -> 80 -> 120, потолок 120
        for want in (20.0, 40.0, 80.0, 120.0, 120.0):
            assert streampeek.chat_tick(now=1000.0, log=logs.append, state_f=st_f, fetch=mock) is None
            assert streampeek.last_chat_backoff_s() == want, (want, streampeek.last_chat_backoff_s())
        # эфир появился: chat_id получен (backoff НЕ сброшен — только liveChat/messages сбрасывает),
        # успешный ответ — 0.0
        mock.mode = "live"
        mock.msg_pages = [{"items": [_msg(1, "привет")], "nextPageToken": "tok1"}]
        streampeek.chat_tick(now=1100.0, log=logs.append, state_f=st_f, fetch=mock,
                             on_messages=lambda ms: None)
        assert streampeek.last_chat_backoff_s() == 0.0
        # liveChatEnded (HTTP 403) при ЖИВОМ эфире (ревью 06.12): liveBroadcasts/videos каждый тик
        # отдают chat_id, но liveChat/messages снова 403 — backoff обязан РАСТИ 20 -> 40 -> 80 -> 120,
        # а не сбрасываться при переполучении chat_id (иначе застревал бы на 20 с)
        for want in (20.0, 40.0, 80.0, 120.0):
            mock.msg_pages = [_err403()]
            streampeek.chat_tick(now=1200.0, log=logs.append, state_f=st_f, fetch=mock,
                                 on_messages=lambda ms: None)
            assert streampeek.last_chat_backoff_s() == want, (want, streampeek.last_chat_backoff_s())
            assert streampeek.load_state()["chat_id"] is None   # следующий тик переполучает id
        # чат ожил: успешный ответ liveChat/messages сбрасывает backoff в 0.0
        mock.msg_pages = [{"items": [], "nextPageToken": "tok2"}]
        streampeek.chat_tick(now=1300.0, log=logs.append, state_f=st_f, fetch=mock,
                             on_messages=lambda ms: None)
        assert streampeek.last_chat_backoff_s() == 0.0
        # liveChatEnded, затем эфир кончился: кэш chat_id сброшен, рост продолжается от текущего
        mock.msg_pages = [_err403()]
        streampeek.chat_tick(now=1400.0, log=logs.append, state_f=st_f, fetch=mock,
                             on_messages=lambda ms: None)
        assert streampeek.last_chat_backoff_s() == 20.0
        mock.mode = "no_air"
        for want in (40.0, 80.0):
            streampeek.chat_tick(now=1500.0, log=logs.append, state_f=st_f, fetch=mock)
            assert streampeek.last_chat_backoff_s() == want, (want, streampeek.last_chat_backoff_s())
        # эфир вернулся: успех снова сбрасывает backoff в 0.0
        mock.mode = "live"
        mock.msg_pages = [{"items": [], "nextPageToken": "tok3"}]
        streampeek.chat_tick(now=1600.0, log=logs.append, state_f=st_f, fetch=mock,
                             on_messages=lambda ms: None)
        assert streampeek.last_chat_backoff_s() == 0.0
    finally:
        streampeek.STATE_F = saved_state_f        # не оставляем глобалы соседним тестам
        streampeek._chat_backoff_reset()
    print("17) chat_tick backoff (стрим #24): нет эфира/повторный liveChatEnded при живом эфире"
          " 20->40->80->120 (без сброса на переполучении chat_id), успех liveChat/messages -> 0.0: OK")


# ------------------------------------------- viewer/reply — подводка, а не замена ответа (06.12, стрим #24)
def _reply_intro_decide(pending, who, cev_kind, has_reply, now=1000.0):
    """Зеркало ветки stream_chat_reply_pilot в cb_radio.main (06.12): (pending, chat_intro_actor,
    chat_intro_kind) после разбора события чата. Держать синхронно с cb_radio.py!"""
    intro_actor, intro_kind = None, "intro"
    if pending is None:
        if has_reply:                            # тишина -> сам reply и есть ответ
            pending = (now + 1.8, "viewer", "reply", who, who)
    elif (pending[1], pending[2]) in (("player", "dunno"), ("player", "not_heard"),
                                      ("player", "ack"), ("player", "greet")):
        if who == "buh" and pending[2] in ("not_heard", "ack"):
            pending = (pending[0], "player", "dunno", pending[3], pending[4])
        if has_reply:                            # pending НЕ затираем — reply едет подводкой
            intro_actor, intro_kind = who, "reply"
    else:
        intro_actor = who if (cev_kind == "actor" and pending[1] != "viewer") else None
    return pending, intro_actor, intro_kind


def test_viewer_reply_intro_logic():
    now = 1000.0
    dunno = (now + 1.0, "player", "dunno", None, "mihalych")
    # тишина + есть reply -> reply и есть весь ответ, подводки нет
    p, ia, ik = _reply_intro_decide(None, "mihalych", "actor", True)
    assert p[1:] == ("viewer", "reply", "mihalych", "mihalych") and (ia, ik) == (None, "intro"), (p, ia, ik)
    # тишина + reply нет -> тишина
    p, ia, ik = _reply_intro_decide(None, "mihalych", "actor", False)
    assert p is None and (ia, ik) == (None, "intro"), (p, ia, ik)
    # заглушка dunno + есть reply -> pending СОХРАНЁН (регрессия стрима #24), reply — подводка
    p, ia, ik = _reply_intro_decide(dunno, "mihalych", "actor", True)
    assert p == dunno and (ia, ik) == ("mihalych", "reply"), (p, ia, ik)
    # заглушка без reply -> подводки нет, заглушка играет как раньше
    p, ia, ik = _reply_intro_decide(dunno, "mihalych", "actor", False)
    assert p == dunno and (ia, ik) == (None, "intro"), (p, ia, ik)
    # buh + not_heard/ack -> dunno (у бухгалтерии нет player/not_heard и player/ack), reply — подводкой
    for stub in ("not_heard", "ack"):
        p, ia, ik = _reply_intro_decide((now, "player", stub, None, "buh"), "buh", "buh", True)
        assert p[1:3] == ("player", "dunno") and (ia, ik) == ("buh", "reply"), (stub, p, ia, ik)
    # у buh dunno/greet — свои реплики, не трогаем
    p, ia, ik = _reply_intro_decide((now, "player", "greet", None, "buh"), "buh", "buh", True)
    assert p[2] == "greet" and (ia, ik) == ("buh", "reply"), (p, ia, ik)
    # обычный интент: actor -> подводка intro; buh (не actor) -> без подводки
    p, ia, ik = _reply_intro_decide((now, "intent", "where", None, "mihalych"), "mihalych", "actor", True)
    assert p[1] == "intent" and (ia, ik) == ("mihalych", "intro"), (p, ia, ik)
    p, ia, ik = _reply_intro_decide((now, "intent", "how_are_you", None, "buh"), "buh", "buh", True)
    assert (ia, ik) == (None, "intro"), (p, ia, ik)
    print("18) viewer/reply (стрим #24): pending не затирается, reply-подводка, buh not_heard/ack->dunno: OK")


class _FakeOp:
    """Минимальный op для зеркала answer_op: pending + подводка + факт ответа."""

    def __init__(self, intro_who, intro_kind, pending):
        self.chat_intro_actor = intro_who
        self.chat_intro_kind = intro_kind
        self.pending = pending
        self.answered = False

    def answer(self):
        self.answered = True
        self.pending = None


def _answer_run_mirror(op, inside, offline_actors, has_line, play_res, idle_ok=True):
    """Зеркало answer_op._run (cb_radio, 06.12) -> список сыгранных подводок [(kind, actor)].
    has_line(kind, actor) — есть ли реплика в пуле; play_res — результат PLAYER.file."""
    played = []
    intro_who = getattr(op, "chat_intro_actor", None)
    intro_kind = getattr(op, "chat_intro_kind", "intro") or "intro"
    op.chat_intro_actor = None                   # прочитали — сразу обнулили
    op.chat_intro_kind = "intro"
    if intro_who == "buh":                       # buh вне трассы: inside/offline НЕ проверяем
        if has_line(intro_kind, "buh"):
            played.append((intro_kind, "buh"))
            if play_res != "ok" or not idle_ok:
                op.pending = None
                return played
    elif intro_who:
        if intro_who in inside and intro_who not in offline_actors:
            if has_line(intro_kind, intro_who):
                played.append((intro_kind, intro_who))
                if play_res != "ok" or not idle_ok:
                    op.pending = None
                    return played
    op.answer()
    return played


def test_answer_intro_buh_offroad():
    pend = (1000.0, "player", "dunno", None, "buh")
    # buh вне world.inside — подводка reply всё равно играет, ответ (pending) сохраняется
    op = _FakeOp("buh", "reply", pend)
    played = _answer_run_mirror(op, inside=set(), offline_actors=set(),
                                has_line=lambda k, a: True, play_res="ok")
    assert played == [("reply", "buh")], played
    assert op.answered is True and op.pending is None, (op.answered, op.pending)
    assert op.chat_intro_actor is None and op.chat_intro_kind == "intro"   # обнулено после чтения
    # эфир ушёл из-под подводки (idle False) — ответ сгорает, op.answer() не зовётся
    op = _FakeOp("buh", "reply", pend)
    _answer_run_mirror(op, set(), set(), lambda k, a: True, "ok", idle_ok=False)
    assert op.answered is False and op.pending is None, (op.answered, op.pending)
    # подводка не сыграла (ptt/ошибка) — ответ сгорает
    op = _FakeOp("buh", "reply", pend)
    _answer_run_mirror(op, set(), set(), lambda k, a: True, "ptt")
    assert op.answered is False and op.pending is None, (op.answered, op.pending)
    # пул buh пуст — подводки нет, ответ играет как обычно
    op = _FakeOp("buh", "reply", pend)
    played = _answer_run_mirror(op, set(), set(), lambda k, a: False, "ok")
    assert played == [] and op.answered is True, (played, op.answered)
    # обычный актёр: в трассе — подводка reply играет; вне трассы/офлайн — нет, ответ играет
    op = _FakeOp("mihalych", "reply", pend)
    played = _answer_run_mirror(op, {"mihalych"}, set(), lambda k, a: True, "ok")
    assert played == [("reply", "mihalych")] and op.answered is True, (played, op.answered)
    op = _FakeOp("mihalych", "reply", pend)
    played = _answer_run_mirror(op, set(), set(), lambda k, a: True, "ok")
    assert played == [] and op.answered is True, (played, op.answered)
    op = _FakeOp("mihalych", "intro", pend)
    played = _answer_run_mirror(op, {"mihalych"}, {"mihalych"}, lambda k, a: True, "ok")
    assert played == [] and op.answered is True, (played, op.answered)
    print("19) answer_op (стрим #24): buh-подводка без world.inside, сгорание по idle/ptt,"
          " обнуление intro, актёр inside/offline: OK")


def main():
    test_parse_irc_line()
    test_safe_author()
    with tempfile.TemporaryDirectory() as td:
        test_chat_tick_on_messages(td)
    with tempfile.TemporaryDirectory() as td:
        test_chat_tick_http_error_resets(td)
    test_router_parse_and_filters()
    test_router_pop_commit_cooldowns()
    test_ads_trigger_now()
    test_irc_command_reconnect()
    test_router_notes_and_hush_ignored()
    test_router_buh_addressee()
    test_classify_viewer_kind()
    test_parse_action_viewer_kind()
    test_intents_exam100_fixes()
    test_router_logging_and_poll_interval()
    test_router_stream23_fixes()
    # 06.12 (разбор стрима #24): интенты и backoff чата — мутируемые глобалы (intents/streampeek)
    # сохраняются и восстанавливаются в try/finally самих тестов; без сети и звука
    test_intents_stream24_fixes()
    with tempfile.TemporaryDirectory() as td:
        test_chat_backoff_stream24(td)
    test_viewer_reply_intro_logic()
    test_answer_intro_buh_offroad()
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ: 19/19")


if __name__ == "__main__":
    main()
