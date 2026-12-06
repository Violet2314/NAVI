"""Behavioral regressions for interruption boundaries; no models or collectors."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, patch

from proactive import constants as C
from proactive.experience import ExperienceLearner, requests_quiet
from proactive.gate import GateKeeper
from proactive.triggers import Trigger


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 6, 12)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / 'app.db')
        self.clock = Clock()
        self.gate = self.new_gate()
        self.learner = ExperienceLearner(self.gate)

    def new_gate(self):
        return GateKeeper(self.path, min_interval_minutes=0, max_daily_proactive=100,
                          quiet_hours=(0, 0), base_threshold=.5, clock=self.clock)

    def event(self, event_id='event', *, seen=False, channel='local_ws', chat_id='__proactive__', recipient=''):
        self.learner.register_proactive_event(event_id, 'long_work', 'care', '要休息一下吗？')
        self.learner.delivered(event_id, channel, chat_id, recipient)
        if seen:
            self.learner.seen(event_id, channel, chat_id, recipient)
        return event_id

    def test_accept_learns_slightly_but_pauses_same_topic(self):
        self.event()
        self.learner.process_feedback('event', 'accept')
        self.assertAlmostEqual(self.gate.get_stats()['threshold_offsets']['long_work'], -.02)
        self.assertFalse(self.gate.should_speak(Trigger('long_work', .99))[0])
        self.assertTrue(self.gate.should_speak(Trigger('idle', .6))[0])
        self.clock.advance(C.FEEDBACK_ACCEPT_TOPIC_PAUSE_SEC + 1)
        self.assertTrue(self.gate.should_speak(Trigger('long_work', .49))[0])

    def test_reject_does_not_silence_every_topic(self):
        self.event()
        self.learner.process_feedback('event', 'reject')
        self.assertFalse(self.gate.is_silent)
        self.assertTrue(self.gate.should_speak(Trigger('idle', .8))[0])
        self.assertFalse(self.gate.should_speak(Trigger('long_work', .99))[0])
        self.clock.advance(C.FEEDBACK_REJECT_TOPIC_PAUSE_SEC + 1)
        self.assertFalse(self.gate.should_speak(Trigger('long_work', .55))[0])

    def test_quiet_is_explicit_and_resumable(self):
        self.event()
        self.learner.process_feedback('event', 'reject', quiet_hours=2)
        self.assertFalse(self.gate.should_speak(Trigger('idle', 1))[0])
        self.gate.exit_silent_mode()
        self.assertTrue(self.gate.should_speak(Trigger('idle', 1))[0])
        self.assertTrue(self.gate.should_speak(Trigger('long_work', 1))[0])
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})
        self.assertEqual(self.learner.list_events()[0]['feedback_source'], 'quiet')

    def test_unseen_does_not_train_negative_preferences(self):
        self.event()
        self.clock.advance(C.FEEDBACK_IGNORE_TIMEOUT_SEC + 1)
        self.assertEqual(self.learner.check_timeouts(), [])
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def test_unseen_message_does_not_disable_proactivity_for_a_day(self):
        self.event()
        self.assertTrue(self.learner.has_pending_delivery())
        self.clock.advance(C.FEEDBACK_IGNORE_TIMEOUT_SEC + 1)
        self.assertFalse(self.learner.has_pending_delivery())
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})
        self.clock.advance(C.FEEDBACK_UNSEEN_EXPIRY_SEC)
        self.learner.check_timeouts()
        self.assertEqual(self.learner.list_events()[0]['status'], 'expired')
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def expose(self, event_id='event', seconds=300):
        self.learner.seen(event_id, 'local_ws', '__proactive__')
        for _ in range(seconds // 30):
            self.clock.advance(30)
            self.learner.seen(event_id, 'local_ws', '__proactive__')

    def test_attention_accumulates_only_continuous_visible_intervals(self):
        self.event()
        self.clock.advance(3600)
        self.expose(seconds=270)
        self.assertEqual(self.learner.list_events()[0]['status'], 'pending')
        self.clock.advance(30)
        result = self.learner.seen('event', 'local_ws', '__proactive__')
        self.assertEqual(result['status'], 'ignore')
        self.assertEqual(result['attention_seconds'], 300)
        self.assertEqual(self.learner.check_timeouts(), [])
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def test_seen_then_user_leaves_does_not_count_absence(self):
        self.event(seen=True)
        self.clock.advance(3600)
        self.assertEqual(self.learner.check_timeouts(), [])
        self.assertEqual(self.learner.get_pending_count(), 1)
        self.assertEqual(self.learner.seen('event', 'local_ws', '__proactive__')['attention_seconds'], 0)
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def test_restart_recovers_pending_attention_and_policy(self):
        self.event(seen=True)
        self.expose(seconds=270)
        restarted = ExperienceLearner(self.new_gate())
        self.clock.advance(30)
        result = restarted.seen('event', 'local_ws', '__proactive__')
        self.assertEqual(result['status'], 'ignore')
        self.assertIn('long_work', self.new_gate().get_stats()['topic_pauses'])

    def test_two_windows_cannot_double_count_attention(self):
        self.event()
        self.learner.seen('event', 'local_ws', '__proactive__')
        self.clock.advance(30)
        self.learner.seen('event', 'local_ws', '__proactive__')
        result = self.learner.seen('event', 'local_ws', '__proactive__')
        self.assertEqual(result['attention_seconds'], 30)

    def test_patrol_cannot_clear_accept_pause(self):
        self.event()
        self.learner.process_feedback('event', 'accept')
        self.learner.clear_suppression()
        self.assertTrue(self.learner.is_topic_suppressed('long_work'))

    def test_repeated_ignore_backs_off_with_cap(self):
        durations = []
        for index in range(7):
            self.event(str(index))
            result = self.learner.process_feedback(str(index), 'ignore')
            until = datetime.fromisoformat(result['effect']['topic_paused_until'])
            durations.append((until - self.clock()).total_seconds())
            self.clock.advance(durations[-1] + 1)
        self.assertEqual(durations[:3], [1800, 2700, 3600])
        self.assertEqual(durations[-1], C.FEEDBACK_IGNORE_PAUSE_MAX_SEC)
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def test_not_now_changes_pacing_without_learning_dislike(self):
        self.event()
        result = self.learner.on_user_message('先不用', channel='local_ws', chat_id='__proactive__')
        self.assertEqual(result['feedback'], 'ignore')
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})
        self.assertFalse(self.gate.should_speak(Trigger('long_work', 1))[0])
        self.clock.advance(C.USER_ACTIVITY_GRACE_SEC)
        self.assertTrue(self.gate.should_speak(Trigger('idle', .6))[0])

    def test_ignore_streak_recovers_after_a_long_gap(self):
        self.event('first')
        self.learner.process_feedback('first', 'ignore')
        self.clock.advance(C.FEEDBACK_IGNORE_PAUSE_SEC + 1)
        self.event('second')
        second = self.learner.process_feedback('second', 'ignore')
        self.assertEqual(second['effect']['ignore_streak'], 2)
        self.clock.advance(C.FEEDBACK_IGNORE_STREAK_RESET_SEC)
        self.assertEqual(self.new_gate().get_stats()['ignore_streaks']['long_work'], 0)
        self.event('later')
        later = self.learner.process_feedback('later', 'ignore')
        self.assertEqual(later['effect']['ignore_streak'], 1)
        self.assertEqual(datetime.fromisoformat(later['effect']['topic_paused_until']) - self.clock(),
                         timedelta(seconds=C.FEEDBACK_IGNORE_PAUSE_SEC))

    def test_temporary_threshold_recovers_without_restart_resetting_age(self):
        self.event()
        self.learner.process_feedback('event', 'reject')
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        restarted = self.new_gate()
        self.assertEqual(restarted.get_stats()['threshold_offsets']['long_work'], .05)
        self.assertTrue(restarted.should_speak(Trigger('long_work', .551))[0])
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.assertEqual(self.new_gate().get_stats()['threshold_offsets']['long_work'], .025)
        self.assertEqual(restarted.get_stats()['threshold_offsets']['long_work'], .025)

    def test_new_feedback_starts_from_recovered_offset(self):
        self.gate.adjust_threshold('long_work', .2)
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.gate.adjust_threshold('long_work', .1)
        self.assertEqual(self.gate.get_stats()['threshold_offsets']['long_work'], .2)
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.assertEqual(self.gate.get_stats()['threshold_offsets']['long_work'], .1)

    def test_skip_does_not_refresh_age_of_prior_content_feedback(self):
        self.gate.adjust_threshold('long_work', .2)
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.event()
        self.learner.process_feedback('event', 'ignore')
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.assertEqual(self.gate.get_stats()['threshold_offsets']['long_work'], .05)

    def test_legacy_threshold_is_anchored_once_and_base_is_not_decayed(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE proactive_gate_state SET value=? WHERE id=1', (json.dumps({'offsets': {'long_work': .2}}),))
        migrated = self.new_gate()
        self.clock.advance(C.FEEDBACK_OFFSET_HALF_LIFE_SEC)
        self.assertEqual(self.new_gate().get_stats()['threshold_offsets']['long_work'], .1)
        self.assertEqual(migrated.base_threshold, .5)
        self.assertEqual(migrated._get_adjusted_threshold('idle'), .5)

    def test_clock_rollback_cannot_amplify_a_threshold_offset(self):
        self.gate.adjust_threshold('long_work', .2)
        self.clock.advance(-3600)
        self.assertEqual(self.gate.get_stats()['threshold_offsets']['long_work'], .2)

    def test_legacy_migration_does_not_overwrite_concurrent_feedback(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE proactive_gate_state SET value=? WHERE id=1', (json.dumps({'offsets': {'long_work': .2}}),))
        read_ready, release_migration, writer_started = Event(), Event(), Event()
        class MigratingGate(GateKeeper):
            def _read_state(inner, conn):
                super()._read_state(conn)
                read_ready.set()
                if not release_migration.wait(3):
                    raise TimeoutError('migration test did not release its writer')
        def feedback():
            writer_started.set()
            self.gate.adjust_threshold('long_work', .05)
        with ThreadPoolExecutor(max_workers=2) as pool:
            migration = pool.submit(MigratingGate, self.path, clock=self.clock)
            self.assertTrue(read_ready.wait(3))
            writer = pool.submit(feedback)
            self.assertTrue(writer_started.wait(3))
            try:
                # Without a transaction around migration, this writer can finish
                # and then have its effect replaced by the migration's old snapshot.
                writer.result(timeout=.15)
            except TimeoutError:
                pass
            finally:
                release_migration.set()
            migration.result(timeout=3)
            writer.result(timeout=3)
        self.assertEqual(self.new_gate().get_stats()['threshold_offsets']['long_work'], .25)

    def test_same_event_applies_exactly_once(self):
        self.event()
        self.assertTrue(self.learner.process_feedback('event', 'accept')['applied'])
        self.assertFalse(self.learner.process_feedback('event', 'accept')['applied'])
        self.assertFalse(self.learner.process_feedback('event', 'reject', quiet_hours=2)['applied'])
        self.assertFalse(self.gate.is_silent)
        self.assertAlmostEqual(self.gate.get_stats()['threshold_offsets']['long_work'], -.02)

    def test_explicit_feedback_corrects_timeout_exactly_once(self):
        self.event(seen=True)
        self.expose(seconds=300)
        result = self.learner.process_feedback('event', 'accept')
        self.assertTrue(result['applied'])
        self.assertTrue(result['corrected'])
        self.assertEqual(result['feedback'], 'accept')
        self.assertAlmostEqual(self.gate.get_stats()['threshold_offsets']['long_work'], -.02)
        self.assertFalse(self.learner.process_feedback('event', 'accept')['applied'])
        history = self.learner.feedback_history('event')
        self.assertEqual([entry['source'] for entry in history], ['timeout', 'explicit'])
        self.assertEqual(history[1]['supersedes_revision'], history[0]['revision'])

    def test_quiet_does_not_shorten_existing_quiet(self):
        self.gate.enter_silent_mode(4)
        self.clock.advance(60)
        self.gate.enter_silent_mode(1)
        self.assertEqual(datetime.fromisoformat(self.gate.get_stats()['silent_until']), self.clock.value.replace(hour=16, minute=0))

    def test_unknown_or_wrong_scope_feedback_does_not_mutate(self):
        self.event(channel='wechat', chat_id='__wechat__', recipient='alice')
        with self.assertRaises(KeyError):
            self.learner.process_feedback('event', 'reject', channel='wechat', chat_id='__wechat__', recipient_id='bob')
        with self.assertRaises(KeyError):
            self.learner.process_feedback('missing', 'reject')
        with self.assertRaises(KeyError):
            self.learner.seen('event', 'local_ws', '__proactive__')
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})

    def test_unrelated_session_message_is_not_acceptance(self):
        self.event(seen=True)
        self.assertIsNone(self.learner.on_user_message('谢谢', channel='local_ws', chat_id='different'))
        self.assertEqual(self.learner.get_pending_count(), 1)

    def test_unrelated_topic_in_same_chat_is_not_acceptance(self):
        self.event(seen=True)
        self.assertIsNone(self.learner.on_user_message('帮我修一下 stop 按钮', channel='local_ws', chat_id='__proactive__'))
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})
        self.assertFalse(self.gate.is_silent)

    def test_ambiguous_reply_is_not_assigned_to_latest(self):
        self.event('first')
        self.event('second')
        self.assertIsNone(self.learner.on_user_message('谢谢', channel='local_ws', chat_id='__proactive__'))
        self.assertEqual(self.learner.get_pending_count(), 2)

    def test_wechat_reply_only_updates_matching_recipient(self):
        self.event(channel='wechat', chat_id='__wechat__', recipient='alice')
        self.assertIsNone(self.learner.on_user_message('谢谢', channel='wechat', chat_id='__wechat__', recipient_id='bob'))
        result = self.learner.on_user_message('谢谢提醒', channel='wechat', chat_id='__wechat__', recipient_id='alice')
        self.assertEqual(result['feedback'], 'accept')

    def test_quiet_command_without_pending_event_is_respected(self):
        self.learner.on_user_message('请不要打扰', channel='local_ws', chat_id='normal-chat')
        self.assertTrue(self.gate.is_silent)

    def test_quiet_command_respects_specified_duration(self):
        for text, minutes in [('安静两小时', 120), ('请安静30分钟', 30), ('让我安静半小时', 30)]:
            with self.subTest(text=text):
                self.gate.exit_silent_mode()
                self.learner.on_user_message(text, channel='local_ws', chat_id='normal-chat')
                until = datetime.fromisoformat(self.gate.get_stats()['silent_until'])
                self.assertEqual(until, self.clock() + timedelta(minutes=minutes))

    def test_invalid_feedback_does_not_consume_event(self):
        self.event()
        for outcome, hours in [('garbage', None), ('accept', 1), ('reject', float('nan')), ('reject', 25)]:
            with self.assertRaises(ValueError):
                self.learner.process_feedback('event', outcome, quiet_hours=hours)
        self.assertEqual(self.learner.get_pending_count(), 1)

    def test_atomic_rollback_restores_event_and_policy(self):
        self.event()
        original = self.gate.learn
        def broken(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('simulated storage failure')
        with patch.object(self.gate, 'learn', broken), self.assertRaises(RuntimeError):
            self.learner.process_feedback('event', 'reject')
        self.assertEqual(self.gate.get_stats()['threshold_offsets'], {})
        self.assertEqual(self.learner.get_pending_count(), 1)

    def test_concurrent_processes_do_not_apply_twice(self):
        self.event()
        learners = [ExperienceLearner(self.new_gate()), ExperienceLearner(self.new_gate())]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda learner: learner.process_feedback('event', 'accept'), learners))
        self.assertEqual(sum(item['applied'] for item in results), 1)
        self.assertAlmostEqual(self.new_gate().get_stats()['threshold_offsets']['long_work'], -.02)

    def test_text_classifier_does_not_use_substrings(self):
        for text in ['我不需要安静', '解释 stop 命令', '这个服务需要 quiet 模式吗', '不用了谢谢的英文怎么说', '明天要交报告']:
            self.assertIsNone(self.learner.classify_user_response(text), text)
            self.assertFalse(requests_quiet(text), text)

    def test_user_activity_and_midnight_cooldown(self):
        self.gate.note_user_activity()
        self.assertEqual(self.gate.should_speak(Trigger('idle', .8))[1], 'user_active')
        self.clock.advance(C.USER_ACTIVITY_GRACE_SEC)
        self.assertTrue(self.gate.should_speak(Trigger('idle', .8))[0])
        self.gate.min_interval_minutes = 15
        self.clock.value = datetime(2026, 12, 6, 23, 59)
        self.gate.record_proactive('long_work', 'care')
        self.clock.advance(240)
        self.assertEqual(self.gate.should_speak(Trigger('idle', .8))[1], 'global_cooldown')


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def ready(self, engine):
        from proactive.decisions import OpportunityDecision
        clock = Clock()
        engine.gate.now = clock
        engine.gate.quiet_hours = (0, 0)
        engine.context_provider = lambda: {'process_name':'Code.exe','app_category':'work','idle_seconds':0}
        engine._refresh_context()
        clock.advance(C.CONTEXT_STABLE_SEC)
        engine.generator.assess = AsyncMock(return_value=OpportunityDecision(action='notify', reason='useful',
            helpfulness=.8, suggested_task='休息一下', user_benefit='结束持续工作', evidence_ids=['trigger']))

    async def test_quiet_during_semantic_decision_avoids_the_second_model_call(self):
        from proactive.engine import ProactiveEngine
        with tempfile.TemporaryDirectory() as directory:
            engine = ProactiveEngine(str(Path(directory) / 'app.db'))
            self.ready(engine)
            engine._gather_context_from_db = lambda: {}
            async def decision(*args):
                engine.set_quiet(2)
                from proactive.decisions import OpportunityDecision
                return OpportunityDecision(action='abstain', reason='stale approval')
            engine.generator.assess = decision
            engine.generator.generate = AsyncMock()
            await engine._process_trigger(Trigger('long_work', 1, timestamp=engine.gate.now()))
            engine.generator.generate.assert_not_called()

    async def test_quiet_while_waiting_for_broadcast_lock_prevents_starting_transport(self):
        from bus.broadcaster import EventBroadcaster
        from proactive.dispatcher import Dispatcher
        class Socket:
            send_text = AsyncMock()
        socket = Socket()
        broadcaster = EventBroadcaster()
        await broadcaster.register(socket)
        with tempfile.TemporaryDirectory() as directory:
            gate = GateKeeper(str(Path(directory) / 'app.db'))
            learner = ExperienceLearner(gate)
            dispatcher = Dispatcher(None, None, gate.db_path, learner)
            allowed = True
            await broadcaster._lock.acquire()
            with patch('api.chat_routes.ensure_session'), patch('api.chat_routes.save_message', return_value=7), \
                 patch('bus.broadcaster.get_broadcaster', return_value=broadcaster), \
                 patch.object(dispatcher, '_push_wechat', new=AsyncMock()) as push:
                task = asyncio.create_task(dispatcher.dispatch('休息一下？', Trigger('long_work', 1), 'care', can_deliver=lambda: allowed))
                await asyncio.sleep(0)
                allowed = False
                broadcaster._lock.release()
                await task
                socket.send_text.assert_not_called()
                push.assert_not_called()
                await dispatcher.close()

    async def test_generation_failure_does_not_send_a_fallback_or_consume_daily_budget(self):
        from proactive.engine import ProactiveEngine
        with tempfile.TemporaryDirectory() as directory:
            engine = ProactiveEngine(str(Path(directory) / 'app.db'))
            self.ready(engine)
            engine._gather_context_from_db = lambda: {}
            engine.generator._call_llm = AsyncMock(side_effect=RuntimeError('model offline'))
            engine.generator._build_system_prompt = lambda *args: 'test'
            engine.dispatcher.dispatch = AsyncMock()
            await engine._process_trigger(Trigger('long_work', 1, timestamp=engine.gate.now()))
            engine.dispatcher.dispatch.assert_not_called()
            self.assertEqual(engine.gate.get_stats()['today_count'], 0)
            self.assertEqual(engine.experience.get_pending_count(), 0)

    async def test_quiet_arriving_during_generation_prevents_delivery(self):
        from proactive.engine import ProactiveEngine
        with tempfile.TemporaryDirectory() as directory:
            engine = ProactiveEngine(str(Path(directory) / 'app.db'))
            self.ready(engine)
            engine._gather_context_from_db = lambda: {}
            async def generate(**kwargs):
                engine.set_quiet(2)
                return '该休息一下了', None
            engine.generator.generate = generate
            engine.dispatcher.dispatch = AsyncMock()
            await engine._process_trigger(Trigger('long_work', 1, timestamp=engine.gate.now()))
            engine.dispatcher.dispatch.assert_not_called()

    async def test_unanswered_delivery_blocks_another_model_call(self):
        from proactive.engine import ProactiveEngine
        with tempfile.TemporaryDirectory() as directory:
            engine = ProactiveEngine(str(Path(directory) / 'app.db'))
            self.ready(engine)
            engine.experience.register_proactive_event('first', 'long_work', 'care')
            engine.experience.delivered('first', 'local_ws', '__proactive__')
            await engine._process_trigger(Trigger('idle', 1, timestamp=engine.gate.now()))
            engine.generator.assess.assert_not_called()

    async def test_dispatch_registers_event_before_a_fast_ui_receipt(self):
        from proactive.dispatcher import Dispatcher
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            gate = GateKeeper(str(Path(directory) / 'app.db'))
            learner = ExperienceLearner(gate)
            dispatcher = Dispatcher(None, None, gate.db_path, learner)
            async def fast_receipt(payload, **kwargs):
                learner.seen(payload['event_id'], 'local_ws', '__proactive__')
                learner.process_feedback(payload['event_id'], 'accept')
                return 1
            broadcaster = SimpleNamespace(broadcast=AsyncMock(side_effect=fast_receipt))
            with patch('api.chat_routes.ensure_session'), patch('api.chat_routes.save_message', return_value=7), \
                 patch('bus.broadcaster.get_broadcaster', return_value=broadcaster), \
                 patch.object(dispatcher, '_push_wechat', new=AsyncMock()), patch.object(dispatcher, '_do_tts', new=AsyncMock()):
                event_id = await dispatcher.dispatch('休息一下？', Trigger('long_work', 1), 'care')
                self.assertEqual(learner.get_event(event_id)['status'], 'accept')
                await dispatcher.close()

    async def test_failed_wechat_send_is_not_a_delivery(self):
        from proactive.dispatcher import Dispatcher
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            gate = GateKeeper(str(Path(directory) / 'app.db'))
            learner = ExperienceLearner(gate)
            learner.register_proactive_event('failed', 'long_work', 'care')
            dispatcher = Dispatcher(None, None, gate.db_path, learner)
            wechat = SimpleNamespace(is_online=True, last_user_id='alice', send_text=AsyncMock(side_effect=RuntimeError('offline')))
            with patch('channels.wechat.WeChatChannel.get_instance', return_value=wechat):
                await dispatcher._push_wechat('休息一下？', 'failed', lambda: True)
            with self.assertRaises(KeyError):
                learner.seen('failed', 'wechat', '__wechat__', 'alice')
            self.assertEqual(gate.get_stats()['threshold_offsets'], {})

    async def test_failed_persistence_never_broadcasts(self):
        from proactive.dispatcher import Dispatcher
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            gate = GateKeeper(str(Path(directory) / 'app.db'))
            learner = ExperienceLearner(gate)
            dispatcher = Dispatcher(None, None, gate.db_path, learner)
            broadcaster = SimpleNamespace(broadcast=AsyncMock())
            with patch('api.chat_routes.ensure_session'), patch('api.chat_routes.save_message', side_effect=OSError('disk full')), \
                 patch('bus.broadcaster.get_broadcaster', return_value=broadcaster):
                with self.assertRaises(OSError):
                    await dispatcher.dispatch('休息一下？', Trigger('long_work', 1), 'care')
                broadcaster.broadcast.assert_not_called()
                self.assertEqual(learner.list_events(), [])  # Registration and persistence roll back together.


if __name__ == '__main__':
    unittest.main()
