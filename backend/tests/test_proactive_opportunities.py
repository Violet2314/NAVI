"""Actual engine and persistence under frozen time; no sensors, providers or networks."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from proactive import constants as C
from proactive.decisions import OpportunityDecision
from proactive.engine import ProactiveEngine
from proactive.experience import ExperienceLearner
from proactive.gate import GateKeeper
from proactive.opportunities import OpportunityStore
from proactive.scope import policy_scope
from proactive.triggers import Trigger, TriggerDetector
from tests.test_proactive_feedback import Clock


def proposal(action='notify', reason='Relevant help'):
    return OpportunityDecision(action=action, reason=reason, helpfulness=.8,
        suggested_task='准备一份检查清单', user_benefit='降低准备工作的遗漏', evidence_ids=['trigger'])


class OpportunityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = Clock()
        self.path = str(Path(self.temp.name) / 'app.db')
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executescript('''
                CREATE TABLE chat_sessions(id TEXT PRIMARY KEY,title TEXT,system_prompt TEXT,created_at TEXT,updated_at TEXT,message_count INTEGER DEFAULT 0,last_preview TEXT);
                CREATE TABLE chat_messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,tool_name TEXT,images TEXT,created_at TEXT);
            ''')
        self.engine = ProactiveEngine(self.path)
        self.engine.gate.now = self.clock
        self.engine.gate.quiet_hours = (0, 0)
        self.engine.gate.min_interval_minutes = 0
        self.engine.gate.max_daily_proactive = 100
        self.snapshot = {'process_name': 'Code.exe', 'app_category': 'work', 'idle_seconds': 0}
        self.engine.context_provider = lambda: dict(self.snapshot)
        self.engine._refresh_context()
        self.clock.advance(C.CONTEXT_STABLE_SEC)
        self.engine._gather_context_from_db = lambda: {'current_time': self.clock().isoformat(), 'marker': self.snapshot['process_name']}
        self.engine.generator.assess = AsyncMock(return_value=proposal())
        self.engine.generator.generate = AsyncMock(return_value=('要不要一起列一份检查清单？', None))
        self.broadcasts = []
        async def broadcast(payload, **kwargs):
            if kwargs.get('can_deliver') and not kwargs['can_deliver']():
                return 0
            self.broadcasts.append(payload)
            return 1
        self.broadcaster = SimpleNamespace(broadcast=AsyncMock(side_effect=broadcast))
        self.addCleanup(patch.stopall)
        patch('bus.broadcaster.get_broadcaster', return_value=self.broadcaster).start()
        patch.object(C, 'PROACTIVE_TTS_ENABLED', False).start()
        patch.object(C, 'PROACTIVE_WECHAT_ENABLED', False).start()

    def trigger(self, kind='long_work', **context):
        return Trigger(kind, .8, context, self.clock())

    def scalar(self, query):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(query).fetchone()[0]

    async def test_actual_delivery_is_atomic_and_episode_survives_changed_window_and_restart(self):
        first = await self.engine._process_trigger(self.trigger(work_minutes=121))
        self.assertEqual(len(self.broadcasts), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM chat_messages'), 1)
        self.assertEqual(self.engine.gate.get_stats()['today_count'], 1)
        self.assertEqual(self.engine.opportunities.get(first)['status'], 'delivered')
        self.clock.advance(60)
        self.snapshot['process_name'] = 'Terminal.exe'
        self.engine._refresh_context()
        self.clock.advance(C.CONTEXT_STABLE_SEC)
        second = await self.engine._process_trigger(self.trigger(work_minutes=190))
        self.assertEqual(first, second)
        restarted = OpportunityStore(GateKeeper(self.path, clock=self.clock))
        self.assertEqual(restarted.offer(self.trigger(work_minutes=191)), first)
        self.engine.generator.assess.assert_awaited_once()

    async def test_rest_resolves_work_episode_and_new_work_can_have_one_new_suggestion(self):
        first = await self.engine._process_trigger(self.trigger())
        self.snapshot['idle_seconds'] = C.WORK_BREAK_SEC + 1
        self.engine._refresh_context()
        self.assertEqual(self.engine.opportunities.get(first)['episode_status'], 'resolved')
        self.clock.advance(7200)
        self.snapshot['idle_seconds'] = 0
        self.engine._refresh_context()
        self.clock.advance(C.CONTEXT_STABLE_SEC)
        second = await self.engine._process_trigger(self.trigger())
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.broadcasts), 2)

    async def test_typing_waits_without_model_then_reconsiders_on_release(self):
        self.engine.note_typing(20)
        candidate = await self.engine._process_trigger(self.trigger())
        self.engine.generator.assess.assert_not_called()
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'queued')
        self.clock.advance(C.OPPORTUNITY_RETRY_SEC + 1)
        await self.engine._drain_opportunities()
        self.assertEqual(len(self.broadcasts), 1)

    async def test_continuous_productive_input_waits_for_an_input_pause(self):
        self.engine._refresh_context()  # Second distinct sample, at +15 seconds.
        self.clock.advance(10)
        self.engine._refresh_context()
        self.assertEqual(self.engine.opportunities.availability()[1], 'user_in_flow')
        candidate = await self.engine._process_trigger(self.trigger())
        self.engine.generator.assess.assert_not_called()
        self.clock.advance(C.OPPORTUNITY_RETRY_SEC + 1)
        self.snapshot['idle_seconds'] = 8
        await self.engine._drain_opportunities()
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'delivered')

    async def test_multiple_reads_of_one_input_sample_cannot_invent_an_input_burst(self):
        for _ in range(12):
            self.engine._refresh_context()
        self.assertTrue(self.engine.opportunities.availability()[0])

    async def test_task_cancelled_during_generation_never_delivers(self):
        task = self.engine.opportunities.create_followup('面试准备', self.clock())
        async def generate(**kwargs):
            self.engine.opportunities.resolve_followup(task['task_id'])
            return '面试准备得怎么样？', None
        self.engine.generator.generate = AsyncMock(side_effect=generate)
        candidate = await self.engine._process_trigger(self.engine.opportunities.due_followups()[0])
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'cancelled')
        self.assertEqual(self.broadcasts, [])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM proactive_events'), 0)

    async def test_cancelled_followup_is_not_recreated_by_later_patrol(self):
        task = self.engine.opportunities.create_followup('面试准备', self.clock() + timedelta(minutes=2))
        self.engine.opportunities.resolve_followup(task['task_id'])
        self.clock.advance(200)
        self.assertEqual(self.engine.opportunities.due_followups(), [])

    async def test_missed_followup_expires_instead_of_becoming_fresh_after_restart(self):
        task = self.engine.opportunities.create_followup('面试准备', self.clock())
        self.clock.advance(C.OPPORTUNITY_TTL_SEC + 1)
        restarted = OpportunityStore(GateKeeper(self.path,clock=self.clock))
        self.assertEqual(restarted.due_followups(),[])
        row = next(row for row in restarted.list_followups() if row['task_id']==task['task_id'])
        self.assertEqual(row['status'],'expired')

    async def test_inflight_context_change_waits_and_generates_from_new_context(self):
        async def assess(trigger, context):
            if self.engine.generator.assess.await_count == 1:
                self.snapshot['process_name'] = 'Terminal.exe'
            return proposal()
        self.engine.generator.assess = AsyncMock(side_effect=assess)
        candidate = await self.engine._process_trigger(self.trigger())
        self.engine.generator.generate.assert_not_called()
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'queued')
        self.clock.advance(C.OPPORTUNITY_RETRY_SEC + 1)
        await self.engine._drain_opportunities()
        self.assertEqual(self.engine.generator.generate.call_args.kwargs['context']['marker'], 'Terminal.exe')
        self.assertEqual(len(self.broadcasts), 1)

    async def test_application_left_withdraws_old_advice_without_rebirth(self):
        self.engine.note_typing(20)
        candidate = await self.engine._process_trigger(self.trigger('blacklist', app='Code.exe'))
        self.snapshot['process_name'] = 'Terminal.exe'
        self.engine._refresh_context()
        self.clock.advance(C.OPPORTUNITY_RETRY_SEC + 1)
        await self.engine._drain_opportunities()
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'cancelled')
        self.engine.generator.assess.assert_not_called()

    async def test_feed_item_does_not_broadcast_speak_or_consume_interruption_budget(self):
        self.engine.generator.assess.return_value = proposal('store')
        self.engine.dispatcher._push_wechat = AsyncMock()
        self.engine.dispatcher._do_tts = AsyncMock()
        with patch.object(C, 'PROACTIVE_TTS_ENABLED', True), patch.object(C, 'PROACTIVE_WECHAT_ENABLED', True):
            candidate = await self.engine._process_trigger(self.trigger())
        row = self.engine.opportunities.get(candidate)
        self.assertEqual(row['status'], 'feed')
        self.assertEqual(self.broadcasts, [])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM chat_messages'), 0)
        self.assertEqual(self.engine.gate.get_stats()['today_count'], 0)
        self.engine.dispatcher._push_wechat.assert_not_called()
        self.engine.dispatcher._do_tts.assert_not_called()
        for _ in range(11):
            self.clock.advance(30)
            self.engine.experience.seen(row['event_id'], 'local_ws', '__proactive__')
        self.assertEqual(self.engine.experience.get_event(row['event_id'])['status'], 'pending')
        self.assertEqual(self.engine.gate.get_stats()['threshold_offsets'], {})

    async def test_default_text_delivery_cannot_start_audio_or_wechat(self):
        self.engine.dispatcher._push_wechat = AsyncMock()
        self.engine.dispatcher._do_tts = AsyncMock()
        await self.engine._process_trigger(self.trigger())
        self.engine.dispatcher._push_wechat.assert_not_called()
        self.engine.dispatcher._do_tts.assert_not_called()

    async def test_an_unopened_feed_item_cannot_take_credit_for_a_chat_reply(self):
        self.engine.generator.assess.return_value = proposal('store')
        item = await self.engine._process_trigger(self.trigger())
        event_id = self.engine.opportunities.get(item)['event_id']
        result = self.engine.on_user_message('谢谢',channel='local_ws',chat_id='__proactive__')
        self.assertIsNone(result)
        self.assertEqual(self.engine.experience.get_event(event_id)['status'],'pending')
        self.assertEqual(self.engine.gate.get_stats()['threshold_offsets'],{})

    async def test_no_current_observation_waits_then_expires_without_a_model_call(self):
        self.engine.context_provider = lambda: None
        candidate = await self.engine._process_trigger(self.trigger())
        self.clock.advance(C.OPPORTUNITY_TTL_SEC + 1)
        await self.engine._drain_opportunities()
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'expired')
        self.engine.generator.assess.assert_not_called()

    async def test_late_idle_callback_cannot_claim_the_user_is_still_away(self):
        candidate = await self.engine._process_trigger(self.trigger('idle',idle_minutes=30))
        self.assertEqual(self.engine.opportunities.get(candidate)['status'],'cancelled')
        self.engine.generator.assess.assert_not_called()

    async def test_defer_is_bounded_and_does_not_replay_a_prepared_message(self):
        self.engine.generator.assess.return_value = proposal('defer')
        candidate = await self.engine._process_trigger(self.trigger())
        for _ in range(C.OPPORTUNITY_MAX_ATTEMPTS):
            self.clock.advance(61)
            await self.engine._drain_opportunities()
        self.assertEqual(self.engine.generator.assess.await_count, C.OPPORTUNITY_MAX_ATTEMPTS)
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'dropped')
        self.engine.generator.generate.assert_not_called()

    async def test_abstention_has_auditable_reason_and_does_not_turn_into_filler(self):
        self.engine.generator.assess.return_value = proposal('abstain', 'No clear benefit')
        candidate = await self.engine._process_trigger(self.trigger())
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'dropped')
        self.assertTrue(any(row['action'] == 'abstain' and row['reason'] == 'No clear benefit'
                            for row in self.engine.opportunities.decisions()))
        self.assertEqual(self.broadcasts, [])

    async def test_permanent_opt_out_survives_time_decay_and_restart(self):
        self.engine.set_topic_preference('long_work', False)
        self.clock.advance(30 * 86400)
        await self.engine._process_trigger(self.trigger())
        self.engine.generator.assess.assert_not_called()
        self.assertFalse(GateKeeper(self.path, clock=self.clock).topic_enabled('long_work'))
        self.engine.set_topic_preference('long_work', True)
        await self.engine._process_trigger(self.trigger())
        self.assertEqual(len(self.broadcasts), 1)

    async def test_two_workers_claim_a_candidate_once_and_lease_expiry_recovers(self):
        candidate = self.engine.opportunities.offer(self.trigger())
        stores = [OpportunityStore(GateKeeper(self.path, clock=self.clock)) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda pair: pair[1].claim(str(pair[0]), candidate), enumerate(stores)))
        self.assertEqual(sum(row is not None for row in claims), 1)
        self.clock.advance(C.OPPORTUNITY_LEASE_SEC + 1)
        reclaimed = self.engine.opportunities.claim('new-owner', candidate)
        self.assertEqual(reclaimed['owner'], 'new-owner')

    async def test_old_worker_cannot_send_after_lease_is_taken_by_another_worker(self):
        candidate = self.engine.opportunities.offer(self.trigger())
        self.engine.opportunities.claim('old', candidate)
        self.clock.advance(C.OPPORTUNITY_LEASE_SEC + 1)
        self.engine.opportunities.claim('new', candidate)
        result = await self.engine.dispatcher.dispatch('旧内容', self.trigger(), 'care', candidate_id=candidate,
            opportunities=self.engine.opportunities, owner='old')
        self.assertIsNone(result)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM proactive_events'), 0)

    async def test_crash_after_durable_registration_does_not_replay_transport(self):
        candidate = self.engine.opportunities.offer(self.trigger())
        self.engine.opportunities.claim('crashed', candidate)
        self.engine.experience.register_proactive_event('registered', 'long_work', 'care', candidate_id=candidate)
        self.clock.advance(C.OPPORTUNITY_LEASE_SEC + 1)
        self.assertIsNone(self.engine.opportunities.claim('new', candidate))
        self.assertEqual(self.engine.opportunities.get(candidate)['status'], 'delivered')
        self.assertEqual(self.broadcasts, [])

    async def test_hourly_model_budget_limits_new_topics(self):
        with patch.object(C, 'PROACTIVE_MAX_DECISIONS_PER_HOUR', 1):
            self.engine.generator.assess.return_value = proposal('abstain')
            await self.engine._process_trigger(self.trigger())
            candidate = await self.engine._process_trigger(self.trigger('late_night'))
        self.engine.generator.assess.assert_awaited_once()
        self.assertEqual(self.engine.opportunities.get(candidate)['reason'], 'model_budget')

    async def test_ready_higher_urgency_candidate_is_considered_first(self):
        self.engine.opportunities.offer(Trigger('periodic_chat',.3,{},self.clock()))
        later = self.engine.opportunities.offer(Trigger('task_follow_up',.9,{'task_id':'fixture'},self.clock()))
        self.assertEqual(self.engine.opportunities.claim('worker')['candidate_id'],later)

    async def test_expiry_not_before_cannot_be_extended_by_repeated_observations(self):
        candidate = self.engine.opportunities.offer(self.trigger())
        expiry = self.engine.opportunities.get(candidate)['expires_at']
        self.clock.advance(900)
        self.assertEqual(self.engine.opportunities.offer(self.trigger(work_minutes=140)), candidate)
        self.assertEqual(self.engine.opportunities.get(candidate)['expires_at'], expiry)

    async def test_long_unobserved_gap_does_not_reuse_the_previous_work_episode(self):
        first = self.engine.opportunities.offer(self.trigger())
        self.clock.advance(C.EPISODE_OBSERVATION_GAP_SEC + 1)
        self.engine._refresh_context()
        second = self.engine.opportunities.offer(self.trigger())
        self.assertNotEqual(first, second)
        self.assertEqual(self.engine.opportunities.get(first)['status'], 'cancelled')

    async def test_minute_of_reading_does_not_resurrect_a_cancelled_task(self):
        task = self.engine.opportunities.create_followup('面试准备', self.clock())
        self.engine.note_typing(20)
        await self.engine._process_trigger(self.engine.opportunities.due_followups()[0])
        self.engine.set_quiet(2)
        self.clock.advance(120)
        self.assertEqual(self.engine.opportunities.due_followups(), [])
        row = next(row for row in self.engine.opportunities.list_followups() if row['task_id']==task['task_id'])
        self.assertEqual(row['status'],'cancelled')

    async def test_no_benefit_is_not_delivered_despite_model_notify_action(self):
        decision = proposal()
        decision.helpfulness = .1
        self.engine.generator.assess.return_value = decision
        item = await self.engine._process_trigger(self.trigger())
        self.assertEqual(self.engine.opportunities.get(item)['reason'], 'low_expected_benefit')
        self.engine.generator.generate.assert_not_called()


class FeedbackCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = Clock()
        self.path = str(Path(self.temp.name) / 'app.db')
        self.gate = GateKeeper(self.path, clock=self.clock, quiet_hours=(0,0))
        self.learner = ExperienceLearner(self.gate)

    def event(self, event_id):
        self.learner.register_proactive_event(event_id, 'long_work', 'care')
        self.learner.delivered(event_id, 'local_ws', '__proactive__')

    def timeout(self, event_id):
        self.learner.seen(event_id,'local_ws','__proactive__')
        for _ in range(10):
            self.clock.advance(30)
            self.learner.seen(event_id,'local_ws','__proactive__')

    def test_correction_revokes_only_its_own_configured_negative_effect_and_pause(self):
        self.event('timeout')
        with patch.object(C, 'FEEDBACK_TIMEOUT_DELTA', .03):
            self.timeout('timeout')
        self.event('other')
        other = self.learner.process_feedback('other','reject')
        result = self.learner.process_feedback('timeout','accept')
        self.assertTrue(result['corrected'])
        offset = self.gate.get_stats()['threshold_offsets']['long_work']
        self.assertAlmostEqual(offset, .08, places=5)
        self.assertEqual(result['effect']['topic_paused_until'], other['effect']['topic_paused_until'])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT active FROM proactive_learning_effects WHERE event_id='timeout' AND revision=1").fetchone()[0], 0)

    def test_correction_failure_rolls_back_revocation_and_new_observation(self):
        self.event('timeout')
        self.timeout('timeout')
        original = self.gate.learn
        def broken(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError('disk failure')
        with patch.object(self.gate,'learn',broken), self.assertRaises(OSError):
            self.learner.process_feedback('timeout','accept')
        self.assertEqual(self.learner.get_event('timeout')['feedback_source'],'timeout')
        self.assertEqual(len(self.learner.feedback_history('timeout')),1)

    def test_explicit_feedback_can_settle_unseen_expiry_but_not_an_ancient_message(self):
        self.event('old')
        self.clock.advance(C.FEEDBACK_UNSEEN_EXPIRY_SEC + 1)
        self.learner.check_timeouts()
        self.assertTrue(self.learner.process_feedback('old','accept')['applied'])
        self.event('ancient')
        self.clock.advance(C.FEEDBACK_CORRECTION_WINDOW_SEC + 1)
        self.learner.check_timeouts()
        self.assertFalse(self.learner.process_feedback('ancient','accept')['applied'])

    def test_unrelated_turn_removes_implicit_reply_attribution(self):
        self.event('event')
        self.learner.on_user_message('先帮我解释这段代码',channel='local_ws',chat_id='__proactive__')
        self.assertIsNone(self.learner.on_user_message('谢谢',channel='local_ws',chat_id='__proactive__'))
        self.assertEqual(self.learner.get_event('event')['status'],'pending')

    def test_app_feedback_does_not_generalize_to_another_app(self):
        scope = policy_scope(Trigger('blacklist', .8, {'app':'game.exe'}))
        self.learner.register_proactive_event('app','blacklist','remind',scope_key=scope)
        self.learner.process_feedback('app','reject')
        self.assertFalse(self.gate.should_speak(Trigger('blacklist',1,{'app':'game.exe'}))[0])
        self.assertTrue(self.gate.should_speak(Trigger('blacklist',1,{'app':'video.exe'}))[0])


class TriggerTimelineTests(unittest.TestCase):
    def test_large_unobserved_gap_does_not_count_as_continuous_work(self):
        clock = Clock()
        detector = TriggerDetector(':memory:',clock=clock)
        rows = [('Code','','work',3600,(clock()-timedelta(hours=1)).isoformat()),
                ('Code','','work',3600,(clock()-timedelta(hours=4)).isoformat())]
        self.assertEqual(detector._check_long_work(rows),[])

    def test_current_unfinished_segment_counts_toward_a_work_episode(self):
        clock = Clock()
        detector = TriggerDetector(':memory:',clock=clock)
        rows = [('Code','','work',7300,(clock()-timedelta(seconds=7300)).isoformat())]
        result = detector._check_long_work(rows)
        self.assertEqual(len(result),1)
        self.assertGreater(result[0].context['work_minutes'],120)
