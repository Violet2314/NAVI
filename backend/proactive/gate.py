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

    def should_speak(self, trigger: Trigger, now: datetime | None = None) -> tuple[bool, str]:
        now = now or self.now()
        with self._lock:
            self._refresh()
            self._reset_daily_log(now)
            if self._silent_until and now < self._silent_until:
                return False, f"silent_mode ({self._silent_until.isoformat()})"
            start, end = self.quiet_hours
            quiet = start <= now.hour < end if start < end else (now.hour >= start or now.hour < end) if start > end else False
            if quiet:
                return False, f"quiet_hours ({start}:00-{end}:00)"
            if self._last_user_at and (now - self._last_user_at).total_seconds() < C.USER_ACTIVITY_GRACE_SEC:
                return False, "user_active"
            if self._last_sent_at and (now - self._last_sent_at).total_seconds() < self.min_interval_minutes * 60:
                return False, "global_cooldown"
            if len(self._proactive_log) >= self.max_daily_proactive:
                return False, "daily_limit"
            pause = self._topic_pauses.get(trigger.type)
            if pause and now < datetime.fromisoformat(pause):
                return False, f"topic_cooldown ({pause})"
            adjusted = self._get_adjusted_threshold(trigger.type, now)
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

    def record_proactive(self, trigger_type: str, strategy_type: str, now: datetime | None = None):
        with self.transaction():
            now = now or self.now()
            self._reset_daily_log(now)
            self._last_sent_at = now
            self._proactive_log.append({"trigger_type": trigger_type, "strategy_type": strategy_type, "time": now})

    def adjust_threshold(self, trigger_type: str, delta: float):
        if not math.isfinite(delta):
            raise ValueError("Threshold adjustment must be finite")
        if delta == 0:
            return  # Do not refresh an old preference's age for an ambiguous signal.
        with self.transaction():
            now = self.now()
            offset = self._effective_offset(trigger_type, now) + delta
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

    def learn(self, trigger_type: str, feedback: str, quiet_hours: float | None = None, *, source: str = "explicit") -> dict:
        """A bounded threshold change plus a time-based pause, independent of patrols."""
        if feedback not in {"accept", "reject", "ignore"}:
            raise ValueError("Feedback must be accept, reject or ignore")
        with self.transaction():
            before = self._get_adjusted_threshold(trigger_type)
            if quiet_hours is not None:
                # Quiet specifies availability, not whether this content was useful.
                self.enter_silent_mode(quiet_hours)
                source = "quiet"
                pause = None
            elif feedback == "accept":
                self.adjust_threshold(trigger_type, C.FEEDBACK_ACCEPT_DELTA)
                self._ignore_streaks[trigger_type] = 0
                pause = C.FEEDBACK_ACCEPT_TOPIC_PAUSE_SEC
            elif feedback == "reject":
                self.adjust_threshold(trigger_type, C.FEEDBACK_REJECT_DELTA)
                self._ignore_streaks[trigger_type] = 0
                pause = C.FEEDBACK_REJECT_TOPIC_PAUSE_SEC
            elif feedback == "ignore":
                streak = min(self._current_ignore_streak(trigger_type, self.now()) + 1, 8)
                self._ignore_streaks[trigger_type] = streak
                self._ignore_updated_at[trigger_type] = self.now().isoformat()
                self.adjust_threshold(trigger_type, C.FEEDBACK_TIMEOUT_DELTA if source == 'timeout' else C.FEEDBACK_IGNORE_DELTA)
                pause = min(C.FEEDBACK_IGNORE_PAUSE_MAX_SEC,
                            C.FEEDBACK_IGNORE_PAUSE_SEC + C.FEEDBACK_IGNORE_PAUSE_STEP_SEC * (streak - 1))
            else:
                raise ValueError("Feedback must be accept, reject or ignore")
            if pause is not None:
                self.pause_topic(trigger_type, pause)
            from proactive.settings import current_settings
            return {"policy_version": 3, "evidence_source": source, "policy": current_settings(),
                    "threshold_before": before, "threshold_after": self._get_adjusted_threshold(trigger_type),
                    "topic_paused_until": self._topic_pauses.get(trigger_type),
                    "ignore_streak": self._ignore_streaks.get(trigger_type, 0),
                    "silent_until": self._silent_until.isoformat() if self._silent_until else None}

    def _effective_offset(self, trigger_type: str, now: datetime) -> float:
        offset = self._threshold_offsets.get(trigger_type, 0.0)
        updated_at = self._offset_updated_at.get(trigger_type)
        if updated_at:
            age = max(0.0, (now - datetime.fromisoformat(updated_at)).total_seconds())
            offset *= 2 ** (-age / C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        return offset

    def _current_ignore_streak(self, trigger_type: str, now: datetime) -> int:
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
            return {"is_silent": bool(self._silent_until and now < self._silent_until),
                    "silent_until": self._silent_until.isoformat() if self._silent_until else None,
                    "today_count": len(self._proactive_log), "max_daily": self.max_daily_proactive,
                    "threshold_offsets": {key: round(self._effective_offset(key, now), 6) for key in self._threshold_offsets},
                    "topic_pauses": {key: value for key, value in self._topic_pauses.items() if now < datetime.fromisoformat(value)},
                    "ignore_streaks": {key: self._current_ignore_streak(key, now) for key in self._ignore_streaks}}
