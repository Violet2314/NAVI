"""
engine.py — 主动对话引擎：后台循环，串联所有模块

双入口调度（本项目的工程划分，区别于论文里的双系统思考）：
- System 1: Collector 回调 → 实时触发检测（同步→async 桥接）
- System 2: 定时巡检 → 查 DB 深度分析

数据流：
  Collector 回调 / DB 查询 → TriggerDetector → ThoughtBuffer
  → GateKeeper → StrategySelector → LLM Generator → Dispatcher

集成方式：
- System 1 通过 on_activity_change 等回调接入（同步→async 桥接）
- System 2 通过 sqlite3 查询 window_activities 表接入
- 不依赖 MessageBus 的 topic 订阅（MessageBus 无此能力）
"""
import asyncio
import logging
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from proactive.triggers import Trigger, TriggerDetector
from proactive.thought_buffer import ThoughtBuffer
from proactive.gate import GateKeeper
from proactive.strategies import StrategySelector
from proactive.generator import ProactiveMessageGenerator
from proactive.dispatcher import Dispatcher
from proactive.experience import ExperienceLearner
from proactive.opportunities import OpportunityStore
from proactive import constants as C
from proactive.constants import (
    PATROL_INTERVAL_SEC, PATROL_INITIAL_DELAY_SEC,
    EVENT_CONSUME_TIMEOUT_SEC,
    BUFFER_MERGE_WINDOW_SEC, BUFFER_CHECK_INTERVAL_SEC,
    FEEDBACK_CHECK_INTERVAL_SEC,
    DB_LOOKBACK_HOURS, DB_LOOKBACK_LIMIT,
)

if TYPE_CHECKING:
    from channels.local_ws import LocalWSChannel
    from session.manager import SessionManager

logger = logging.getLogger("navi.proactive.engine")
from observability.trace import traced


class ProactiveEngine:
    """
    主动对话引擎 — Navi 的"后台大脑"。

    启动后在后台持续运行四个 async 任务：
    1. _system1_consumer: 消费 Collector 回调事件
    2. _system2_patrol: 定时巡检 DB
    3. _buffer_flusher: 定期检查 ThoughtBuffer 并处理
    4. _feedback_checker: 结算可见性超时及中性过期

    使用方式：
        engine = ProactiveEngine(...)
        await engine.start()
        # 在 ActivityTracker 初始化时注册回调：
        tracker = ActivityTracker(..., on_activity_change=engine.on_activity_change)
    """

    def __init__(
        self,
        db_path: str,
        ws_channel: Optional["LocalWSChannel"] = None,
        session_manager: Optional["SessionManager"] = None,
        llm_provider=None,
        soul_content: str = "",
        patrol_interval: int = PATROL_INTERVAL_SEC,
        buffer_merge_window: int = BUFFER_MERGE_WINDOW_SEC,
        context_provider=None,
    ):
        self.db_path = db_path
        from pathlib import Path
        from config import get_config
        from observability.trace import TraceStore
        self.trace_store = TraceStore(Path(db_path).parent / "traces",
                                      enabled=get_config().tracing.get("enabled", True))
        self.soul_content = soul_content
        self.patrol_interval = patrol_interval

        # ── 子模块 ──
        self.thought_buffer = ThoughtBuffer(merge_window_sec=buffer_merge_window)
        self.gate = GateKeeper(db_path)
        self.trigger_detector = TriggerDetector(db_path, clock=lambda: self.gate.now())
        self.strategies = StrategySelector(soul_content)
        self.generator = ProactiveMessageGenerator(llm_provider, soul_content)
        self.experience = ExperienceLearner(self.gate)
        self.opportunities = OpportunityStore(self.gate)
        self.context_provider = context_provider
        self._current_activity = {}
        self._owner = uuid.uuid4().hex
        self._shutdown = False
        self.dispatcher = Dispatcher(ws_channel, session_manager, db_path, experience=self.experience)
        self._trigger_lock = asyncio.Lock()
        self._policy_revision = 0

        # ── 运行时状态 ──
        self._event_queue: asyncio.Queue = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running = False
        self._tasks: list[asyncio.Task] = []

    # ═══════════════════════════════════════════════════════════════════
    #  启动 / 停止
    # ═══════════════════════════════════════════════════════════════════

    async def start(self) -> None:
        """启动引擎（采集、巡检、候选与反馈四个后台任务）"""
        if self._running:
            logger.warning("ProactiveEngine already running")
            return

        self._loop = asyncio.get_running_loop()
        self._running = True
        self._shutdown = False
        self.opportunities.invalidate_context()

        self._tasks = [
            asyncio.create_task(self._system1_consumer(), name="proactive_s1"),
            asyncio.create_task(self._system2_patrol(), name="proactive_s2"),
            asyncio.create_task(self._buffer_flusher(), name="proactive_buf"),
            asyncio.create_task(self._feedback_checker(), name="proactive_fb"),
        ]

        logger.info(
            f"🚀 ProactiveEngine started "
            f"(patrol={self.patrol_interval}s, "
            f"buffer={self.thought_buffer.merge_window}s)"
        )

    async def stop(self) -> None:
        """停止引擎"""
        self._running = False
        self._shutdown = True
        self._policy_revision += 1
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.dispatcher.close()
        self._tasks.clear()
        self.thought_buffer.clear()
        logger.info("ProactiveEngine stopped")

    @property
    def is_running(self) -> bool:
        return self._running

    # ═══════════════════════════════════════════════════════════════════
    #  System 1：Collector 回调入口（同步→async 桥接）
    # ═══════════════════════════════════════════════════════════════════

    def on_activity_change(self, segment_data: dict) -> None:
        """
        ActivityTracker 活动段切换时的回调。

        这是同步方法（Collector 运行在独立线程），
        通过 call_soon_threadsafe 桥接到 async 事件队列。
        """
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(
                self._event_queue.put_nowait,
                ("activity_change", segment_data),
            )

    def on_blacklist_hit(self, app_info: dict) -> None:
        """BlacklistMonitor 检测到黑名单应用时的回调"""
        logger.info(f"📥 on_blacklist_hit called: {app_info}, loop={self._loop is not None}, running={self._running}")
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(
                self._event_queue.put_nowait,
                ("blacklist_hit", app_info),
            )
        else:
            logger.warning(f"⚠️ on_blacklist_hit 被忽略：loop={self._loop}, running={self._running}")

    def on_idle_change(self, is_idle: bool, idle_seconds: int) -> None:
        """IdleDetector 空闲状态变化时的回调"""
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(
                self._event_queue.put_nowait,
                ("idle_change", {"is_idle": is_idle, "seconds": idle_seconds}),
            )

    def on_emotion_shift(self, emotion_context: dict) -> None:
        """EmotionTrigger 检测到情绪突变时的回调"""
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(
                self._event_queue.put_nowait,
                ("emotion_shift", emotion_context),
            )

    # ═══════════════════════════════════════════════════════════════════
    #  System 1：async 事件消费者
    # ═══════════════════════════════════════════════════════════════════

    async def _system1_consumer(self) -> None:
        """消费 Collector 回调事件队列，检测实时触发"""
        logger.info("System 1 consumer started")
        while self._running:
            try:
                event_type, data = await asyncio.wait_for(
                    self._event_queue.get(), timeout=EVENT_CONSUME_TIMEOUT_SEC
                )
                self._refresh_context()
                if event_type == 'emotion_shift' and data.get('trigger_type') == 'emotion_recovery':
                    self.opportunities.resolve_topics({'emotion_shift'}, 'emotion_recovered')
                triggers = self.trigger_detector.detect_realtime(event_type, data)
                for trigger in triggers:
                    self.thought_buffer.add(trigger)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"System 1 error: {e}", exc_info=True)

    # ═══════════════════════════════════════════════════════════════════
    #  System 2：定时巡检
    # ═══════════════════════════════════════════════════════════════════

    async def _system2_patrol(self) -> None:
        """每 N 秒查 DB，做深度分析"""
        logger.info(f"System 2 patrol started (interval={self.patrol_interval}s)")
        # 首次启动延迟，等系统稳定
        await asyncio.sleep(PATROL_INITIAL_DELAY_SEC)

        while self._running:
            try:
                self._refresh_context()
                context = self._gather_context_from_db()
                triggers = self.trigger_detector.detect_deep(context)
                for trigger in triggers:
                    self.thought_buffer.add(trigger)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"System 2 patrol error: {e}", exc_info=True)

            await asyncio.sleep(self.patrol_interval)

    # ═══════════════════════════════════════════════════════════════════
    #  ThoughtBuffer 消费者
    # ═══════════════════════════════════════════════════════════════════

    async def _buffer_flusher(self) -> None:
        """定期检查 ThoughtBuffer，合并后处理"""
        logger.info("Buffer flusher started")
        while self._running:
            try:
                if self.thought_buffer.is_ready():
                    for trigger in self.thought_buffer.drain():
                        self.opportunities.offer(trigger)
                self._refresh_context()
                for trigger in self.opportunities.due_followups():
                    self.opportunities.offer(trigger)
                await self._drain_opportunities()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Buffer flusher error: {e}", exc_info=True)

            await asyncio.sleep(BUFFER_CHECK_INTERVAL_SEC)

    # ═══════════════════════════════════════════════════════════════════
    #  反馈超时检查
    # ═══════════════════════════════════════════════════════════════════

    async def _feedback_checker(self) -> None:
        """定期检查是否有主动消息超时未收到反馈"""
        logger.info("Feedback checker started")
        while self._running:
            try:
                timed_out = self.experience.check_timeouts()
                if timed_out:
                    logger.debug(f"Feedback timeout: {timed_out}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Feedback checker error: {e}", exc_info=True)

            await asyncio.sleep(FEEDBACK_CHECK_INTERVAL_SEC)

    # ═══════════════════════════════════════════════════════════════════
    #  统一处理流程
    # ═══════════════════════════════════════════════════════════════════

    @traced("proactive")
    async def _process_trigger(self, trigger: Trigger) -> str | None:
        async with self._trigger_lock:
            return await self._process_trigger_locked(trigger)

    async def _process_trigger_locked(self, trigger: Trigger) -> str | None:
        self._refresh_context()
        candidate_id = self.opportunities.offer(trigger)
        if candidate_id:
            candidate = self.opportunities.claim(self._owner, candidate_id)
            if candidate:
                await self._run_candidate(candidate)
        return candidate_id

    def _refresh_context(self):
        if self.context_provider is None:
            return
        try:
            snapshot = self.context_provider()
            if not snapshot:
                self._current_activity = {}
                self.opportunities.invalidate_context()
                return
            self.opportunities.observe(snapshot)
            self._current_activity = dict(snapshot)
        except Exception as exc:
            self._current_activity = {}
            self.opportunities.invalidate_context()
            logger.debug('Proactive context unavailable: %s', exc)

    async def _drain_opportunities(self, batch_size: int = 2):
        async with self._trigger_lock:
            for _ in range(batch_size):
                candidate = self.opportunities.claim(self._owner)
                if not candidate:
                    break
                await self._run_candidate(candidate)

    def _delivery_allowed(self, candidate_id, trigger, revision) -> bool:
        self._refresh_context()
        event_id = f'opportunity_{candidate_id}'
        if self._shutdown or revision != (self._policy_revision, self.opportunities.runtime()['revision']):
            return False
        if not self.opportunities.may_start_transport(candidate_id, self._owner, event_id):
            return False
        current, _ = self.opportunities.valid_condition(self.opportunities.get(candidate_id))
        return current and self.opportunities.availability()[0] and self.gate.should_speak(trigger, delivery_id=event_id)[0]

    @traced('proactive_opportunity')
    async def _run_candidate(self, candidate: dict):
        from observability.trace import record
        candidate_id = candidate['candidate_id']
        trigger = Trigger(**{**candidate['trigger'], 'timestamp': datetime.fromisoformat(candidate['trigger']['timestamp'])})
        try:
            self._refresh_context()
            current, reason = self.opportunities.valid_condition(candidate)
            if not current:
                self.opportunities.resolve_condition(candidate_id, reason)
                return
            self.experience.check_timeouts()
            passed, reason = self.gate.should_speak(trigger)
            if passed and self.experience.has_pending_delivery():
                passed, reason = False, 'awaiting_feedback'
            if passed:
                passed, reason = self.opportunities.availability()
            record('gate_decision', candidate_id=candidate_id, stage='rules', passed=passed, reason=reason)
            if not passed:
                if reason in {'topic_disabled', 'daily_limit'} or reason.startswith('urgency'):
                    self.opportunities.finish(candidate_id, self._owner, 'dropped', reason)
                elif reason.startswith('silent_mode'):
                    self.opportunities.finish(candidate_id, self._owner, 'cancelled', 'quiet_requested')
                else:
                    self.opportunities.defer(candidate_id, self._owner, reason)
                return
            if not self.opportunities.reserve_model_budget(candidate_id, self._owner):
                if candidate['attempts'] >= C.OPPORTUNITY_MAX_ATTEMPTS:
                    self.opportunities.finish(candidate_id, self._owner, 'dropped', 'attempt_limit')
                else:
                    self.opportunities.defer(candidate_id, self._owner, 'model_budget')
                return
            revision = self._policy_revision, self.opportunities.runtime()['revision']
            context = self._gather_context_from_db()
            context['availability'] = {'ready': True, 'reason': 'available'}
            decision = await asyncio.wait_for(self.generator.assess(trigger, context), timeout=C.PROACTIVE_MODEL_TIMEOUT_SEC)
            self.opportunities.save_decision(candidate_id, self._owner, decision.model_dump())
            if not self._delivery_allowed(candidate_id, trigger, revision):
                self.opportunities.defer(candidate_id, self._owner, 'context_changed')
                return
            if decision.action == 'abstain':
                self.opportunities.finish(candidate_id, self._owner, 'dropped', decision.reason)
                return
            if decision.action == 'defer':
                self.opportunities.defer(candidate_id, self._owner, decision.reason, decision.defer_seconds)
                return
            if decision.helpfulness < C.OPPORTUNITY_MIN_HELPFULNESS:
                self.opportunities.finish(candidate_id, self._owner, 'dropped', 'low_expected_benefit')
                return
            context['proposal'] = decision.model_dump()
            strategy = self.strategies.select(trigger, context)
            message, emotion = await asyncio.wait_for(self.generator.generate(strategy=strategy, trigger=trigger,
                context=context, soul_content=self.soul_content), timeout=C.PROACTIVE_MODEL_TIMEOUT_SEC)
            if not message.strip():
                self.opportunities.defer(candidate_id, self._owner, 'generation_unavailable')
                return
            if not self._delivery_allowed(candidate_id, trigger, revision):
                self.opportunities.defer(candidate_id, self._owner, 'context_changed')
                return
            mode = 'feed' if decision.action == 'store' else 'push'
            event_id = await self.dispatcher.dispatch(message, trigger, strategy, emotion,
                can_deliver=lambda: self._delivery_allowed(candidate_id, trigger, revision),
                candidate_id=candidate_id, opportunities=self.opportunities, owner=self._owner, mode=mode)
            if event_id:
                record('proactive_published', candidate_id=candidate_id, event_id=event_id,
                       delivery_mode=mode, output=message)
            else:
                self.opportunities.defer(candidate_id, self._owner, 'delivery_invalidated')
        except asyncio.CancelledError:
            self.opportunities.defer(candidate_id, self._owner, 'worker_stopped', 1)
            raise
        except Exception as exc:
            record('opportunity_failed', candidate_id=candidate_id, error_type=type(exc).__name__)
            logger.warning('Opportunity %s failed: %s', candidate_id, exc)
            self.opportunities.defer(candidate_id, self._owner, 'preparation_failed')

    def _gather_context_from_db(self) -> dict:
        """从 SQLite 查询最近活动，并注入用户画像与实时状态，构建完整上下文。"""
        # ── 1. 窗口活动（原有逻辑）────────────────────────────────────────
        rows = []
        try:
            lookback = max(DB_LOOKBACK_HOURS, C.LONG_WORK_THRESHOLD_MIN / 60 + 1)
            cutoff = (self.gate.now() - timedelta(hours=lookback)).isoformat()
            with closing(sqlite3.connect(self.db_path)) as conn:
                rows = conn.execute(f"""
                SELECT process_name, window_title, app_category,
                       duration_sec, started_at
                FROM window_activities
                WHERE datetime(COALESCE(ended_at,started_at)) > datetime(?)
                  AND is_synced != -1
                ORDER BY started_at DESC
                LIMIT 5000
            """, (cutoff,)).fetchall()
        except Exception as e:
            logger.error(f"DB query failed: {e}")

        # ── 2. 用户已知事实（FactMemory）──────────────────────────────────
        user_facts: list[str] = []
        try:
            from memory.fact_memory import get_fact_memory
            fm = get_fact_memory()
            facts = fm.get_all_facts(limit=20)
            user_facts = [f["content"] for f in facts if f.get("content")]
        except Exception as e:
            logger.debug(f"FactMemory 读取跳过: {e}")

        # ── 3. 实时工作状态（WorkingMemory）──────────────────────────────
        working_summary: dict = {}
        try:
            from memory.working_memory import get_working_memory
            wm = get_working_memory()
            working_summary = wm.get_session_summary()
        except Exception as e:
            logger.debug(f"WorkingMemory 读取跳过: {e}")

        current = self._current_activity
        if current.get('started_at'):
            rows.insert(0, (current.get('process_name',''), current.get('window_title',''),
                           current.get('app_category',''), current.get('duration_sec',0), current['started_at']))
        return {
            "recent_activities": rows[:DB_LOOKBACK_LIMIT],
            "activity_timeline": rows,
            "current_activity": current,
            "current_time": self.gate.now().isoformat(),
            "user_facts": user_facts,
            "working_summary": working_summary,
            "recent_feedback": [{key: item[key] for key in ('trigger_type', 'strategy', 'feedback', 'feedback_source', 'feedback_at')}
                                for item in self.experience.list_events(5) if item['feedback']],
        }

    # ═══════════════════════════════════════════════════════════════════
    #  外部接口
    # ═══════════════════════════════════════════════════════════════════

    def on_user_message(self, text: str, *, channel: str, chat_id: str, recipient_id: str = "", event_id: str | None = None):
        self._policy_revision += 1
        self.opportunities.bump_revision()
        self.opportunities.resolve_topics({'periodic_chat'}, 'conversation_resumed')
        result = self.experience.on_user_message(text, channel=channel, chat_id=chat_id, recipient_id=recipient_id, event_id=event_id)
        if self.gate.is_silent:
            self.opportunities.cancel_pending('quiet_requested')
            self.thought_buffer.clear()
        from proactive.scope import preference_command
        preference = preference_command(text)
        if preference:
            self.opportunities.resolve_topics({preference[0]}, 'preference_changed')
        return result

    def submit_feedback(self, event_id: str, feedback: str, *, quiet_hours: float | None = None):
        result = self.experience.process_feedback(event_id, feedback, channel="local_ws", chat_id="__proactive__",
                                                  quiet_hours=quiet_hours)
        if result.get("applied"):
            self._policy_revision += 1
            self.opportunities.bump_revision()
            if quiet_hours is not None:
                self.opportunities.cancel_pending('quiet_requested')
                self.thought_buffer.clear()
        return result

    def set_quiet(self, hours: float):
        self.gate.enter_silent_mode(hours)
        self._policy_revision += 1
        self.thought_buffer.clear()
        self.opportunities.cancel_pending('quiet_requested')

    def resume(self):
        self.gate.exit_silent_mode()
        self._policy_revision += 1
        self.opportunities.bump_revision()

    def set_topic_preference(self, topic: str, enabled: bool, *, source: str = 'explicit_ui'):
        with self.gate.transaction():
            result = self.gate.set_topic_preference(topic, enabled, source=source)
            self._policy_revision += 1
            self.opportunities.resolve_topics({topic}, 'preference_changed')
        return result

    def note_typing(self, seconds: int = 20):
        self._policy_revision += 1
        self.opportunities.note_activity(seconds)

    def get_stats(self) -> dict:
        """获取引擎状态（用于调试/API）"""
        return {
            "running": self._running,
            "buffer_size": self.thought_buffer.size,
            "pending_feedback": self.experience.get_pending_count(),
            "gate": self.gate.get_stats(),
            "availability": dict(zip(('ready','reason'), self.opportunities.availability())),
            "waiting_opportunities": len(self.opportunities.list(status='queued', limit=100)),
        }
