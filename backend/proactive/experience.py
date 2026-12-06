"""Durable observations and event-scoped feedback with bounded inference correction.

A delivery is not a read receipt. Only a visible UI acknowledgement (or a clear
reply to that delivery) starts the ignore timer. Unknown text stays unclassified;
later explicit evidence may supersede a weak inference through an effects ledger.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from proactive import constants as C
from proactive.gate import GateKeeper
from observability.trace import record


class FeedbackType:
    ACCEPT = "accept"
    REJECT = "reject"
    IGNORE = "ignore"


def _normal(text: str) -> str:
    return re.sub(r"[\s，。！？,.!?~～]+", "", text.casefold()).strip()


def quiet_duration(text: str) -> float | None:
    # Full commands only: '解释 stop 命令' and '不需要安静' are not quiet requests.
    normalized = _normal(text)
    if normalized in {
        "别烦我", "别吵", "安静", "安静一会儿", "安静一会", "请安静", "闭嘴", "别说了",
        "烦死了", "不要打扰", "请不要打扰", "先别打扰我", "暂时别打扰", "别打扰我",
        "让我安静一会儿", "shutup", "bequiet", "stopinterrupting", "leavemealone",
    }:
        return C.SILENT_MODE_DEFAULT_HOURS
    match = re.fullmatch(r'(?:请|让我)?(?:安静|别打扰我|不要打扰我)(\d+|一|两|二|三|四|五|六|十|十二|二十四|十五|三十|半)(小时|分钟)', normalized)
    if match:
        digits = {'一': 1, '两': 2, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6,
                  '十': 10, '十二': 12, '二十四': 24, '十五': 15, '三十': 30, '半': .5}
        number = digits.get(match[1], float(match[1]) if match[1].isdigit() else 0)
        hours = number if match[2] == '小时' else number / 60
        if 0 < hours <= 24:
            return hours
    return None


def requests_quiet(text: str) -> bool:
    return quiet_duration(text) is not None


class ExperienceLearner:
    def __init__(self, gate_keeper: GateKeeper):
        self.gate_keeper = gate_keeper
        with gate_keeper.transaction() as conn:
            schema = """
                CREATE TABLE IF NOT EXISTS proactive_events (
                    event_id TEXT PRIMARY KEY, trigger_type TEXT NOT NULL, strategy TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '', message_id INTEGER,
                    created_at TEXT NOT NULL, seen_at TEXT, status TEXT NOT NULL DEFAULT 'pending',
                    feedback TEXT, feedback_at TEXT, feedback_source TEXT, effect TEXT
                );
                CREATE TABLE IF NOT EXISTS proactive_deliveries (
                    event_id TEXT NOT NULL, channel TEXT NOT NULL, chat_id TEXT NOT NULL,
                    recipient_id TEXT NOT NULL, delivered_at TEXT NOT NULL,
                    PRIMARY KEY(event_id, channel, chat_id, recipient_id)
                );
                CREATE INDEX IF NOT EXISTS idx_proactive_pending ON proactive_events(status, seen_at);
                CREATE INDEX IF NOT EXISTS idx_proactive_delivery ON proactive_deliveries(channel, chat_id, recipient_id);
                CREATE TABLE IF NOT EXISTS proactive_feedback_observations (
                    observation_id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, outcome TEXT NOT NULL, source TEXT NOT NULL,
                    observed_at TEXT NOT NULL, effect TEXT NOT NULL, supersedes_revision INTEGER,
                    UNIQUE(event_id,revision)
                );
            """
            for statement in schema.split(';'):
                if statement.strip():
                    conn.execute(statement)
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(proactive_events)')}
            for name, declaration in [('attention_at', 'TEXT'), ('attention_seconds', 'REAL NOT NULL DEFAULT 0'),
                                      ('revision', 'INTEGER NOT NULL DEFAULT 0'), ('scope_key', "TEXT NOT NULL DEFAULT ''"),
                                      ('candidate_id', 'TEXT'), ('delivery_mode', "TEXT NOT NULL DEFAULT 'push'")]:
                if name not in columns:
                    conn.execute(f'ALTER TABLE proactive_events ADD COLUMN {name} {declaration}')
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_proactive_event_candidate ON proactive_events(candidate_id) WHERE candidate_id IS NOT NULL')
            delivery_columns = {row['name'] for row in conn.execute('PRAGMA table_info(proactive_deliveries)')}
            if 'reply_eligible' not in delivery_columns:
                conn.execute('ALTER TABLE proactive_deliveries ADD COLUMN reply_eligible INTEGER NOT NULL DEFAULT 1')

    def register_proactive_event(self, event_id: str, trigger_type: str, strategy: str, message: str = "", *,
                                 scope_key: str = '', candidate_id: str | None = None, delivery_mode: str = 'push'):
        with self.gate_keeper.transaction() as conn:
            conn.execute("INSERT INTO proactive_events(event_id,trigger_type,strategy,message,created_at,scope_key,candidate_id,delivery_mode) VALUES(?,?,?,?,?,?,?,?)",
                         (event_id, trigger_type, strategy, message, self.gate_keeper.now().isoformat(), scope_key, candidate_id, delivery_mode))

    def delivered(self, event_id: str, channel: str, chat_id: str, recipient_id: str = "", message_id: int | None = None):
        with self.gate_keeper.transaction() as conn:
            if not conn.execute("SELECT 1 FROM proactive_events WHERE event_id=? AND status='pending'", (event_id,)).fetchone():
                return
            conn.execute("INSERT OR IGNORE INTO proactive_deliveries(event_id,channel,chat_id,recipient_id,delivered_at) VALUES(?,?,?,?,?)",
                         (event_id, channel, chat_id, recipient_id, self.gate_keeper.now().isoformat()))
            if message_id is not None:
                conn.execute("UPDATE proactive_events SET message_id=? WHERE event_id=?", (message_id, event_id))

    @staticmethod
    def _authorized(conn, event_id, channel, chat_id, recipient_id):
        return conn.execute("SELECT 1 FROM proactive_deliveries WHERE event_id=? AND channel=? AND chat_id=? AND recipient_id=?",
                            (event_id, channel, chat_id, recipient_id)).fetchone() is not None

    def seen(self, event_id: str, channel: str, chat_id: str, recipient_id: str = "") -> dict:
        with self.gate_keeper.transaction() as conn:
            row = conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (event_id,)).fetchone()
            if row is None or not self._authorized(conn, event_id, channel, chat_id, recipient_id):
                raise KeyError("No matching proactive delivery")
            row = self._expire(conn, row)
            if row['status'] == 'pending':
                now = self.gate_keeper.now()
                delta = 0
                if row['attention_at']:
                    from datetime import datetime
                    elapsed = (now - datetime.fromisoformat(row['attention_at'])).total_seconds()
                    # A lost heartbeat / hidden window is an unknown interval, not
                    # evidence of continued exposure. Never charge the whole gap.
                    if 0 <= elapsed <= C.FEEDBACK_ATTENTION_MAX_GAP_SEC:
                        delta = elapsed
                conn.execute("""UPDATE proactive_events SET seen_at=COALESCE(seen_at,?),
                    attention_at=?,attention_seconds=attention_seconds+? WHERE event_id=?""",
                    (now.isoformat(), now.isoformat(), delta, event_id))
                row = conn.execute('SELECT * FROM proactive_events WHERE event_id=?', (event_id,)).fetchone()
                self._expire(conn, row)
            return self._view(conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (event_id,)).fetchone())

    def _settle(self, conn, row, feedback, source, quiet_hours=None, *, corrected=False):
        revision = row['revision'] + 1
        if corrected:
            self.gate_keeper.revoke_effect(row['event_id'], row['revision'])
        effect = self.gate_keeper.learn(row['trigger_type'], feedback, quiet_hours, source=source,
                    event_id=row['event_id'], revision=revision, scope_key=row['scope_key'] or row['trigger_type'])
        supersedes = row['revision'] if corrected and row['revision'] else None
        conn.execute('INSERT INTO proactive_feedback_observations(event_id,revision,outcome,source,observed_at,effect,supersedes_revision) VALUES(?,?,?,?,?,?,?)',
                     (row['event_id'], revision, feedback, source, self.gate_keeper.now().isoformat(), json.dumps(effect), supersedes))
        conn.execute("UPDATE proactive_events SET status=?,feedback=?,feedback_at=?,feedback_source=?,effect=?,revision=? WHERE event_id=?",
                     (feedback, feedback, self.gate_keeper.now().isoformat(), source, json.dumps(effect), revision, row['event_id']))
        return conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (row['event_id'],)).fetchone()

    def _expire(self, conn, row):
        if row['status'] != 'pending':
            return row
        now = self.gate_keeper.now()
        if row['delivery_mode'] == 'push' and row['attention_seconds'] >= C.FEEDBACK_IGNORE_TIMEOUT_SEC:
            return self._settle(conn, row, 'ignore', 'timeout')
        if row['created_at'] <= (now - timedelta(seconds=C.FEEDBACK_UNSEEN_EXPIRY_SEC)).isoformat():
            conn.execute("UPDATE proactive_events SET status='expired',feedback_source='insufficient_attention' WHERE event_id=?", (row['event_id'],))
            return conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (row['event_id'],)).fetchone()
        return row

    def _can_correct(self, row) -> bool:
        age = (self.gate_keeper.now() - datetime.fromisoformat(row['created_at'])).total_seconds()
        if age < 0 or age > C.FEEDBACK_CORRECTION_WINDOW_SEC:
            return False
        if row['status'] == 'expired' and row['feedback'] is None:
            return True
        effect = json.loads(row['effect']) if row['effect'] else {}
        return (row['status'] == 'ignore' and row['feedback_source'] == 'timeout'
                and effect.get('ledger_revision') == row['revision'] and row['revision'] > 0)

    def process_feedback(self, event_id: str, feedback: str, *, source: str = "explicit",
                         channel: str | None = None, chat_id: str = "", recipient_id: str = "",
                         quiet_hours: float | None = None) -> dict:
        if feedback not in ("accept", "reject", "ignore"):
            raise ValueError("Feedback must be accept, reject or ignore")
        if quiet_hours is not None and (feedback != 'reject' or isinstance(quiet_hours, bool) or not math.isfinite(quiet_hours) or not 0 < quiet_hours <= 24):
            raise ValueError("Quiet mode requires reject feedback and a duration between 0 and 24 hours")
        if quiet_hours is not None:
            source = 'quiet'  # Do not include an availability command in content rejection counts.
        with self.gate_keeper.transaction() as conn:
            row = conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (event_id,)).fetchone()
            if row is None or (channel is not None and not self._authorized(conn, event_id, channel, chat_id, recipient_id)):
                raise KeyError("No matching proactive delivery")
            row = self._expire(conn, row)
            corrected = row['status'] != 'pending' and source in {'explicit', 'text', 'quiet'} and self._can_correct(row)
            # A stronger observation may supersede an inference, never an explicit
            # decision. Revoke only its ledger contribution, preserving other events.
            if row['status'] != 'pending' and not corrected:
                return {**self._view(row), 'applied': False}
            result = {**self._view(self._settle(conn, row, feedback, source, quiet_hours, corrected=corrected)),
                      'applied': True, 'corrected': corrected}
        record('proactive_feedback', **result)
        return result

    def cancel(self, event_id: str, reason: str):
        with self.gate_keeper.transaction() as conn:
            conn.execute("UPDATE proactive_events SET status='cancelled', feedback_source=? WHERE event_id=? AND status='pending'",
                         (reason, event_id))

    def check_timeouts(self) -> list[str]:
        now = self.gate_keeper.now()
        timed_out = []
        with self.gate_keeper.transaction() as conn:
            rows = conn.execute("SELECT * FROM proactive_events WHERE status='pending'").fetchall()
            for row in rows:
                result = self._expire(conn, row)
                if result['feedback'] == 'ignore':
                    timed_out.append(row['event_id'])
        return timed_out

    @staticmethod
    def classify_user_response(text: str) -> str | None:
        normalized = _normal(text)
        if normalized in {"先跳过", "稍后", "晚点", "晚点再说", "暂时不需要", "先不用", "notnow", "later"}:
            return FeedbackType.IGNORE
        if requests_quiet(text) or normalized in {"不需要", "不用了", "这次不需要", "不用你管", "nothanks"}:
            return FeedbackType.REJECT
        if normalized in {"好", "好的", "好呀", "可以", "可以的", "谢谢", "谢谢提醒", "谢谢关心", "有帮助", "我去休息一下", "好我去休息", "thanks", "thankyou", "yesplease"}:
            return FeedbackType.ACCEPT
        return None

    def on_user_message(self, text: str, *, channel: str, chat_id: str, recipient_id: str = "",
                        event_id: str | None = None) -> dict | None:
        self.gate_keeper.note_user_activity()
        hours = quiet_duration(text)
        if hours is not None:
            # An explicit quiet request is respected even if the event has expired.
            self.gate_keeper.enter_silent_mode(hours)
        from proactive.scope import preference_command
        preference = preference_command(text) if channel in {'local_ws','voice','cli'} else None
        if preference:
            self.gate_keeper.set_topic_preference(*preference, source='explicit_text')
        feedback = self.classify_user_response(text)
        self.check_timeouts()
        with self.gate_keeper.transaction() as conn:
            rows = conn.execute("""SELECT e.* FROM proactive_events e JOIN proactive_deliveries d USING(event_id)
                WHERE d.channel=? AND d.chat_id=? AND d.recipient_id=? AND
                  ((e.status='pending' AND e.delivery_mode='push' AND d.reply_eligible=1) OR e.event_id=?)
                ORDER BY e.created_at DESC""", (channel, chat_id, recipient_id, event_id or '')).fetchall()
            candidates = [row for row in rows if (not event_id or row['event_id'] == event_id)]
            conn.execute('UPDATE proactive_deliveries SET reply_eligible=0 WHERE channel=? AND chat_id=? AND recipient_id=?',
                         (channel, chat_id, recipient_id))
            if feedback is None or len(candidates) != 1:
                return None  # No cross-session or ambiguous 'latest message' guessing.
            candidate = candidates[0]
            self.seen(candidate['event_id'], channel, chat_id, recipient_id)
            return self.process_feedback(candidate['event_id'], feedback, source='text', channel=channel,
                                         chat_id=chat_id, recipient_id=recipient_id,
                                         quiet_hours=hours)

    def is_topic_suppressed(self, trigger_type: str) -> bool:
        return trigger_type in self.gate_keeper.get_stats()['topic_pauses']

    def clear_suppression(self):
        """Compatibility hook: patrols must not clear time-based topic pauses."""

    def get_pending_count(self) -> int:
        with closing(sqlite3.connect(self.gate_keeper.db_path)) as conn:
            return conn.execute("SELECT count(*) FROM proactive_events WHERE status='pending'").fetchone()[0]

    def has_pending_delivery(self) -> bool:
        with closing(sqlite3.connect(self.gate_keeper.db_path)) as conn:
            cutoff = (self.gate_keeper.now() - timedelta(seconds=C.FEEDBACK_IGNORE_TIMEOUT_SEC)).isoformat()
            recent_attention = (self.gate_keeper.now() - timedelta(seconds=C.FEEDBACK_ATTENTION_MAX_GAP_SEC)).isoformat()
            return conn.execute("""SELECT 1 FROM proactive_events e JOIN proactive_deliveries d USING(event_id)
                WHERE e.status='pending' AND e.delivery_mode='push' AND (e.attention_at > ? OR e.created_at > ?) LIMIT 1""",
                (recent_attention, cutoff)).fetchone() is not None

    def _view(self, row) -> dict:
        return {key: row[key] for key in ('event_id', 'trigger_type', 'strategy', 'created_at', 'seen_at',
                                        'status', 'feedback', 'feedback_at', 'feedback_source')} | {
                    'effect': json.loads(row['effect']) if row['effect'] else None,
                    'attention_seconds': round(row['attention_seconds'], 3), 'revision': row['revision'],
                    'can_feedback': row['status'] == 'pending' or self._can_correct(row),
                    'delivery_mode': row['delivery_mode']}

    def feedback_history(self, event_id: str) -> list[dict]:
        self.get_event(event_id)  # Apply the same desktop delivery scope as other endpoints.
        with closing(sqlite3.connect(self.gate_keeper.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [{**dict(row), 'effect': json.loads(row['effect'])} for row in conn.execute(
                'SELECT * FROM proactive_feedback_observations WHERE event_id=? ORDER BY revision', (event_id,))]

    def list_events(self, limit: int = 30) -> list[dict]:
        with closing(sqlite3.connect(self.gate_keeper.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return [self._view(row) for row in conn.execute("SELECT * FROM proactive_events ORDER BY created_at DESC LIMIT ?", (min(max(limit, 1), 100),))]

    def get_event(self, event_id: str) -> dict:
        with self.gate_keeper.transaction() as conn:
            row = conn.execute("SELECT * FROM proactive_events WHERE event_id=?", (event_id,)).fetchone()
            if row is None or not self._authorized(conn, event_id, 'local_ws', '__proactive__', ''):
                raise KeyError('No matching proactive delivery')
            return self._view(row)

    def message_feedback(self, message_ids: list[int]) -> dict[int, dict]:
        if not message_ids:
            return {}
        with closing(sqlite3.connect(self.gate_keeper.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            marks = ','.join('?' for _ in message_ids)
            return {row['message_id']: self._view(row) for row in conn.execute(
                f"SELECT * FROM proactive_events WHERE message_id IN ({marks})", message_ids)}
