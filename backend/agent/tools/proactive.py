"""User-controlled follow-ups and lasting reminder preferences, scoped by context."""
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from agent.tools.routing import RoutedTool


class ProactiveTool(RoutedTool):
    def __init__(self, engine_provider):
        super().__init__()
        self._engine_provider = engine_provider
        self._interactive = ContextVar('proactive_tool_interactive', default=False)
        self._request_text = ContextVar('proactive_tool_request', default='')

    @contextmanager
    def bind_context(self, *args, **kwargs):
        interactive = self._interactive.set(False)
        request = self._request_text.set('')
        try:
            with super().bind_context(*args, **kwargs):
                yield
        finally:
            self._request_text.reset(request)
            self._interactive.reset(interactive)

    def set_interactive(self, active: bool, request_text: str = ''):
        self._interactive.set(active)
        self._request_text.set(request_text if active else '')

    def _explicit_request(self, action: str, topic: str, enabled) -> bool:
        text = self._request_text.get().strip()
        if action == 'preference':
            from proactive.scope import preference_command
            return preference_command(text) == (topic, enabled)
        if action == 'cancel':
            return bool(re.search(r'取消|作罢|不再跟进|不用再问|cancel|stop following up', text, re.I))
        if action == 'followup':
            return bool(re.search(r'(?:问问我|问我|找我|跟进|再聊|聊聊|check in|follow up)', text, re.I))
        return action == 'list'

    @property
    def name(self):
        return 'proactive'

    @property
    def description(self):
        return ('Manage user-requested contextual follow-ups and lasting reminder preferences. '
                'Actions: followup, list, cancel, preference. Create or change only when the user explicitly '
                'asks, never infer a follow-up from merely mentioning a plan. Follow-ups are soft check-ins: '
                'they wait when the user is busy, may expire, and are withdrawn when cancelled. Use cron for '
                'exact-time reminders. A proposed task never authorizes tools or external messages. '
                'A deterministic request filter checks the current user text; ambiguous requests should '
                'use the desktop controls or ask for a clearer instruction. '
                'Only interactive local desktop, voice, or CLI requests may mutate this state.')

    @property
    def parameters(self):
        return {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['followup','list','cancel','preference']},
            'title': {'type': 'string', 'description': 'The user-requested check-in, for followup'},
            'at': {'type': 'string', 'description': 'ISO date/time including timezone when known, for followup'},
            'task_id': {'type': 'string', 'description': 'An existing task ID from list or followup'},
            'topic': {'type': 'string', 'enum': ['long_work','slacking','blacklist','idle','emotion_shift',
                'emotion_recovery','late_night','morning_greet','evening_greet','task_follow_up','periodic_chat']},
            'enabled': {'type': 'boolean', 'description': 'A lasting explicit preference, not temporary feedback'},
        }, 'required': ['action'], 'additionalProperties': False}

    async def execute(self, action: str, title='', at='', task_id='', topic='', enabled=None, **kwargs: Any):
        instance = self._engine_provider()
        route = self._route.get()
        channel, chat_id = route.channel, route.chat_id
        if instance is None:
            return 'Error: proactive engine is unavailable'
        if channel not in {'local_ws', 'voice', 'cli'} or not chat_id:
            return 'Error: follow-ups require a local conversation context'
        if action != 'list' and not self._interactive.get():
            return 'Error: background tasks cannot create or change proactive instructions'
        if not self._explicit_request(action, topic, enabled):
            return 'Error: no clear matching request in the current user message; use the desktop controls or ask the user to clarify'
        try:
            if action == 'list':
                result = {'followups': instance.opportunities.list_followups(chat_id=chat_id),
                          'preferences': instance.gate.list_topic_preferences()}
            elif action == 'followup':
                result = instance.opportunities.create_followup(title, datetime.fromisoformat(at), chat_id=chat_id)
            elif action == 'cancel':
                result = instance.opportunities.resolve_followup(task_id, chat_id=chat_id)
            elif action == 'preference':
                result = instance.set_topic_preference(topic, enabled, source='explicit_tool')
            else:
                return 'Error: unknown proactive action'
            return json.dumps(result, ensure_ascii=False)
        except (ValueError, KeyError) as exc:
            return f'Error: {exc}'
