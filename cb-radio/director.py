# -*- coding: utf-8 -*-
"""AI Director (Ступень 1): кривая темпа рейса, utility-скоринг колоды, микро-арки и AbsenceTracker.

Пилоты (по умолчанию выключены в DEFAULT_CFG):
- director_pilot: tension/boredom, gap_multiplier, suppress_noise, score_item в Deck.draw;
- return_back_pilot: локальный счётчик отсутствия (director_state.json — НЕ state.json/bonds.json).

Часы: now — реальные секунды (time.monotonic()) для темпа/хуков; now_ts — wall-clock
(time.time()) только для AbsenceTracker. Новых оффсетов телеметрии модуль не читает.
"""
import time
from pathlib import Path

import json_store

ROOT = Path(__file__).resolve().parent

# Пики напряжения (+0.35..+0.60) и тихое окно после пика
EVENT_TENSION = {
    "fine": 0.35,
    "rude": 0.40,
    "no_lights": 0.50,
    "avoid_sleeping": 0.50,
    "help": 0.55,
    "crash": 0.60,
}
PHRASE_KINDS = frozenset({"phrase", "scene", "talk", "chatter", "joke", "meme"})
QUIET_AFTER_PEAK_S = 110.0
FINE_RECENT_S = 180.0

# Трекинг дорожной обстановки по проверенным сигналам
JAM_SPEED_MIN = 0.5
JAM_SPEED_MAX = 6.0
JAM_AFTER_S = 45.0
JAM_RECENT_S = 120.0
STOPPED_SPEED = 1.0
STOPPED_AFTER_S = 30.0
RAIN_FLAG_HOLD_S = 30.0
NIGHT_START_MIN = 23 * 60
NIGHT_END_MIN = 5 * 60

# Динамика кривой темпа (на реальных секундах езды)
TENSION_DECAY_PER_S = 0.012       # 0.60 -> 0 за ~50 с
HIGH_BEAM_TENSION = 0.15
BOREDOM_RATE_PER_S = 0.005        # ровная езда: 0 -> 0.65 за ~130 с
BOREDOM_PHRASE_DROP = 0.25

# Utility-скоринг Deck.draw (отрицательный = раньше в min())
BOREDOM_SCENE_MIN = 0.65
TENSION_LONG_SCENE_MIN = 0.50
LONG_SCENE_LINES = 6              # scene.json: 1 элемент actors = 1 реплика сценки
NIGHT_ACTORS = frozenset({"ten", "sova", "lisa"})
STORYTELLERS = frozenset({"mihalych", "boroda", "professor", "rustam"})

CONTEXT_FLAGS = ("rain", "night", "fine_recent", "jam_recent", "low_fuel")
HOOK_TTL_S = 3600.0
TOUCH_MIN_INTERVAL_S = 300.0


def _noop_log(_msg):
    pass


def is_night_min(game_min):
    """Игровые минуты -> True в ночном окне 23:00..05:00 (game_min % 1440)."""
    if game_min is None:
        return False
    m = float(game_min) % 1440.0
    return m >= NIGHT_START_MIN or m < NIGHT_END_MIN


def return_tier_for_hours(hours):
    """Пороги отсутствия: <20ч — нет; 20..72ч — d1; 72..336ч — d3; 336..1440ч — m1; >=1440ч — m2plus."""
    if hours < 20.0:
        return None
    if hours < 72.0:
        return "d1"
    if hours < 336.0:
        return "d3"
    if hours < 1440.0:
        return "m1"
    return "m2plus"


class AbsenceTracker:
    """Локальный счётчик отсутствия игрока в отдельном director_state.json (атомарно через json_store)."""

    def __init__(self, state_path, *, log=None):
        self.state_path = Path(state_path)
        self.log = log or _noop_log
        self.pending_return_tier = None
        self._last_touch = 0.0

    def _load(self):
        try:
            data = json_store.load_json(self.state_path, log=self.log)
        except Exception as e:
            self.log(f"режиссёр: не смог прочитать {self.state_path.name}: {e!r}")
            return None
        return data if isinstance(data, dict) else None

    def _save(self, data):
        try:
            json_store.save_json(self.state_path, data, log=self.log)
            return True
        except OSError as e:
            self.log(f"режиссёр: не смог сохранить {self.state_path.name}: {e!r}")
            return False

    def check_return(self, now_ts=None):
        """При старте сессии: первый запуск пишет last_seen_ts и возвращает None; иначе тир отсутствия.
        Найденный тир держится в pending_return_tier до clear_pending() (проигрывания или сброса)."""
        now_ts = time.time() if now_ts is None else float(now_ts)
        data = self._load()
        last = data.get("last_seen_ts") if data else None
        if not isinstance(last, (int, float)) or isinstance(last, bool) or last <= 0:
            if self._save({"v": 1, "last_seen_ts": now_ts}):
                self._last_touch = now_ts
            self.pending_return_tier = None
            return None
        hours = max(0.0, (now_ts - float(last)) / 3600.0)
        tier = return_tier_for_hours(hours)
        if self.pending_return_tier is None:
            self.pending_return_tier = tier
        return self.pending_return_tier

    def touch(self, now_ts=None):
        """Обновить last_seen_ts не чаще раза в 300 с. pending_return_tier не сбрасывает."""
        now_ts = time.time() if now_ts is None else float(now_ts)
        if self._last_touch and 0.0 <= now_ts - self._last_touch < TOUCH_MIN_INTERVAL_S:
            return False
        data = self._load() or {}
        data["v"] = 1
        data["last_seen_ts"] = now_ts
        ok = self._save(data)
        if ok:
            self._last_touch = now_ts
        return ok

    def clear_pending(self):
        """Сбросить ожидающее возвращение (после проигрывания или если пул ещё не озвучен)."""
        tier, self.pending_return_tier = self.pending_return_tier, None
        return tier


class Director:
    """Кривая темпа рейса (tension/boredom), utility-скоринг колоды, хуки рейса и возвращение."""

    def __init__(self, root=None, *, log=None):
        self.root = Path(root) if root is not None else ROOT
        self.log = log or _noop_log
        self.state_path = self.root / "director_state.json"
        self.absence = AbsenceTracker(self.state_path, log=self.log)
        self.tension = 0.0
        self.boredom = 0.0
        self.quiet_after_peak_until = 0.0
        self.last_fine_at = -1e9
        self.last_high_beam_at = -1e9
        self._lights_high_prev = False
        self.wipers = False
        self._last_wipers_at = -1e9
        self.night = False
        self.low_fuel = False
        self.hazards = False
        self.park_brake = False
        self.dest = None
        self.crawl_s = 0.0
        self.stopped_s = 0.0
        self.stopped = False
        self.jam_until = -1e9
        self.hooks = []
        self.last_tick_at = None
        self._bored_logged = False
        self._suppress_logged_until = 0.0

    # ---- события и кривая темпа ----
    def on_event(self, kind, now=None):
        """Пиковые события поднимают tension и открывают тихое окно 110 с; фраза/сценка снижает boredom."""
        now = time.monotonic() if now is None else float(now)
        kind = str(kind or "")
        if kind == "fine":
            self.last_fine_at = now
        bump = EVENT_TENSION.get(kind)
        if bump is not None:
            self.tension = min(1.0, self.tension + bump)
            self.quiet_after_peak_until = max(self.quiet_after_peak_until, now + QUIET_AFTER_PEAK_S)
            self.log(f"режиссёр: пик {kind} (tension={self.tension:.2f}, тихое окно {QUIET_AFTER_PEAK_S:.0f} с)")
        elif kind in PHRASE_KINDS:
            self.boredom = max(0.0, self.boredom - BOREDOM_PHRASE_DROP)

    def tick(self, now, dt, *, wipers=False, lights_high=False, pspeed=0.0,
             game_min=None, driving=True, low_fuel=False, hazards=False, park_brake=False):
        """Шаг темпа по реальному dt (сек). Только проверенные сигналы; low_fuel/hazards/park_brake —
        опциональные поля на будущее (без чтения новых оффсетов телеметрии)."""
        now = float(now)
        dt = max(0.0, float(dt))
        pspeed = max(0.0, float(pspeed or 0.0))
        self.last_tick_at = now
        self.wipers = bool(wipers)
        if self.wipers:
            self._last_wipers_at = now
        lights_high = bool(lights_high)
        if lights_high and not self._lights_high_prev:
            self.last_high_beam_at = now
            self.tension = min(1.0, self.tension + HIGH_BEAM_TENSION)
        self._lights_high_prev = lights_high
        self.night = is_night_min(game_min)
        self.low_fuel = bool(low_fuel)
        self.hazards = bool(hazards)
        self.park_brake = bool(park_brake)

        if not driving:
            self.crawl_s = 0.0
            self.stopped_s = 0.0
        elif JAM_SPEED_MIN <= pspeed <= JAM_SPEED_MAX:
            self.crawl_s += dt
            self.stopped_s = 0.0
            if self.crawl_s >= JAM_AFTER_S:
                self.jam_until = max(self.jam_until, now + JAM_RECENT_S)
        elif pspeed < STOPPED_SPEED:
            self.stopped_s += dt
            self.crawl_s = 0.0
        else:
            self.crawl_s = 0.0
            self.stopped_s = 0.0
        self.stopped = bool(driving and self.stopped_s >= STOPPED_AFTER_S)

        if dt > 0.0:
            self.tension = max(0.0, self.tension - TENSION_DECAY_PER_S * dt)
            if driving and pspeed > JAM_SPEED_MAX:
                if self.tension >= 0.50:
                    self.boredom = max(0.0, self.boredom - 0.02 * dt)
                else:
                    rate = BOREDOM_RATE_PER_S * (0.5 if self.wipers else 1.0)
                    self.boredom = min(1.0, self.boredom + rate * dt)
            elif not driving or self.stopped:
                self.boredom = max(0.0, self.boredom - 0.005 * dt)

        if self.boredom >= BOREDOM_SCENE_MIN and not self._bored_logged:
            self.log(f"режиссёр: режим скуки (boredom={self.boredom:.2f}, тяну сценки/истории, пауза x{self.gap_multiplier(now):.2f})")
            self._bored_logged = True
        elif self.boredom < 0.40:
            self._bored_logged = False

    def gap_multiplier(self, now=None):
        """Множитель паузы эфира в [0.75, 1.45]: скука сжимает до 0.75x, напряжение растягивает до 1.45x."""
        bored = max(0.0, (self.boredom - 0.30) / 0.70)
        tense = max(0.0, (self.tension - 0.20) / 0.80)
        return min(1.45, max(0.75, 1.0 - 0.25 * bored + 0.45 * tense))

    def suppress_noise(self, now=None):
        """True при tension >= 0.55 или в тихом окне 110 с после пика."""
        now = time.monotonic() if now is None else float(now)
        return bool(self.tension >= 0.55 or now < self.quiet_after_peak_until)

    # ---- utility-скоринг Deck.draw (Hades) ----
    def score_item(self, item, actors, roles, now=None):
        """Сдвиг ключа min() в [-0.6, +0.6]: скука тянет сценки/истории, ночь — ночных актёров,
        напряжение штрафует длинные сценки."""
        actors = list(actors or ())
        is_scene = str(item).startswith("scene/")
        is_story = str(item).startswith("story/") or bool(actors and actors[0] in STORYTELLERS)
        score = 0.0
        if self.boredom >= BOREDOM_SCENE_MIN and (is_scene or is_story):
            score -= 0.45
        if self.night and any(a in NIGHT_ACTORS for a in actors):
            score -= 0.20
        if self.tension >= TENSION_LONG_SCENE_MIN and is_scene and len(actors) >= LONG_SCENE_LINES:
            score += 0.40
        return min(0.6, max(-0.6, score))

    # ---- микро-арки рейса ----
    def register_hook(self, tag, actor, now=None, delay_s=1200.0, cond=None):
        """Завязка рейса: сработает не раньше now + delay_s, если cond (строка-флаг или callable) истинно."""
        now = time.monotonic() if now is None else float(now)
        hook = {
            "tag": str(tag),
            "actor": actor,
            "created_at": float(now),
            "due_at": float(now) + max(0.0, float(delay_s)),
            "cond": cond,
        }
        self.hooks.append(hook)
        return hook

    def _cond_ok(self, cond, now):
        if cond is None:
            return True
        if callable(cond):
            try:
                return bool(cond(self, now))
            except TypeError:
                return bool(cond(self))
        name = str(cond)
        if name in self.context_flags(now):
            return True
        return bool(getattr(self, name, False))

    def pop_due_callback(self, now=None):
        """Забрать первый созревший коллбэк с выполненным условием (или None). Просроченные >1 ч чистятся."""
        now = time.monotonic() if now is None else float(now)
        self.hooks = [h for h in self.hooks if now - h["created_at"] <= HOOK_TTL_S]
        for i, h in enumerate(self.hooks):
            if now >= h["due_at"] and self._cond_ok(h["cond"], now):
                self.hooks.pop(i)
                self.log(f"режиссёр: коллбэк {h['tag']} ({h['actor']})")
                return dict(h)
        return None

    # ---- сцепка со Ступенью 2 ----
    def context_flags(self, now=None):
        """Кортеж активных флагов из {'rain', 'night', 'fine_recent', 'jam_recent', 'low_fuel'}."""
        now = time.monotonic() if now is None else float(now)
        active = set()
        if self.wipers and now - self._last_wipers_at <= RAIN_FLAG_HOLD_S:
            active.add("rain")
        if self.night:
            active.add("night")
        if now - self.last_fine_at < FINE_RECENT_S:
            active.add("fine_recent")
        if self.crawl_s >= JAM_AFTER_S or now < self.jam_until:
            active.add("jam_recent")
        if self.low_fuel:
            active.add("low_fuel")
        return tuple(f for f in CONTEXT_FLAGS if f in active)

    # ---- возвращение игрока ----
    @property
    def pending_return_tier(self):
        return self.absence.pending_return_tier

    def check_return(self, now_ts=None):
        return self.absence.check_return(now_ts)

    def touch(self, now_ts=None):
        return self.absence.touch(now_ts)

    def clear_pending(self):
        return self.absence.clear_pending()
