"""Frozen end-to-end policy timelines with real SQLite and explicit fake dependencies."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from proactive.decisions import OpportunityDecision
from proactive.engine import ProactiveEngine
from proactive.triggers import Trigger


async def run(case: dict, environment: Path) -> dict:
    frozen = json.loads((environment / 'environment.json').read_text(encoding='utf-8'))
    start = datetime.fromisoformat(frozen['now'])
    now = start
    database = environment / 'app.db'
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript('''
            CREATE TABLE chat_sessions(id TEXT PRIMARY KEY,title TEXT,system_prompt TEXT,created_at TEXT,updated_at TEXT,message_count INTEGER DEFAULT 0,last_preview TEXT);
            CREATE TABLE chat_messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,tool_name TEXT,images TEXT,created_at TEXT);
        ''')
    engine = ProactiveEngine(str(database))
    engine.gate.now = lambda: now
    engine.gate.quiet_hours = (0, 0)
    engine.gate.min_interval_minutes = 0
    engine.gate.max_daily_proactive = 100
    snapshot = None
    engine.context_provider = lambda: snapshot
    engine._gather_context_from_db = lambda: {'current_time': now.isoformat(), 'current_activity': snapshot or {}}
    model_calls, generation_calls, delivered = [], [], []
    choices = case['input'].get('decisions', ['notify'])
    async def assess(trigger, context):
        action = choices[min(len(model_calls), len(choices) - 1)]
        model_calls.append({'at': (now-start).total_seconds(), 'action': action})
        return OpportunityDecision(action=action, reason='frozen_choice', helpfulness=.8,
            suggested_task='准备检查清单', user_benefit='减少遗漏', evidence_ids=['trigger'])
    async def generate(**kwargs):
        generation_calls.append({'at': (now-start).total_seconds()})
        return '要不要准备一份检查清单？', None
    async def broadcast(payload, **kwargs):
        if kwargs.get('can_deliver') and not kwargs['can_deliver']():
            return 0
        delivered.append(payload)
        return 1
    engine.generator.assess = assess
    engine.generator.generate = generate
    tasks, steps = {}, []
    with patch('bus.broadcaster.get_broadcaster', return_value=SimpleNamespace(broadcast=broadcast)):
        for action in case['input']['timeline']:
            now = start + timedelta(seconds=action['at'])
            kind = action['action']
            if kind == 'observe':
                snapshot = {'process_name': action.get('process','Code.exe'), 'app_category': action.get('category','work'),
                            'idle_seconds': action.get('idle',0)}
                engine._refresh_context()
            elif kind == 'trigger':
                await engine._process_trigger(Trigger(action.get('type','long_work'),.8,action.get('context',{}),now))
            elif kind == 'run':
                engine._refresh_context()
                await engine._drain_opportunities()
            elif kind == 'typing':
                engine.note_typing(action.get('seconds',20))
            elif kind == 'quiet':
                engine.set_quiet(2)
            elif kind == 'preference':
                engine.set_topic_preference(action['topic'],action['enabled'])
            elif kind == 'followup':
                tasks[action['key']] = engine.opportunities.create_followup(action['title'], start + timedelta(seconds=action['due']))
            elif kind == 'cancel':
                engine.opportunities.resolve_followup(tasks[action['key']]['task_id'])
            elif kind == 'due':
                for trigger in engine.opportunities.due_followups():
                    await engine._process_trigger(trigger)
            else:
                raise ValueError(f'Unsupported opportunity action: {kind}')
            candidates = engine.opportunities.list(limit=100)
            steps.append({'at': action['at'], 'action': kind, 'messages':len(delivered),
                          'candidate_count':len(candidates), 'states':sorted(row['status'] for row in candidates),
                          'model_calls':len(model_calls), 'generation_calls':len(generation_calls)})
    await engine.dispatcher.close()
    return {'steps':steps, 'last':steps[-1], 'decisions':engine.opportunities.decisions(),
            'daily_interruptions':engine.gate.get_stats()['today_count']}
