# -*- coding: utf-8 -*-
"""Стримерский пилот «Чат отвечает трассе» (stream_chat_reply_pilot, 02.12; по умолчанию ВЫКЛ).

Чтение живого чата Twitch (анонимный TLS IRC, только stdlib, без токенов) и маршрутизация
обращений зрителей в голосовой конвейер рации. YouTube-чат читает streampeek.chat_tick
(pageToken + authorDetails) и кладёт сообщения в ту же очередь chat_q — формат одинаковый:
{"platform", "id", "author", "text"}.

Правила пилота:
- отвечаем ТОЛЬКО на обращения по позывным водителей (intents.understand) и «!»-команды
  (!реклама, !перекличка, !байка, !анекдот, !бухгалтерия); болтовня зрителей между собой
  игнорируется (who is None -> None);
- ответ идёт как ответ ГОСТЮ (cb_radio: op.guest_pending -> GUEST_QUIET): дружба и настроение
  игрока не меняются;
- в оверлей — ТОЛЬКО очищенный ник автора (safe_author) и цель обращения; сырой текст
  сообщения зрителя в оверлей НЕ выводится НИКОГДА;
- кулдауны: глобальный, на зрителя, на актёра, на рекламу/мистику/перекличку; событие живёт
  max_age_s; известные чат-боты отфильтрованы; «заметка» и стрим-команды режима — мимо;
- кулдауны фиксируются ТОЛЬКО commit()'ом после того, как эфир реально взял событие
  (pop_ready их не жжёт — иначе пропущенное по занятости эфира событие съедало бы лимит).

Состояния на диске нет (сессионный пилот); сеть — только исходящий TLS на irc.chat.twitch.tv:6697.
Тесты без сети: test_streamchat.py.
"""
import queue
import random
import re
import socket
import ssl
import threading
import time
from collections import deque

import intents

IRC_HOST = "irc.chat.twitch.tv"
IRC_PORT = 6697
QUEUE_MAX = 200               # переполнение очереди — дроп (чат быстрее, чем эфир)
FAIL_LOG_EVERY_S = 300.0      # настоящие секунды: троттлинг лога обрывов (не спамим журнал)
BACKOFF_S = (5.0, 10.0, 20.0, 60.0)   # экспоненциальный бэкофф переподключения, потолок 60 с

_TAG_UNESC = {"s": " ", "n": "\n", "r": "\r", ":": ";", "\\": "\\"}   # IRCv3 tag escaping
_TAG_ESC_RE = re.compile(r"\\(.)")
_SAFE_AUTHOR_RE = re.compile(r"[^\w\- ]+")          # \w — буквы/цифры/_ (unicode), плюс «-» и пробел


def _unescape(v):
    return _TAG_ESC_RE.sub(lambda m: _TAG_UNESC.get(m.group(1), m.group(1)), v)


def parse_irc_line(raw):
    """Строка Twitch IRC (IRCv3 @tags и без) -> dict сообщения чата или None.
    PRIVMSG #<chan> :<msg> -> {"platform": "twitch", "author": display_name_or_nick,
    "text": msg.strip(), "id": msg_id}; пустое сообщение и всё остальное (включая PING —
    его обрабатывает сам reader) -> None."""
    line = (raw or "").rstrip("\r\n")
    if not line:
        return None
    tags = {}
    if line.startswith("@"):
        tag_part, _, line = line[1:].partition(" ")
        for kv in tag_part.split(";"):
            k, sep, v = kv.partition("=")
            tags[k] = _unescape(v) if sep else ""
    nick = ""
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
        nick = prefix.split("!", 1)[0]
    parts = line.split(" ", 2)
    if len(parts) < 3 or parts[0].upper() != "PRIVMSG" or not parts[1].startswith("#"):
        return None
    if not parts[2].startswith(":"):
        return None                          # PRIVMSG без trailing-параметра — не сообщение чата
    msg = parts[2][1:].strip()
    if not msg:
        return None
    return {"platform": "twitch", "author": tags.get("display-name") or nick,
            "text": msg, "id": tags.get("id", "")}


def _irc_command(line):
    """Команда IRC-строки без @tags и :prefix (PRIVMSG/JOIN/RECONNECT/...). Точный разбор,
    а не подстрока: капсовое RECONNECT в ТЕКСТЕ сообщения зрителя сокет не рвёт (ревью 02.12)."""
    s = line
    if s.startswith("@"):
        _, _, s = s.partition(" ")
    if s.startswith(":"):
        _, _, s = s.partition(" ")
    return s.split(" ", 1)[0].upper()


class TwitchIRCReader:
    """Фоновый (daemon) анонимный IRC-ридер Twitch: TLS, PING->PONG, PRIVMSG -> out_q.
    Обрыв/ошибка/RECONNECT — троттленный лог (раз в FAIL_LOG_EVERY_S) и бэкофф
    5 -> 10 -> 20 -> 60 с; stop() — threading.Event + закрытие сокета."""

    def __init__(self, channel, out_q, log=print):
        self.channel = (channel or "").strip().lstrip("#").lower()
        self.out_q = out_q
        self.log = log or (lambda m: None)
        self._stop = threading.Event()
        self._sock = None
        self._thread = None
        self._last_fail_log = -1e9

    def start(self):
        """-> bool (поток поднят). Пустой канал или с пробелами/переносами — не запускаемся."""
        if not self.channel or any(c.isspace() for c in self.channel):
            return False
        if self._thread is not None:
            return True
        self._thread = threading.Thread(target=self._run, daemon=True, name="twitch-irc")
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    def _fail_log(self, msg):
        now = time.monotonic()
        if now - self._last_fail_log >= FAIL_LOG_EVERY_S:
            self._last_fail_log = now
            self.log(msg)

    def _send(self, sock, line):
        sock.sendall((line + "\r\n").encode("utf-8"))

    def _run(self):
        backoff = BACKOFF_S[0]
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((IRC_HOST, IRC_PORT), timeout=15)
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=IRC_HOST)
                self._sock = sock
                sock.settimeout(30.0)          # тик чтения: проверять stop-флаг и держать PING живым
                # анонимный логин justinfan — без токенов и регистрации приложения
                self._send(sock, "CAP REQ :twitch.tv/tags")
                self._send(sock, "PASS SCHMOOPIIE")
                self._send(sock, f"NICK justinfan{random.randint(10000, 999999)}")
                self._send(sock, f"JOIN #{self.channel}")
                backoff = BACKOFF_S[0]         # соединение состоялось — бэкофф с начала
                self.log(f"чат twitch: читаю #{self.channel} (анонимно)")
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue               # тихий канал — не обрыв; крутим проверку stop
                    if not chunk:
                        raise ConnectionError("сервер закрыл соединение")
                    buf += chunk
                    while b"\r\n" in buf:
                        raw, buf = buf.split(b"\r\n", 1)
                        line = raw.decode("utf-8", "replace")
                        if line.startswith("PING"):
                            self._send(sock, "PONG" + line[4:])
                            continue
                        if _irc_command(line) == "RECONNECT":
                            raise ConnectionError("RECONNECT от сервера")
                        ev = parse_irc_line(line)
                        if ev is not None:
                            if self.out_q.qsize() >= QUEUE_MAX:
                                continue       # чат быстрее эфира — дроп
                            try:
                                self.out_q.put_nowait(ev)
                            except queue.Full:
                                pass
            except Exception as e:
                if not self._stop.is_set():
                    self._fail_log(f"чат twitch: обрыв ({e!r}) — повтор через {backoff:.0f} с")
            finally:
                s, self._sock = self._sock, None
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2.0, BACKOFF_S[-1])
        self.log("чат twitch: чтение остановлено")


def safe_author(name):
    """Ник зрителя для оверлея: только буквы/цифры/_/-/пробел, схлопнутые пробелы,
    не длиннее 18 символов; пусто -> «Зритель». Сырой текст сообщения сюда не попадает
    и в оверлей не выводится никогда (правило пилота)."""
    s = _SAFE_AUTHOR_RE.sub("", name or "")
    s = re.sub(r"\s+", " ", s).strip()[:18].strip()
    return s or "Зритель"


# 02.12 (пул reactions.viewer): явные маркеры подкола стримера В ТРЕТЬЕМ ЛИЦЕ (косяки вождения)
# и маркеры четвёртой стены (экран/зрители/«в этой игре»). Текст нормализуется (lower + ё->е),
# флаги re.I оставлены для читаемости/страховки.
_VIEWER_ROAST_RE = re.compile(
    r"стример|наш водител|нашего водил|наш пилот|наш тягач|как он |отругай его|скажи ему"
    r"|посмотри,? как |в поворот заш|притер|перелетел через|бордюр|кривую парковк"
    r"|задом в эту рамп|на пересдачу|отобрать.*тангент|стиль езды|стиль вождения|лихач"
    r"|трех дтп|три эвакуатора|проезд на красный|в миллиметре от", re.I)
_VIEWER_WALL_RE = re.compile(
    r"зрител|сотни людей|весь чат|весь наш чат|весь стрим|на стриме|в этой игре|в интернете"
    r"|виртуальн|пиксельн|в папке|алгоритм|выключит раци|куда вы все пропада|реально в кабине"
    r"|живые ли|ты вообще человек|за вами сейчас", re.I)
# 04.12 (разбор стрима #23, пул reactions.viewer.troll): подкол/провокация зрителя В АДРЕС
# самого водителя («одета?», «трезвый?», «красные труселя?»). Проверяется ПОСЛЕ roast/wall —
# они про стримера и экран. Текст уже нормализован (lower + ё->е). «ты поел»/«поела» — с
# границей слова, чтобы «где поесть, суп есть?» (обычный food-вопрос) сюда не попадал.
_VIEWER_TROLL_RE = re.compile(
    r"одет[аы]?\b|в трус|трусел|без штанов|гол(ая|ый)|трезв|выпил|бух(ой|аешь|нул)|пьян"
    r"|мало подписчик|мало слушател|ты глух|глуховат|мрачн|строг(ая|ий)|надоел плов|в кредит"
    r"|успеешь на свадьб|ты поел|поела\b|йогурт|скучн[оа]|сплетн|дешев.*заправк|сам.*штраф"
    r"|в кадре|в америк|по-английски|по английски"
    # 16.12 (стрим #27): «какой у тебя размер груди?» — troll, а не dunno; голое «груд» не берём —
    # «в груди колет» бытовое, сюда не попадает; «бюст» — стемом (бюста/бюсте)
    r"|размер.{0,12}груд|сиськ|бюст|лифчик", re.I)


def classify_viewer_kind(text, intent=None):
    """02.12 (stream_chat_reply_pilot): текст обращения зрителя -> озвученный пул
    reactions.viewer: "roast_driver" (подкол стримера в 3-м лице про вождение/косяки),
    "fourth_wall" (четвёртая стена: экран/зрители/игра; интент "bot" — про самих персонажей —
    сюда НЕ входит), 04.12: "troll" (подкол/провокация в адрес самого водителя — «одета?»,
    «трезвый?»; ниже roast/wall по приоритету), иначе None (обычный ответ — пул
    reactions.viewer.reply)."""
    t = (text or "").lower().replace("ё", "е")
    if _VIEWER_ROAST_RE.search(t):
        return "roast_driver"
    if intent != "bot" and _VIEWER_WALL_RE.search(t):
        return "fourth_wall"
    if _VIEWER_TROLL_RE.search(t):
        return "troll"
    return None


class ChatRouter:
    """Маршрутизатор сообщений чата -> события эфира.

    ingest(msg, now, log=None) — фильтры (дубликат id, бот, пустой текст), разбор (позывной/«!»-команда),
    складывает событие в pending (deque maxlen=4, переполнение вытесняет старейшее); принятие и
    неизвестные «!»-команды пишет в log (03.12, разбор стрима #22 — диагностика «чат молчит»).
    pop_ready(now, in_range_fn, is_night_fn, log) — первое подходящее по кулдаунам событие
    (или None); кулдауны здесь НЕ фиксируются.
    commit(ev, now) — фиксация кулдаунов после того, как эфир реально взял событие."""

    BOTS = ("nightbot", "streamelements", "moobot", "fossabot", "streamlabs",
            "wizebot", "soundalerts", "botrix", "sery_bot", "streamholics")

    # 04.12 (разбор стрима #23): дефолтные кулдауны ужаты (глоб. 35->20, зритель 120->45,
    # актёр 90->35) — чат на стриме ждал ответа слишком долго; max_age_s прежний (90).
    def __init__(self, global_cool_s=20.0, user_cool_s=45.0, actor_cool_s=35.0,
                 ad_cool_s=300.0, mystic_cool_s=300.0, rollcall_cool_s=180.0,
                 max_age_s=90.0, allow_roast=True):
        self.global_cool_s = float(global_cool_s)
        self.user_cool_s = float(user_cool_s)
        self.actor_cool_s = float(actor_cool_s)
        self.ad_cool_s = float(ad_cool_s)
        self.mystic_cool_s = float(mystic_cool_s)
        self.rollcall_cool_s = float(rollcall_cool_s)
        self.max_age_s = float(max_age_s)
        self.allow_roast = bool(allow_roast)
        self.seen_ids = deque(maxlen=300)
        self.pending = deque(maxlen=4)
        self.last_global = -1e9
        self._user_last = {}        # (platform, author.lower()) -> ts
        self._actor_last = {}       # who -> ts
        self._ad_last = -1e9
        self._mystic_last = -1e9
        self._rollcall_last = -1e9

    def parse_action(self, text):
        """Текст зрителя -> действие эфира (dict) или None (игнор). «!»-команды — первым словом;
        иначе позывной через intents.understand; болтовня без адресата игнорируется."""
        text = (text or "").strip()
        if not text:
            return None
        low = text.lower()
        # 04.12 (разбор стрима #23): хвостовая пунктуация первого токена не мешает команде —
        # «!анекдот!» / «!перекличка?» распознаются как «!анекдот» / «!перекличка»
        first = low.split(" ", 1)[0].rstrip(".,!?:;…")
        if first in ("!реклама", "!ad", "!ads"):
            return {"kind": "ad", "who": None, "text": text, "target": "!реклама"}
        if first in ("!перекличка", "!кто", "!who"):
            return {"kind": "rollcall", "who": None, "text": "кто в эфире", "target": "!перекличка"}
        if first in ("!байка", "!мистика", "!story"):
            return {"kind": "mystic", "who": None, "text": text, "target": "!байка"}
        if first in ("!анекдот", "!шутка", "!joke"):
            return {"kind": "joke", "who": None, "text": "расскажи анекдот", "target": "!анекдот"}
        if first in ("!бухгалтерия", "!бух", "!людмила"):
            after = text.split(" ", 1)[1].strip() if " " in text else ""
            if not after:
                body = "бухгалтерия, как дела"
            elif intents.understand(after)[1] == "buh":
                body = after                     # адресат уже в тексте — не дублируем
            else:
                body = f"бухгалтерия, {after}"   # иначе op._decide потеряет адресата buh
            return {"kind": "buh", "who": "buh", "text": body, "target": "Бухгалтерии"}
        # 04.12 (разбор стрима #23): строка с «!», не совпавшая с командами, разбирается как
        # обычное обращение БЕЗ ведущего «!» — «!Студент, куда едешь?» / «!Янек привет!»
        # адресуются водителю. Пустой остаток («!», «!?!») — игнор; без адресата — по-прежнему
        # None, чтобы ingest() залогировал неизвестную команду.
        probe = text.lstrip("!").strip() if text.startswith("!") else text
        if not probe:
            return None
        intent, who = intents.understand(probe)
        if who is None:
            return None                     # болтовня зрителей между собой — игнор
        if re.search(r"\bзаметк[а-яё]*", low) \
                or intent in ("stream", "stream_on", "stream_off", "hush"):
            return None                     # служебная диктовка/режим стрима/«помолчим» — не для чата
        if not self.allow_roast and intent in ("rude", "mock", "swear"):
            return None
        return {"kind": "buh" if who == "buh" else "actor", "who": who,
                "intent": intent, "text": probe, "target": who,
                "viewer_kind": classify_viewer_kind(probe, intent)}

    def ingest(self, msg, now, log=None):
        """Сообщение из chat_q -> pending. -> bool (принято в очередь).
        03.12: принятие и неизвестная «!»-команда пишутся в log — в журнале видно, что чат
        дошёл до маршрутизатора (разбор стрима #22: «зрители писали, рация молчала»)."""
        log = log or (lambda m: None)
        if not isinstance(msg, dict):
            return False
        mid = msg.get("id") or ""
        if mid:
            if mid in self.seen_ids:
                return False                # дубликат (перечитанная страница чата)
            self.seen_ids.append(mid)
        author = (msg.get("author") or "").strip()
        text = (msg.get("text") or "").strip()
        if not text:
            return False
        if author.lower() in self.BOTS:
            return False
        act = self.parse_action(text)
        if act is None:
            if text.startswith("!"):
                log(f"чат-эфир: неизвестная команда от {safe_author(author)} — пропуск")
            return False
        ev = dict(act)
        ev.update({"ts": float(now), "platform": msg.get("platform") or "?",
                   "author": author})
        self.pending.append(ev)             # maxlen=4: переполнение вытесняет старейшее
        log(f"чат-эфир: принято {ev['platform']}:{safe_author(author)} → {ev['kind']}:{ev['target']}")
        return True

    def pop_ready(self, now, in_range_fn=None, is_night_fn=None, log=None):
        """Первое созревшее событие или None. Протухшие (> max_age_s) выкидываются.
        Событие, отклонённое по зоне/дневной мистике, удаляется БЕЗ сжигания глобального
        кулдауна; кулдауны фиксирует только commit()."""
        log = log or (lambda m: None)
        while self.pending and now - self.pending[0]["ts"] > self.max_age_s:
            old = self.pending.popleft()
            log(f"чат-эфир: протухло (>{self.max_age_s:.0f} с) {old['platform']}:"
                f"{safe_author(old.get('author', ''))} → {old['target']}")
        if now - self.last_global < self.global_cool_s:
            return None
        for ev in list(self.pending):
            ukey = (ev["platform"], (ev["author"] or "").lower())
            if now - self._user_last.get(ukey, -1e9) < self.user_cool_s:
                continue                    # зритель на кулдауне — следующий
            kind = ev["kind"]
            if kind == "ad":
                if now - self._ad_last < self.ad_cool_s:
                    continue
            elif kind == "rollcall":
                if now - self._rollcall_last < self.rollcall_cool_s:
                    continue
            elif kind == "mystic":
                if is_night_fn is not None and not is_night_fn():
                    self.pending.remove(ev)
                    log("чат-эфир: !байка днём — пропуск")
                    continue                # глобальный кулдаун не жжём
                if now - self._mystic_last < self.mystic_cool_s:
                    continue
            elif kind == "actor":
                if in_range_fn is not None and not in_range_fn(ev["who"]):
                    self.pending.remove(ev)
                    log(f"чат-эфир: {ev['who']} вне зоны — пропуск")
                    continue                # глобальный кулдаун не жжём
                if now - self._actor_last.get(ev["who"], -1e9) < self.actor_cool_s:
                    continue
            self.pending.remove(ev)
            return ev
        return None

    def commit(self, ev, now):
        """Эфир взял событие — фиксируем глобальный, пользовательский и профильный кулдауны."""
        now = float(now)
        self.last_global = now
        self._user_last[(ev["platform"], (ev["author"] or "").lower())] = now
        kind = ev["kind"]
        if kind == "ad":
            self._ad_last = now
        elif kind == "rollcall":
            self._rollcall_last = now
        elif kind == "mystic":
            self._mystic_last = now
        elif kind == "actor":
            self._actor_last[ev["who"]] = now
