"""Durable opportunities: observe -> wait -> reassess -> deliver/store/withdraw.

One episode describes one still-unresolved situation. Its identity never depends
on a generated sentence, a sliding duration counter, or the current window title.
"""
from __future__ import annotations

import json
import math
import uuid
from datetime import datetime, timedelta

from proactive import constants as C
from proactive.gate import GateKeeper
from proactive.scope import TOPIC_LABELS, policy_scope
from proactive.triggers import Trigger


class OpportunityStore:
    def __init__(self, gate: GateKeeper):
        self.gate = gate
        with gate.transaction() as conn:
            statements = [
                '''CREATE TABLE IF NOT EXISTS proactive_runtime(
                    id INTEGER PRIMARY KEY, value TEXT NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS proactive_episodes(
                    episode_id TEXT PRIMARY KEY, logical_key TEXT NOT NULL, trigger_type TEXT NOT NULL,
                    scope_key TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, resolved_reason TEXT)''',
                '''CREATE UNIQUE INDEX IF NOT EXISTS idx_proactive_open_episode ON
                    proactive_episodes(logical_key) WHERE status IN ('active','handled')''',
                '''CREATE TABLE IF NOT EXISTS proactive_candidates(
                    candidate_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL UNIQUE,
                    trigger_json TEXT NOT NULL, status TEXT NOT NULL, observed_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL, not_before TEXT NOT NULL, owner TEXT,
                    lease_until TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                    decision_json TEXT, prepared_message TEXT, emotion TEXT, event_id TEXT,
                    updated_at TEXT NOT NULL, reason TEXT NOT NULL)''',
                '''CREATE INDEX IF NOT EXISTS idx_proactive_due_candidate ON
                    proactive_candidates(status,not_before,expires_at)''',
                '''CREATE TABLE IF NOT EXISTS proactive_decisions(
                    decision_id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id TEXT,
                    stage TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
                    context_revision INTEGER NOT NULL, occurred_at TEXT NOT NULL, details TEXT NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS proactive_followups(
                    task_id TEXT PRIMARY KEY, title TEXT NOT NULL, due_at TEXT NOT NULL,
                    status TEXT NOT NULL, channel TEXT NOT NULL, chat_id TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''',
            ]
            for statement in statements:
                conn.execute(statement)

    def _runtime(self, conn) -> dict:
        row = conn.execute('SELECT value FROM proactive_runtime WHERE id=1').fetchone()
        return json.loads(row[0]) if row else {'revision': 0, 'observed_at': None}

    def runtime(self) -> dict:
        with self.gate.transaction() as conn:
            return self._runtime(conn)

    def _write_runtime(self, conn, state):
        conn.execute('INSERT INTO proactive_runtime VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                     (json.dumps(state, ensure_ascii=False),))

    def audit(self, candidate_id: str | None, stage: str, action: str, reason: str, details: dict | None = None):
        with self.gate.transaction() as conn:
            # Repeated veto polls should not drown out actual decisions.
            previous = conn.execute('SELECT stage,action,reason FROM proactive_decisions WHERE candidate_id IS ? ORDER BY decision_id DESC LIMIT 1',
                                    (candidate_id,)).fetchone()
            if previous and tuple(previous) == (stage, action, reason) and not details:
                return
            conn.execute('INSERT INTO proactive_decisions(candidate_id,stage,action,reason,context_revision,occurred_at,details) VALUES(?,?,?,?,?,?,?)',
                         (candidate_id, stage, action, reason, self._runtime(conn)['revision'],
                          self.gate.now().isoformat(), json.dumps(details or {}, ensure_ascii=False)))

    def observe(self, snapshot: dict) -> dict:
        """Only a collector snapshot may assert presence; UI activity can only veto."""
        idle = snapshot.get('idle_seconds')
        if isinstance(idle, bool) or not isinstance(idle, (int, float)) or not math.isfinite(idle) or idle < 0:
            raise ValueError('A current input-idle measurement is required')
        process = str(snapshot.get('process_name', ''))[:160]
        category = str(snapshot.get('app_category', ''))[:80]
        title = str(snapshot.get('window_title', ''))[:500]
        with self.gate.transaction() as conn:
            state = self._runtime(conn)
            now = self.gate.now()
            previous_observation = state.get('last_observed_at') or state['observed_at']
            if previous_observation and (now - datetime.fromisoformat(previous_observation)).total_seconds() >= C.EPISODE_OBSERVATION_GAP_SEC:
                self._resolve(conn, None, 'observation_gap', include_daily=False)
            present = idle < C.PRESENCE_ABSENT_THRESHOLD_SEC
            old_identity = (state.get('process_name'), state.get('app_category'), state.get('present'), state.get('window_title'))
            identity = (process, category, present, title)
            if old_identity != identity:
                state['revision'] += 1
                state['stable_since'] = now.isoformat()
                state.pop('input_flow_count', None)
                state.pop('input_sample_at', None)
            # Repeated low-idle samples from productive apps are a weak proxy for
            # ongoing interaction, not keyboard telemetry or proof of concentration.
            if category in {'work','learning'} and idle < C.INPUT_FLOW_PAUSE_SEC:
                sampled = state.get('input_sample_at')
                gap = (now - datetime.fromisoformat(sampled)).total_seconds() if sampled else None
                if gap is None or gap > C.INPUT_FLOW_MAX_SAMPLE_GAP_SEC:
                    state['input_flow_count'] = 1
                    state['input_sample_at'] = now.isoformat()
                elif gap >= 5:
                    state['input_flow_count'] = min(C.INPUT_FLOW_MIN_SAMPLES, state.get('input_flow_count', 0) + 1)
                    state['input_sample_at'] = now.isoformat()
            else:
                state['input_flow_count'] = 0
                state.pop('input_sample_at', None)
            state.update(observed_at=now.isoformat(), last_observed_at=now.isoformat(), idle_seconds=idle, process_name=process,
                         app_category=category, present=present, window_title=title)
            if category in {'work','learning'}:
                state.pop('non_work_since', None)
            elif category:
                state.setdefault('non_work_since', now.isoformat())
                if (now - datetime.fromisoformat(state['non_work_since'])).total_seconds() >= C.WORK_BREAK_SEC:
                    self._resolve(conn, {'long_work'}, 'non_work_break')
            self._write_runtime(conn, state)
            if idle >= C.WORK_BREAK_SEC:
                self._resolve(conn, {'long_work', 'slacking', 'blacklist'}, 'rest_observed')
            if present:
                self._resolve(conn, {'idle'}, 'user_returned')
                rows = conn.execute("SELECT e.episode_id,c.trigger_json FROM proactive_episodes e JOIN proactive_candidates c USING(episode_id) WHERE e.status IN ('active','handled') AND e.trigger_type IN ('blacklist','slacking')").fetchall()
                for row in rows:
                    app = json.loads(row['trigger_json'])['context'].get('app', '')
                    if process and app and process.casefold() != str(app).casefold():
                        self._resolve_episode(conn, row['episode_id'], 'application_left')
            return state

    def invalidate_context(self):
        with self.gate.transaction() as conn:
            state = self._runtime(conn)
            if state['observed_at'] is not None:
                state['last_observed_at'] = state['observed_at']
                state['observed_at'] = None
                state['revision'] += 1
                self._write_runtime(conn, state)

    def note_activity(self, seconds: int = 20):
        if type(seconds) is not int or not 1 <= seconds <= 300:
            raise ValueError('Activity duration must be between 1 and 300 seconds')
        with self.gate.transaction() as conn:
            state = self._runtime(conn)
            until = (self.gate.now() + timedelta(seconds=seconds)).isoformat()
            state['busy_until'] = max(state.get('busy_until', ''), until)
            state['revision'] += 1
            self._write_runtime(conn, state)

    def bump_revision(self):
        with self.gate.transaction() as conn:
            state = self._runtime(conn)
            state['revision'] += 1
            self._write_runtime(conn, state)

    def availability(self) -> tuple[bool, str]:
        state = self.runtime()
        now = self.gate.now()
        if state.get('busy_until', '') > now.isoformat():
            return False, 'user_typing'
        if not state['observed_at'] or (now - datetime.fromisoformat(state['observed_at'])).total_seconds() > C.CONTEXT_MAX_AGE_SEC:
            return False, 'context_unavailable'
        if not state.get('process_name'):
            return False, 'context_unavailable'
        if not state.get('present'):
            return False, 'user_away'
        if state.get('input_flow_count', 0) >= C.INPUT_FLOW_MIN_SAMPLES:
            return False, 'user_in_flow'
        if (now - datetime.fromisoformat(state['stable_since'])).total_seconds() < C.CONTEXT_STABLE_SEC:
            return False, 'context_settling'
        return True, 'available'

    def offer(self, trigger: Trigger) -> str | None:
        if trigger.type not in TOPIC_LABELS or isinstance(trigger.urgency, bool) or not math.isfinite(trigger.urgency) or not 0 <= trigger.urgency <= 1:
            raise ValueError('Invalid proactive trigger')
        now = self.gate.now()
        if trigger.timestamp.tzinfo is not None or trigger.timestamp > now + timedelta(minutes=5):
            raise ValueError('Trigger observation must use the local observation clock')
        scope = policy_scope(trigger)
        logical = scope
        if trigger.type in {'morning_greet', 'evening_greet', 'late_night'}:
            logical += ':' + now.date().isoformat()
        ttl = min(C.OPPORTUNITY_TTL_SEC, 600) if trigger.type in {'slacking', 'blacklist', 'emotion_shift', 'emotion_recovery', 'idle'} else C.OPPORTUNITY_TTL_SEC
        expires = trigger.timestamp + timedelta(seconds=ttl)
        with self.gate.transaction() as conn:
            self.expire()
            existing = conn.execute("SELECT e.status,c.candidate_id FROM proactive_episodes e JOIN proactive_candidates c USING(episode_id) WHERE e.logical_key=? AND e.status IN ('active','handled')", (logical,)).fetchone()
            if existing:
                self.audit(existing['candidate_id'], 'observation', 'deduplicate', 'same_episode')
                return existing['candidate_id']
            if expires <= now:
                self.audit(None, 'observation', 'expire', 'stale_observation', {'trigger_type': trigger.type})
                return None
            count = conn.execute("SELECT COUNT(*) FROM proactive_candidates WHERE status IN ('queued','processing')").fetchone()[0]
            if count >= C.OPPORTUNITY_MAX_QUEUED:
                self.audit(None, 'observation', 'drop', 'queue_capacity', {'trigger_type': trigger.type})
                return None
            episode_id, candidate_id = uuid.uuid4().hex, uuid.uuid4().hex
            conn.execute('INSERT INTO proactive_episodes VALUES(?,?,?,?,?,?,?,NULL)',
                         (episode_id, logical, trigger.type, scope, 'active', now.isoformat(), now.isoformat()))
            encoded = json.dumps({'type': trigger.type, 'urgency': trigger.urgency, 'context': trigger.context,
                                  'timestamp': trigger.timestamp.isoformat()}, ensure_ascii=False, default=str)
            conn.execute('''INSERT INTO proactive_candidates(candidate_id,episode_id,trigger_json,status,observed_at,expires_at,not_before,updated_at,reason)
                            VALUES(?,?,?,?,?,?,?,?,?)''',
                         (candidate_id, episode_id, encoded, 'queued', trigger.timestamp.isoformat(), expires.isoformat(), now.isoformat(), now.isoformat(), 'new_observation'))
            self.audit(candidate_id, 'observation', 'queue', 'new_episode')
            return candidate_id

    def expire(self):
        with self.gate.transaction() as conn:
            rows = conn.execute("SELECT candidate_id,episode_id FROM proactive_candidates WHERE status IN ('queued','processing','feed') AND expires_at<=?", (self.gate.now().isoformat(),)).fetchall()
            for row in rows:
                self._finish(conn, row['candidate_id'], 'expired', 'useful_window_closed')

    def _finish(self, conn, candidate_id: str, status: str, reason: str, *, message=None, emotion=None, event_id=None):
        conn.execute('''UPDATE proactive_candidates SET status=?,reason=?,owner=CASE WHEN ?='delivered' THEN owner ELSE NULL END,lease_until=NULL,
                        prepared_message=COALESCE(?,prepared_message),emotion=COALESCE(?,emotion),event_id=COALESCE(?,event_id),updated_at=? WHERE candidate_id=?''',
                     (status, reason, status, message, emotion, event_id, self.gate.now().isoformat(), candidate_id))
        conn.execute("UPDATE proactive_episodes SET status='handled',updated_at=? WHERE episode_id=(SELECT episode_id FROM proactive_candidates WHERE candidate_id=?) AND status='active'", (self.gate.now().isoformat(), candidate_id))
        if status == 'expired':
            conn.execute("UPDATE proactive_events SET status='expired',feedback_source='opportunity_expired' WHERE candidate_id=? AND status='pending'", (candidate_id,))
        row = conn.execute('SELECT trigger_json FROM proactive_candidates WHERE candidate_id=?', (candidate_id,)).fetchone()
        trigger = json.loads(row['trigger_json'])
        if trigger['type'] == 'task_follow_up' and status in {'delivered', 'feed', 'expired', 'dropped', 'cancelled'}:
            task_status = 'notified' if status in {'delivered','feed'} else 'cancelled' if status == 'cancelled' else 'expired'
            conn.execute("UPDATE proactive_followups SET status=?,updated_at=? WHERE task_id=? AND status='pending'",
                         (task_status, self.gate.now().isoformat(), trigger['context'].get('task_id')))
        self.audit(candidate_id, 'lifecycle', status, reason)

    def finish(self, candidate_id: str, owner: str, status: str, reason: str, **values) -> bool:
        if status not in {'delivered', 'feed', 'dropped', 'cancelled'}:
            raise ValueError('Invalid final candidate state')
        with self.gate.transaction() as conn:
            if not self.owned(candidate_id, owner):
                return False
            self._finish(conn, candidate_id, status, reason, **values)
            return True

    def claim(self, owner: str, candidate_id: str | None = None) -> dict | None:
        with self.gate.transaction() as conn:
            self.expire()
            now = self.gate.now().isoformat()
            # A crash after registering a durable event must never replay a push.
            abandoned = conn.execute("SELECT candidate_id FROM proactive_candidates WHERE status='processing' AND lease_until<=?", (now,)).fetchall()
            for item in abandoned:
                event = conn.execute('SELECT event_id,status FROM proactive_events WHERE candidate_id=?', (item['candidate_id'],)).fetchone()
                if event:
                    self._finish(conn, item['candidate_id'], 'delivered' if event['status'] != 'cancelled' else 'cancelled', 'recovered_registered_event', event_id=event['event_id'])
                else:
                    conn.execute("UPDATE proactive_candidates SET status='queued',owner=NULL,lease_until=NULL WHERE candidate_id=?", (item['candidate_id'],))
            sql = "SELECT c.* FROM proactive_candidates c JOIN proactive_episodes e USING(episode_id) WHERE c.status='queued' AND c.not_before<=? AND e.status='active'"
            args = [now]
            if candidate_id:
                sql += ' AND c.candidate_id=?'
                args.append(candidate_id)
            row = conn.execute(sql + " ORDER BY CAST(json_extract(c.trigger_json,'$.urgency') AS REAL) DESC,c.observed_at,c.candidate_id LIMIT 1", args).fetchone()
            if not row:
                return None
            until = (self.gate.now() + timedelta(seconds=C.OPPORTUNITY_LEASE_SEC)).isoformat()
            conn.execute("UPDATE proactive_candidates SET status='processing',owner=?,lease_until=?,updated_at=? WHERE candidate_id=?", (owner, until, now, row['candidate_id']))
            return self.get(row['candidate_id'])

    def owned(self, candidate_id: str, owner: str) -> bool:
        with self.gate.transaction() as conn:
            return conn.execute("SELECT 1 FROM proactive_candidates c JOIN proactive_episodes e USING(episode_id) WHERE c.candidate_id=? AND c.owner=? AND c.status='processing' AND c.lease_until>? AND c.expires_at>? AND e.status='active'",
                                (candidate_id, owner, self.gate.now().isoformat(), self.gate.now().isoformat())).fetchone() is not None

    def may_start_transport(self, candidate_id: str, owner: str, event_id: str) -> bool:
        with self.gate.transaction() as conn:
            if self.owned(candidate_id, owner):
                return True
            return conn.execute("SELECT 1 FROM proactive_candidates c JOIN proactive_episodes e USING(episode_id) WHERE c.candidate_id=? AND c.owner=? AND c.status='delivered' AND c.event_id=? AND e.status='handled' AND c.expires_at>?",
                                (candidate_id, owner, event_id, self.gate.now().isoformat())).fetchone() is not None

    def defer(self, candidate_id: str, owner: str, reason: str, seconds: int = C.OPPORTUNITY_RETRY_SEC):
        with self.gate.transaction() as conn:
            if self.owned(candidate_id, owner):
                due = self.gate.now() + timedelta(seconds=max(1, min(seconds, C.OPPORTUNITY_TTL_SEC)))
                conn.execute("UPDATE proactive_candidates SET status='queued',owner=NULL,lease_until=NULL,not_before=?,reason=?,updated_at=? WHERE candidate_id=?",
                             (due.isoformat(), reason, self.gate.now().isoformat(), candidate_id))
                self.audit(candidate_id, 'policy', 'wait', reason)

    def reserve_model_budget(self, candidate_id: str, owner: str) -> bool:
        with self.gate.transaction() as conn:
            if not self.owned(candidate_id, owner):
                return False
            row = self.get(candidate_id)
            since = (self.gate.now() - timedelta(hours=1)).isoformat()
            count = conn.execute("SELECT COUNT(*) FROM proactive_decisions WHERE stage='model_budget' AND occurred_at>?", (since,)).fetchone()[0]
            if row['attempts'] >= C.OPPORTUNITY_MAX_ATTEMPTS or count >= C.PROACTIVE_MAX_DECISIONS_PER_HOUR:
                return False
            conn.execute('UPDATE proactive_candidates SET attempts=attempts+1 WHERE candidate_id=?', (candidate_id,))
            self.audit(candidate_id, 'model_budget', 'reserve', 'attempt_started', {'attempt': row['attempts'] + 1})
            return True

    def save_decision(self, candidate_id: str, owner: str, decision: dict):
        with self.gate.transaction() as conn:
            if self.owned(candidate_id, owner):
                conn.execute('UPDATE proactive_candidates SET decision_json=? WHERE candidate_id=?', (json.dumps(decision, ensure_ascii=False), candidate_id))
                self.audit(candidate_id, 'model', decision['action'], decision['reason'], decision)

    def _resolve_episode(self, conn, episode_id: str, reason: str):
        rows = conn.execute("SELECT candidate_id,event_id FROM proactive_candidates WHERE episode_id=? AND status IN ('queued','processing','feed')", (episode_id,)).fetchall()
        for row in rows:
            self._finish(conn, row['candidate_id'], 'cancelled', reason)
            if row['event_id']:
                conn.execute("UPDATE proactive_events SET status='cancelled',feedback_source=? WHERE event_id=? AND status='pending'", (reason, row['event_id']))
        conn.execute("UPDATE proactive_episodes SET status='resolved',resolved_reason=?,updated_at=? WHERE episode_id=?", (reason, self.gate.now().isoformat(), episode_id))

    def _resolve(self, conn, topics: set[str] | None, reason: str, *, include_daily=True):
        for row in conn.execute("SELECT episode_id,trigger_type FROM proactive_episodes WHERE status IN ('active','handled')").fetchall():
            if topics is not None and row['trigger_type'] not in topics:
                continue
            if not include_daily and row['trigger_type'] in {'morning_greet', 'evening_greet', 'late_night', 'task_follow_up'}:
                continue
            self._resolve_episode(conn, row['episode_id'], reason)

    def resolve_topics(self, topics: set[str], reason: str):
        with self.gate.transaction() as conn:
            self._resolve(conn, topics, reason)
            self.bump_revision()

    def resolve_condition(self, candidate_id: str, reason: str):
        with self.gate.transaction() as conn:
            row = self.get(candidate_id)
            self._resolve_episode(conn, row['episode_id'], reason)
            self.bump_revision()

    def cancel_pending(self, reason: str):
        with self.gate.transaction() as conn:
            for row in conn.execute("SELECT candidate_id FROM proactive_candidates WHERE status IN ('queued','processing')").fetchall():
                self._finish(conn, row['candidate_id'], 'cancelled', reason)
            self.bump_revision()

    def withdraw(self, candidate_id: str, reason='user_dismissed') -> dict:
        with self.gate.transaction() as conn:
            row = self.get(candidate_id)
            if row['status'] in {'queued', 'processing', 'feed'}:
                self._finish(conn, candidate_id, 'cancelled', reason)
                if row['event_id']:
                    conn.execute("UPDATE proactive_events SET status='cancelled',feedback_source=? WHERE event_id=? AND status='pending'", (reason, row['event_id']))
                self.bump_revision()
            return self.get(candidate_id)

    def get(self, candidate_id: str) -> dict:
        with self.gate.transaction() as conn:
            row = conn.execute('SELECT c.*,e.trigger_type,e.scope_key,e.status AS episode_status FROM proactive_candidates c JOIN proactive_episodes e USING(episode_id) WHERE c.candidate_id=?', (candidate_id,)).fetchone()
            if row is None:
                raise KeyError('Unknown opportunity')
            result = dict(row)
            result['trigger'] = json.loads(result.pop('trigger_json'))
            result['decision'] = json.loads(result.pop('decision_json') or 'null')
            return result

    def list(self, *, status: str | None = None, limit: int = 30) -> list[dict]:
        with self.gate.transaction() as conn:
            self.expire()
            sql = 'SELECT candidate_id FROM proactive_candidates'
            args = []
            if status:
                sql += ' WHERE status=?'
                args.append(status)
            args.append(min(max(limit, 1), 100))
            return [self.get(row['candidate_id']) for row in conn.execute(sql + ' ORDER BY updated_at DESC,candidate_id LIMIT ?', args).fetchall()]

    def valid_condition(self, candidate: dict) -> tuple[bool, str]:
        trigger = candidate['trigger']
        if trigger['type'] == 'idle' and self.runtime().get('present'):
            return False, 'user_returned'
        if trigger['type'] in {'slacking', 'blacklist'}:
            state = self.runtime()
            app = trigger['context'].get('app', '')
            if state.get('process_name') and app and state['process_name'].casefold() != str(app).casefold():
                return False, 'application_left'
        if trigger['type'] == 'task_follow_up':
            with self.gate.transaction() as conn:
                task = conn.execute('SELECT status FROM proactive_followups WHERE task_id=?', (trigger['context'].get('task_id'),)).fetchone()
                if task is None or task['status'] not in {'pending','notified'}:
                    return False, 'task_resolved'
        return True, 'current'

    def decisions(self, limit=100) -> list[dict]:
        with self.gate.transaction() as conn:
            return [{**dict(row), 'details': json.loads(row['details'])} for row in conn.execute(
                'SELECT * FROM proactive_decisions ORDER BY decision_id DESC LIMIT ?', (min(max(limit, 1), 500),))]

    def create_followup(self, title: str, due_at: datetime, *, channel='local_ws', chat_id='__proactive__') -> dict:
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 500:
            raise ValueError('Follow-up title must contain 1 to 500 characters')
        if due_at.tzinfo is not None:
            due_at = due_at.astimezone().replace(tzinfo=None)
        if not self.gate.now() <= due_at <= self.gate.now() + timedelta(days=366):
            raise ValueError('Follow-up must be due within the next year')
        if channel != 'local_ws' or not chat_id or len(chat_id) > 160:
            raise ValueError('Follow-ups currently support local desktop conversations')
        with self.gate.transaction() as conn:
            task_id = uuid.uuid4().hex
            now = self.gate.now().isoformat()
            conn.execute('INSERT INTO proactive_followups VALUES(?,?,?,?,?,?,?,?)',
                         (task_id, title.strip(), due_at.isoformat(), 'pending', channel, chat_id, now, now))
            return dict(conn.execute('SELECT * FROM proactive_followups WHERE task_id=?', (task_id,)).fetchone())

    def list_followups(self, *, chat_id: str | None = None) -> list[dict]:
        with self.gate.transaction() as conn:
            query, args = 'SELECT * FROM proactive_followups', []
            if chat_id is not None:
                query += ' WHERE chat_id=?'
                args.append(chat_id)
            return [dict(row) for row in conn.execute(query + ' ORDER BY due_at LIMIT 100', args)]

    def resolve_followup(self, task_id: str, *, chat_id: str | None = None) -> dict:
        with self.gate.transaction() as conn:
            row = conn.execute('SELECT * FROM proactive_followups WHERE task_id=?', (task_id,)).fetchone()
            if not row or (chat_id is not None and row['chat_id'] != chat_id):
                raise KeyError('No matching follow-up')
            conn.execute("UPDATE proactive_followups SET status='cancelled',updated_at=? WHERE task_id=?", (self.gate.now().isoformat(), task_id))
            scope = policy_scope(Trigger('task_follow_up', 0, {'task_id': task_id}))
            episode = conn.execute("SELECT episode_id FROM proactive_episodes WHERE scope_key=? AND status IN ('active','handled')", (scope,)).fetchone()
            if episode:
                self._resolve_episode(conn, episode['episode_id'], 'task_cancelled')
            self.bump_revision()
            return dict(conn.execute('SELECT * FROM proactive_followups WHERE task_id=?', (task_id,)).fetchone())

    def due_followups(self) -> list[Trigger]:
        with self.gate.transaction() as conn:
            now = self.gate.now()
            cutoff = (now - timedelta(seconds=C.OPPORTUNITY_TTL_SEC)).isoformat()
            conn.execute("UPDATE proactive_followups SET status='expired',updated_at=? WHERE status='pending' AND due_at<=?",
                         (now.isoformat(), cutoff))
            result = []
            for row in conn.execute("SELECT * FROM proactive_followups WHERE status='pending' AND due_at<=? ORDER BY due_at LIMIT ?",
                                    (now.isoformat(), C.OPPORTUNITY_MAX_QUEUED)):
                # The due time is the observation: missed follow-ups do not become fresh after restart.
                result.append(Trigger('task_follow_up', .7, {'task_id': row['task_id'], 'task': row['title'],
                                     'origin_chat_id': row['chat_id']}, datetime.fromisoformat(row['due_at'])))
            return result
