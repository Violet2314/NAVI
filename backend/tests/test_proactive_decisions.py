"""Protocol validation is independent of a model provider's availability."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from pydantic import ValidationError

from agent.tools.proactive import ProactiveTool
from proactive.decisions import OpportunityDecision
from proactive.engine import ProactiveEngine
from proactive.generator import ProactiveMessageGenerator
from proactive.triggers import Trigger
from tests.test_proactive_feedback import Clock


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_evidence_references_are_checked_against_supplied_observations(self):
        generator = ProactiveMessageGenerator(None)
        decision = dict(action='notify', reason='useful', helpfulness=.8,
                        suggested_task='整理检查清单', user_benefit='减少遗漏', evidence_ids=['nonexistent'])
        generator._call_llm = AsyncMock(return_value=json.dumps(decision))
        result = await generator.assess(Trigger('long_work', .8), {})
        self.assertEqual(result.action, 'defer')
        decision['evidence_ids'] = ['trigger']
        generator._call_llm.return_value = json.dumps(decision)
        self.assertEqual((await generator.assess(Trigger('long_work',.8),{})).action, 'notify')

    async def test_invalid_decision_or_provider_failure_cannot_authorize_notification(self):
        generator = ProactiveMessageGenerator(None)
        for raw in ['null', '[]', '{"action":"notify","reason":"hello"}',
                    '{"action":"notify","reason":"hello","operation":"exec rm"}',
                    '{"action":"defer","reason":"later","defer_seconds":true}']:
            generator._call_llm = AsyncMock(return_value=raw)
            self.assertNotEqual((await generator.assess(Trigger('long_work',1),{})).action,'notify')
        generator._call_llm = AsyncMock(side_effect=OSError('offline'))
        self.assertEqual((await generator.assess(Trigger('long_work',1),{})).action,'defer')

    def test_notify_requires_a_concrete_proposal_and_finite_ranking(self):
        for kwargs in [dict(action='notify',reason='yes'), dict(action='store',reason='yes'),
                       dict(action='abstain',reason='reason',helpfulness=float('nan'))]:
            with self.assertRaises(ValidationError):
                OpportunityDecision(**kwargs)


class ProactiveToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = ProactiveEngine(str(Path(self.temp.name)/'app.db'))
        self.engine.gate.now = Clock()
        self.tool = ProactiveTool(lambda:self.engine)

    async def test_explicit_local_followup_can_be_cancelled_and_other_chat_cannot_cancel_it(self):
        self.tool.set_context('local_ws','chat-a')
        self.tool.set_interactive(True, '明天下午跟进一下面试准备')
        task = json.loads(await self.tool.execute('followup', title='面试准备', at='2026-12-06T13:00:00'))
        self.tool.set_context('local_ws','chat-b')
        self.tool.set_interactive(True, '取消这个跟进')
        self.assertTrue((await self.tool.execute('cancel',task_id=task['task_id'])).startswith('Error'))
        self.tool.set_context('local_ws','chat-a')
        self.assertEqual(json.loads(await self.tool.execute('cancel',task_id=task['task_id']))['status'],'cancelled')

    async def test_background_and_external_contexts_cannot_mutate_preferences(self):
        self.tool.set_context('local_ws','chat')
        self.assertTrue((await self.tool.execute('preference',topic='long_work',enabled=False)).startswith('Error'))
        self.tool.set_interactive(True, '关闭休息提醒')
        self.tool.set_context('wechat','chat')
        self.assertTrue((await self.tool.execute('preference',topic='long_work',enabled=False)).startswith('Error'))
        self.assertTrue(self.engine.gate.topic_enabled('long_work'))

    async def test_contextvars_isolate_concurrent_conversation_tasks(self):
        import asyncio
        async def create(chat):
            self.tool.set_context('local_ws',chat)
            self.tool.set_interactive(True, '明天下午找我聊聊准备情况')
            await asyncio.sleep(0)
            return json.loads(await self.tool.execute('followup',title=chat,at='2026-12-06T13:00:00'))
        results = await asyncio.gather(create('a'),create('b'))
        self.assertEqual([row['chat_id'] for row in results],['a','b'])

    async def test_merely_mentioning_a_plan_does_not_authorize_a_followup(self):
        self.tool.set_context('local_ws','chat')
        self.tool.set_interactive(True,'我明天下午有面试')
        result = await self.tool.execute('followup',title='面试准备',at='2026-12-06T13:00:00')
        self.assertTrue(result.startswith('Error'))
        self.assertEqual(self.engine.opportunities.list_followups(),[])
        self.assertTrue((await self.tool.execute('preference',topic='long_work',enabled=False)).startswith('Error'))
