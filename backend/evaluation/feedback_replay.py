"""Deterministic event timelines for feedback semantics, not proof of user preference."""

import json
from datetime import datetime, timedelta
from pathlib import Path

from proactive.experience import ExperienceLearner
from proactive.gate import GateKeeper
from proactive.settings import current_settings
from proactive.triggers import Trigger


def run(case: dict, environment: Path) -> dict:
    frozen = json.loads((environment / 'environment.json').read_text(encoding='utf-8'))
    now = datetime.fromisoformat(frozen['now'])
    gate = GateKeeper(str(environment / 'feedback.db'), clock=lambda: now,
                      quiet_hours=(0, 0), min_interval_minutes=0, max_daily_proactive=100, base_threshold=.5)
    learner = ExperienceLearner(gate)
    steps = []
    for action in case['input']['timeline']:
        now = datetime.fromisoformat(frozen['now']) + timedelta(seconds=action['at'])
        kind = action['action']
        event_id = action.get('event_id', 'event')
        if kind == 'send':
            learner.register_proactive_event(event_id, 'long_work', 'care')
            learner.delivered(event_id, 'local_ws', '__proactive__')
        elif kind == 'visible':
            learner.seen(event_id, 'local_ws', '__proactive__')
        elif kind == 'check':
            learner.check_timeouts()
        elif kind == 'feedback':
            learner.process_feedback(event_id, action['feedback'])
        elif kind == 'text':
            learner.on_user_message(action['content'], channel='local_ws', chat_id=action.get('chat_id', '__proactive__'))
        elif kind == 'restart':
            gate = GateKeeper(gate.db_path, clock=lambda: now, quiet_hours=(0, 0),
                              min_interval_minutes=0, max_daily_proactive=100, base_threshold=.5)
            learner = ExperienceLearner(gate)
        else:
            raise ValueError(f'Unsupported replay action: {kind}')
        events = learner.list_events(100)
        passed, reason = gate.should_speak(Trigger('long_work', .6))
        steps.append({'at': action['at'], 'action': kind, 'status': events[0]['status'] if events else None,
                      'offset': gate.get_stats()['threshold_offsets'].get('long_work', 0),
                      'attention_seconds': events[0]['attention_seconds'] if events else 0,
                      'trigger_allowed': passed, 'trigger_reason': reason})
    return {'steps': steps, 'last': steps[-1], 'policy': current_settings(), 'events': learner.list_events(100)}
