# -*- coding: utf-8 -*-
"""«Режиссёр за кадром» — стримерский подсказчик хуков для Shorts (streamer_director_pilot, 18.12).

Личный модуль: данные только в ROOT / "audio" / "personal_director" (не в git, в публичную сборку
не попадают). Если папки или озвученных хуков нет — available() == False, модуль полностью молчит
и ничего на диск не пишет.

Состояние использованных хуков — отдельный ROOT / "streamer_director_state.json", атомарно через
json_store.save_json (живые state.json / bonds.json / world_state.json / director_state.json не трогаем).
Часы: now — реальные секунды (time.monotonic()), таймеры считаются от передаваемого now.
"""
import json
import random
import time
from pathlib import Path

import json_store

BANK_DIR_NAME = "personal_director"
BANK_FILE = "hooks_bank.json"
STATE_FILE = "streamer_director_state.json"
PING_STEM = "intercom_ping"


def _noop_log(_msg):
    pass


class StreamerDirector:
    """Выдача хуков с редким таймером в режиме стрима: ping -> intro -> пауза -> hook."""

    def __init__(self, root, cfg=None, log=None):
        self.root = Path(root)
        self.cfg = cfg or {}
        self._log_cb = log if callable(log) else None
        self.dir = self.root / "audio" / BANK_DIR_NAME
        self.bank_path = self.dir / BANK_FILE
        self.state_path = self.root / STATE_FILE

        first_s = self.cfg.get("streamer_director_first_s", [240, 360])
        try:
            self.first_s = (float(first_s[0]), float(first_s[1]))
        except (TypeError, ValueError, IndexError, KeyError):
            self.first_s = (240.0, 360.0)
        try:
            self.min_s = float(self.cfg.get("streamer_director_min_s", 420))
            self.max_s = float(self.cfg.get("streamer_director_max_s", 660))
        except (TypeError, ValueError):
            self.min_s, self.max_s = 420.0, 660.0

        self.next_at = None
        self.used = set()
        self.last_id = None
        self.last_intro = None
        self._bank_sig = object()
        self._bank_cache = None
        self._load_state()

    # ------------------------------------------------------------------ служебное
    def _log(self, msg):
        """Наружу — только в переданный log() (без print/stderr: в neutral-сборке полная тишина)."""
        if self._log_cb is not None:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    def _load_state(self):
        try:
            data = json_store.load_json(self.state_path, log=_noop_log)
        except Exception:
            data = None
        if not isinstance(data, dict):
            return
        used = data.get("used")
        if isinstance(used, list):
            self.used = {x for x in used if isinstance(x, (int, str))}
        self.last_id = data.get("last_id")
        self.last_intro = data.get("last_intro")

    def _save_state(self):
        try:
            used_sorted = sorted(self.used)
        except TypeError:
            used_sorted = sorted(self.used, key=str)
        payload = {
            "v": 1,
            "used": used_sorted,
            "last_id": self.last_id,
            "last_intro": self.last_intro,
        }
        try:
            json_store.save_json(self.state_path, payload, log=_noop_log)
        except OSError as e:
            self._log(f"streamer_director: не смог сохранить {self.state_path.name}: {e!r}")

    def _bank(self):
        """hooks_bank.json с кэшем по (mtime_ns, size); битый/отсутствующий файл -> None без ошибок."""
        try:
            st = self.bank_path.stat()
        except OSError:
            self._bank_sig = None
            self._bank_cache = None
            return None
        sig = (st.st_mtime_ns, st.st_size)
        if sig == self._bank_sig:
            return self._bank_cache
        try:
            data = json.loads(self.bank_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            data = None
        self._bank_sig = sig
        self._bank_cache = data
        return data

    def _find_audio(self, name):
        """Файл звука по имени/stem из банка: .ogg или .wav (как cb_radio.snd); нет файла -> None."""
        if not name or not isinstance(name, str):
            return None
        p = self.dir / name
        if p.suffix.lower() in (".wav", ".ogg"):
            if p.is_file():
                return p
            alt_ext = ".ogg" if p.suffix.lower() == ".wav" else ".wav"
            alt = p.parent / (p.stem + alt_ext)
            return alt if alt.is_file() else None
        for ext in (".ogg", ".wav"):
            cand = p.parent / (p.name + ext)
            if cand.is_file():
                return cand
        return None

    def _hook_path(self, h):
        if not isinstance(h, dict):
            return None
        return self._find_audio(h.get("file"))

    # ------------------------------------------------------------------ публичное API
    def available(self):
        """True только если есть hooks_bank.json и хотя бы один хук с существующим .ogg/.wav."""
        b = self._bank()
        if not isinstance(b, dict):
            return False
        hooks = b.get("hooks")
        if not isinstance(hooks, list) or not hooks:
            return False
        for h in hooks:
            if self._hook_path(h) is not None:
                return True
        return False

    def on_stream_toggle(self, on, now):
        """Вкл стрима — первый хук через uniform(first_s); выкл — сброс next_at."""
        if on:
            self.next_at = float(now) + random.uniform(*self.first_s)
        else:
            self.next_at = None
        return self.next_at

    def _next_item(self, now):
        b = self._bank()
        if not isinstance(b, dict):
            return None
        hooks = [h for h in (b.get("hooks") or []) if isinstance(h, dict)]
        pool = []
        for h in hooks:
            hp = self._hook_path(h)
            if hp is not None and h.get("id") is not None:
                pool.append((h, hp))
        if not pool:
            return None

        unused = [(h, hp) for (h, hp) in pool if h["id"] not in self.used]
        if unused:
            cand = unused
        else:
            # все отработаны — сброс цикла, стык без повтора последнего хука
            self.used.clear()
            cand = [(h, hp) for (h, hp) in pool if h["id"] != self.last_id] or pool
        h, hook_path = random.choice(cand)
        self.used.add(h["id"])
        self.last_id = h["id"]

        # случайное вступление (не то же, что в прошлый раз), только с реальным звуком
        intros = []
        for i in (b.get("intros") or []):
            if not isinstance(i, dict):
                continue
            ip = self._find_audio(i.get("file"))
            if ip is not None:
                ikey = i.get("id") if i.get("id") is not None else i.get("file")
                intros.append((ikey, i, ip))
        intro_path, intro_text = None, ""
        if intros:
            fresh_i = [x for x in intros if x[0] != self.last_intro] or intros
            ikey, i_chosen, intro_path = random.choice(fresh_i)
            self.last_intro = ikey
            intro_text = str(i_chosen.get("text") or "")

        self.next_at = float(now) + random.uniform(self.min_s, self.max_s)
        self._save_state()
        return {
            "ping": self._find_audio(PING_STEM),
            "intro": intro_path,
            "intro_text": intro_text,
            "hook": hook_path,
            "id": h["id"],
            "text": str(h.get("text") or ""),
            "has_mat": bool(h.get("has_mat", False)),
        }

    def pop_ready(self, now, *, stream_on, driving, busy, suppressed):
        """Хук по таймеру в свободном эфире стрима, иначе None (таймер при блокировке не сгорает)."""
        if not stream_on or not driving or busy or suppressed or self.next_at is None:
            return None
        if now < self.next_at:
            return None
        if not self.available():
            return None
        return self._next_item(now)

    def trigger_now(self, now=None):
        """Ручной вызов следующего неиспользованного хука (минуя таймер и режим стрима)."""
        if not self.available():
            return None
        return self._next_item(time.monotonic() if now is None else now)

    def format_log_line(self, item):
        return f'[HOOK_PROMPT] #{item["id"]:02d} mat={"yes" if item["has_mat"] else "no"} text="{item["text"]}"'
