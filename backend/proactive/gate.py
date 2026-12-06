"""Deterministic interruption policy, persisted atomically with feedback outcomes."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from proactive import constants as C
from proactive.triggers import Trigger


class GateKeeper:
    def __init__(self, db_path: str, min_interval_minutes: int = C.GATE_MIN_INTERVAL_MIN,
                 max_daily_proactive: int = C.GATE_MAX_DAILY_PROACTIVE,
                 quiet_hours: tuple[int, int] = (C.GATE_QUIET_HOURS_START, C.GATE_QUIET_HOURS_END),
                 base_threshold: float = C.GATE_BASE_THRESHOLD,
                 clock: Callable[[], datetime] | None = None):
        self.db_path = db_path
        self.min_interval_minutes = min_interval_minutes
        self.max_daily_proactive = max_daily_proactive
        self.quiet_hours = quiet_hours
        self.base_threshold = base_threshold
        self.now = clock or datetime.now
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path, timeout=10)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS proactive_gate_state(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("""CREATE TABLE IF NOT EXISTS proactive_learning_effects (
                event_id TEXT NOT NULL, revision INTEGER NOT NULL, scope_key TEXT NOT NULL,
                feedback TEXT NOT NULL, source TEXT NOT NULL, delta REAL NOT NULL,
                learned_at TEXT NOT NULL, half_life_sec INTEGER NOT NULL, pause_until TEXT,
                active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(event_id,revision))""")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_proactive_effect_scope ON proactive_learning_effects(scope_key,active,learned_at)')
            conn.execute("BEGIN IMMEDIATE")
            self._read_state(conn)
            # Anchor pre-decay state once. Restarting must not restart the clock.
            missing = self._threshold_offsets.keys() - self._offset_updated_at.keys()
            if missing:
                for trigger_type in missing:
                    self._offset_updated_at[trigger_type] = self.now().isoformat()
                self._write_state(conn)

    def _read_state(self, conn):
        row = conn.execute("SELECT value FROM proactive_gate_state WHERE id=1").fetchone()
        state = json.loads(row[0]) if row else {}
        self._threshold_offsets = state.get("offsets", {})
        self._offset_updated_at = state.get("offset_updated_at", {})
        self._topic_pauses = state.get("topic_pauses", {})
        self._ignore_streaks = state.get("ignore_streaks", {})
        self._ignore_updated_at = state.get("ignore_updated_at", {})
        self._topic_preferences = state.get("topic_preferences", {})
        self._silent_until = datetime.fromisoformat(state["silent_until"]) if state.get("silent_until") else None
        self._last_sent_at = datetime.fromisoformat(state["last_sent_at"]) if state.get("last_sent_at") else None
        self._last_user_at = datetime.fromisoformat(state["last_user_at"]) if state.get("last_user_at") else None
        self._last_reset_date = state.get("date")
        self._proactive_log = [{**entry, "time": datetime.fromisoformat(entry["time"])}
                               for entry in state.get("log", [])]

    def _write_state(self, conn):
        state = {"offsets": self._threshold_offsets, "offset_updated_at": self._offset_updated_at,
                 "topic_pauses": self._topic_pauses, "ignore_updated_at": self._ignore_updated_at,
                 "ignore_streaks": self._ignore_streaks, "date": self._last_reset_date,
                 "topic_preferences": self._topic_preferences,
                 "silent_until": self._silent_until.isoformat() if self._silent_until else None,
                 "last_sent_at": self._last_sent_at.isoformat() if self._last_sent_at else None,
                 "last_user_at": self._last_user_at.isoformat() if self._last_user_at else None,
                 "log": [{**entry, "time": entry["time"].isoformat()} for entry in self._proactive_log]}
        conn.execute("INSERT INTO proactive_gate_state VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                     (json.dumps(state),))

    @contextmanager
    def transaction(self):
        """Do not await inside this synchronous context. Feedback and effect commit together.

        BEGIN IMMEDIATE prevents lost updates by a second writer; nested calls use
        the same connection. On rollback the in-memory projection is restored too.
        """
        with self._lock:
            if self._connection is not None:
                yield self._connection
                return
            with closing(sqlite3.connect(self.db_path, timeout=10)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                self._read_state(conn)
                self._connection = conn
                try:
                    yield conn
                    self._write_state(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    self._read_state(conn)
                    raise
                finally:
                    self._connection = None

    def _refresh(self):
        if self._connection is None:
            with closing(sqlite3.connect(self.db_path)) as conn:
                self._read_state(conn)

    def _reset_daily_log(self, now: datetime):
        today = now.date().isoformat()
        if self._last_reset_date != today:
            self._proactive_log.clear()
            self._last_reset_date = today

    def should_speak(self, trigger: Trigger, now: datetime | None = None, *, delivery_id: str | None = None) -> tuple[bool, str]:
        now = now or self.now()
        with self._lock:
            self._refresh()
            self._reset_daily_log(now)
            if not self._topic_preferences.get(trigger.type, {}).get('enabled', True):
                return False, 'topic_disabled'
            if self._silent_until and now < self._silent_until:
                return False, f"silent_mode ({self._silent_until.isoformat()})"
            start, end = self.quiet_hours
            quiet = start <= now.hour < end if start < end else (now.hour >= start or now.hour < end) if start > end else False
            if quiet:
                return False, f"quiet_hours ({start}:00-{end}:00)"
            if self._last_user_at and (now - self._last_user_at).total_seconds() < C.USER_ACTIVITY_GRACE_SEC:
                return False, "user_active"
            own_delivery = delivery_id is not None and any(item.get('event_id') == delivery_id for item in self._proactive_log)
            if not own_delivery and self._last_sent_at and (now - self._last_sent_at).total_seconds() < self.min_interval_minutes * 60:
                return False, "global_cooldown"
            if not own_delivery and len(self._proactive_log) >= self.max_daily_proactive:
                return False, "daily_limit"
            from proactive.scope import policy_scope
            scope = policy_scope(trigger)
            pause = self._active_pause(scope)
            if pause and now < datetime.fromisoformat(pause):
                return False, f"topic_cooldown ({pause})"
            adjusted = self._get_adjusted_threshold(scope, now)
            if not math.isfinite(trigger.urgency) or trigger.urgency < adjusted:
                return False, f"urgency ({trigger.urgency:.2f} < {adjusted:.2f})"
            return True, "passed"

    def enter_silent_mode(self, duration_hours: float | None = None, now: datetime | None = None):
        duration = C.SILENT_MODE_DEFAULT_HOURS if duration_hours is None else duration_hours
        if isinstance(duration, bool) or not math.isfinite(duration) or not 0 < duration <= 24:
            raise ValueError("Quiet duration must be between 0 and 24 hours")
        with self.transaction():
            until = (now or self.now()) + timedelta(hours=duration)
            self._silent_until = max(self._silent_until or until, until)

    def exit_silent_mode(self):
        with self.transaction():
            self._silent_until = None

    @property
    def is_silent(self):
        with self._lock:
            self._refresh()
            return self._silent_until is not None and self.now() < self._silent_until

    def note_user_activity(self):
        with self.transaction():
            self._last_user_at = self.now()

    def record_proactive(self, trigger_type: str, strategy_type: str, now: datetime | None = None, *, event_id: str | None = None):
        with self.transaction():
            now = now or self.now()
            self._reset_daily_log(now)
            self._last_sent_at = now
            if event_id and any(item.get('event_id') == event_id for item in self._proactive_log):
                return
            self._proactive_log.append({"trigger_type": trigger_type, "strategy_type": strategy_type, "time": now, 'event_id': event_id})

    def adjust_threshold(self, trigger_type: str, delta: float):
        if not math.isfinite(delta):
            raise ValueError("Threshold adjustment must be finite")
        if delta == 0:
            return  # Do not refresh an old preference's age for an ambiguous signal.
        with self.transaction():
            now = self.now()
            offset = self._legacy_offset(trigger_type, now) + delta
            self._threshold_offsets[trigger_type] = round(max(C.GATE_THRESHOLD_OFFSET_MIN,
                                                             min(C.GATE_THRESHOLD_OFFSET_MAX, offset)), 6)
            previous = self._offset_updated_at.get(trigger_type)
            self._offset_updated_at[trigger_type] = max(now.isoformat(), previous or now.isoformat())

    def pause_topic(self, trigger_type: str, seconds: float):
        with self.transaction():
            until = self.now() + timedelta(seconds=seconds)
            previous = self._topic_pauses.get(trigger_type)
            if previous:
                until = max(until, datetime.fromisoformat(previous))
            self._topic_pauses[trigger_type] = until.isoformat()

    def learn(self, trigger_type: str, feedback: str, quiet_hours: float | None = None, *, source: str = "explicit",
              event_id: str | None = None, revision: int = 1, scope_key: str | None = None) -> dict:
        """A bounded threshold change plus a time-based pause, independent of patrols."""
        if feedback not in {"accept", "reject", "ignore"}:
            raise ValueError("Feedback must be accept, reject or ignore")
        scope = scope_key or trigger_type
        with self.transaction():
            before = self._get_adjusted_threshold(scope)
            delta, streak = 0.0, 0
            if quiet_hours is not None:
                # Quiet specifies availability, not whether this content was useful.
                self.enter_silent_mode(quiet_hours)
                source = "quiet"
                pause = None
            elif feedback == "accept":
                delta = C.FEEDBACK_ACCEPT_DELTA
                pause = C.FEEDBACK_ACCEPT_TOPIC_PAUSE_SEC
            elif feedback == "reject":
                delta = C.FEEDBACK_REJECT_DELTA
                pause = C.FEEDBACK_REJECT_TOPIC_PAUSE_SEC
            elif feedback == "ignore":
                streak = min(self._current_ignore_streak(scope, self.now()) + 1, 8)
                delta = C.FEEDBACK_TIMEOUT_DELTA if source == 'timeout' else C.FEEDBACK_IGNORE_DELTA
                pause = min(C.FEEDBACK_IGNORE_PAUSE_MAX_SEC,
                            C.FEEDBACK_IGNORE_PAUSE_SEC + C.FEEDBACK_IGNORE_PAUSE_STEP_SEC * (streak - 1))
            else:
                raise ValueError("Feedback must be accept, reject or ignore")
            if event_id is not None:
                until = (self.now() + timedelta(seconds=pause)).isoformat() if pause is not None else None
                self._connection.execute('INSERT INTO proactive_learning_effects VALUES(?,?,?,?,?,?,?,?,?,1)',
                    (event_id, revision, scope, feedback, source, delta, self.now().isoformat(),
                     C.FEEDBACK_OFFSET_HALF_LIFE_SEC, until))
            else:
                self.adjust_threshold(scope, delta)
                if quiet_hours is None:
                    self._ignore_streaks[scope] = streak
                    self._ignore_updated_at[scope] = self.now().isoformat()
                if pause is not None:
                    self.pause_topic(scope, pause)
            from proactive.settings import current_settings
            return {"policy_version": 4, "ledger_revision": revision if event_id else None,
                    "scope_key": scope, "evidence_source": source, "policy": current_settings(),
                    "threshold_before": before, "threshold_after": self._get_adjusted_threshold(scope),
                    "topic_paused_until": self._active_pause(scope), "ignore_streak": streak,
                    "silent_until": self._silent_until.isoformat() if self._silent_until else None}

    def _legacy_offset(self, trigger_type: str, now: datetime) -> float:
        offset = self._threshold_offsets.get(trigger_type, 0.0)
        updated_at = self._offset_updated_at.get(trigger_type)
        if updated_at:
            age = max(0.0, (now - datetime.fromisoformat(updated_at)).total_seconds())
            offset *= 2 ** (-age / C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        return offset

    def _effects(self, scope: str | None = None):
        query = 'SELECT * FROM proactive_learning_effects WHERE active=1'
        args = ()
        if scope is not None:
            query += ' AND scope_key=?'
            args = (scope,)
        query += ' ORDER BY learned_at DESC, rowid DESC'
        if self._connection is not None:
            return self._connection.execute(query, args).fetchall()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute(query, args).fetchall()

    def _effective_offset(self, scope: str, now: datetime) -> float:
        value = self._legacy_offset(scope, now)
        for effect in self._effects(scope):
            age = max(0.0, (now - datetime.fromisoformat(effect['learned_at'])).total_seconds())
            value += effect['delta'] * 2 ** (-age / effect['half_life_sec'])
        return max(C.GATE_THRESHOLD_OFFSET_MIN, min(C.GATE_THRESHOLD_OFFSET_MAX, value))

    def _active_pause(self, scope: str) -> str | None:
        pauses = [effect['pause_until'] for effect in self._effects(scope) if effect['pause_until']]
        if self._topic_pauses.get(scope):
            pauses.append(self._topic_pauses[scope])
        return max(pauses, default=None)

    def revoke_effect(self, event_id: str, revision: int):
        with self.transaction() as conn:
            conn.execute('UPDATE proactive_learning_effects SET active=0 WHERE event_id=? AND revision=?', (event_id, revision))

    def _current_ignore_streak(self, trigger_type: str, now: datetime) -> int:
        effects = [effect for effect in self._effects(trigger_type) if effect['source'] != 'quiet']
        if effects:
            count, previous = 0, now
            for effect in effects:
                if effect['source'] == 'quiet':
                    continue
                at = datetime.fromisoformat(effect['learned_at'])
                if effect['feedback'] != 'ignore' or (previous - at).total_seconds() >= C.FEEDBACK_IGNORE_STREAK_RESET_SEC:
                    return min(count, 8)
                count, previous = count + 1, at
            return min(count, 8)
        updated_at = self._ignore_updated_at.get(trigger_type)
        if not updated_at or (now - datetime.fromisoformat(updated_at)).total_seconds() >= C.FEEDBACK_IGNORE_STREAK_RESET_SEC:
            return 0
        return self._ignore_streaks.get(trigger_type, 0)

    def _get_adjusted_threshold(self, trigger_type: str, now: datetime | None = None) -> float:
        return round(max(0.1, min(0.9, self.base_threshold + self._effective_offset(trigger_type, now or self.now()))), 6)

    def get_stats(self):
        with self._lock:
            self._refresh()
            now = self.now()
            self._reset_daily_log(now)
            effects = self._effects()
            offset_scopes = self._threshold_offsets.keys() | {e['scope_key'] for e in effects if e['delta']}
            pause_scopes = self._topic_pauses.keys() | {e['scope_key'] for e in effects if e['pause_until']}
            streak_scopes = self._ignore_streaks.keys() | {e['scope_key'] for e in effects if e['feedback'] == 'ignore'}
            return {"is_silent": bool(self._silent_until and now < self._silent_until),
                    "silent_until": self._silent_until.isoformat() if self._silent_until else None,
                    "today_count": len(self._proactive_log), "max_daily": self.max_daily_proactive,
                    "threshold_offsets": {key: round(self._effective_offset(key, now), 6) for key in offset_scopes},
                    "topic_pauses": {key: self._active_pause(key) for key in pause_scopes
                                     if now < datetime.fromisoformat(self._active_pause(key))},
                    "ignore_streaks": {key: self._current_ignore_streak(key, now) for key in streak_scopes}}

    def topic_enabled(self, trigger_type: str) -> bool:
        with self._lock:
            self._refresh()
            return self._topic_preferences.get(trigger_type, {}).get('enabled', True)

    def set_topic_preference(self, trigger_type: str, enabled: bool, *, source: str = 'explicit_ui') -> dict:
        from proactive.scope import TOPIC_LABELS
        if trigger_type not in TOPIC_LABELS or type(enabled) is not bool:
            raise ValueError('Unknown topic or invalid preference')
        with self.transaction():
            self._topic_preferences[trigger_type] = {'enabled': enabled, 'source': source, 'updated_at': self.now().isoformat()}
        return {'trigger_type': trigger_type, **self._topic_preferences[trigger_type]}

    def list_topic_preferences(self) -> list[dict]:
        from proactive.scope import TOPIC_LABELS
        with self._lock:
            self._refresh()
            return [{'trigger_type': key, 'label': label, **self._topic_preferences.get(key, {'enabled': True, 'source': 'default'})}
                    for key, label in TOPIC_LABELS.items()]
