"""Cross-turn races with the real AgentLoop, channel, tools and temporary SQLite.

Providers and transports are deterministic doubles. No collectors, remote models,
WeChat account or user data participate in these tests.
"""

import asyncio
import gc
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from threading import Event as ThreadEvent
from unittest.mock import AsyncMock, patch

from fastapi.websockets import WebSocketDisconnect

from agent.loop import AgentLoop
from agent.tools.cron import CronTool
from agent.tools.message import MessageTool
from agent.tools.proactive import ProactiveTool
from agent.tools.spawn import SpawnTool
from bus.broadcaster import EventBroadcaster
from bus.events import InboundMessage
from bus.queue import MessageBus
from channels.local_ws import LocalWSChannel
from cron.service import CronService
from providers.base import LLMResponse, ToolCallRequest
from observability.trace import record
from session.manager import SessionManager


async def wait(event):
    await asyncio.wait_for(event.wait(), 10)


def inbound(chat="a", content="hello", channel="local_ws"):
    return InboundMessage(channel=channel, chat_id=chat, sender_id="test", content=content)


class Socket:
    """In-memory ASGI transport boundary; the production channel remains unmodified."""
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.accepted = asyncio.Event()
        self.replied = asyncio.Event()

    async def accept(self):
        self.accepted.set()

    async def receive_text(self):
        data = await self.incoming.get()
        if data is None:
            raise WebSocketDisconnect(1000)
        return json.dumps(data)

    async def send_text(self, value):
        event = json.loads(value)
        self.sent.append(event)
        if event["type"] == "stream_end":
            self.replied.set()

    async def send_json(self, value):
        await self.send_text(json.dumps(value))


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_scope_does_not_leave_interactive_authority_in_caller(self):
        engine = SimpleNamespace(set_topic_preference=lambda *args, **kwargs: {"ok":True})
        tool = ProactiveTool(lambda: engine)
        with tool.bind_context("local_ws", "a"):
            tool.set_interactive(True, "以后不要提醒我休息")
        result = await tool.execute("preference", topic="long_work", enabled=False)
        self.assertTrue(result.startswith("Error:"))
        self.assertFalse(tool._interactive.get())

    async def test_parallel_messages_keep_callback_destination_and_reply_id(self):
        baseline = AsyncMock()
        tool = MessageTool(baseline)
        captures = {"a": [], "b": []}
        ready = {key: asyncio.Event() for key in captures}

        async def turn(key, other):
            async def capture(message):
                captures[key].append(message)
            with tool.capture(capture, channel="local_ws", chat_id=key):
                with tool.bind_context("local_ws", key, f"reply-{key}"):
                    ready[key].set()
                    await wait(ready[other])
                    await tool.execute(key, media=[f"{key}.png"])
                    self.assertTrue(tool.sent_in_turn)

        await asyncio.gather(turn("a", "b"), turn("b", "a"))
        for key in captures:
            self.assertEqual(len(captures[key]), 1)
            message = captures[key][0]
            self.assertEqual((message.chat_id, message.content, message.media), (key, key, [f"{key}.png"]))
            self.assertEqual(message.metadata["message_id"], f"reply-{key}")
        baseline.assert_not_awaited()
        self.assertIs(tool._send_callback, baseline)
        self.assertFalse(tool.sent_in_turn)

    async def test_capture_only_handles_its_destination_and_restores_after_failure(self):
        baseline, captured = AsyncMock(), AsyncMock()
        tool = MessageTool(baseline, "cli", "default")
        with self.assertRaisesRegex(RuntimeError, "failed"):
            with tool.capture(captured, channel="local_ws", chat_id="a"):
                with tool.bind_context("local_ws", "a"):
                    await tool.execute("other", channel="wechat", chat_id="b")
                    self.assertFalse(tool.sent_in_turn)
                    raise RuntimeError("failed")
        await tool.execute("normal")
        captured.assert_not_awaited()
        self.assertEqual([(call.args[0].channel, call.args[0].chat_id) for call in baseline.await_args_list],
                         [("wechat", "b"), ("cli", "default")])

    async def test_cancelled_capture_does_not_change_another_turn(self):
        baseline, captured = AsyncMock(), AsyncMock()
        tool = MessageTool(baseline, "cli", "default")
        started = asyncio.Event()
        async def cancelled():
            with tool.capture(captured, channel="local_ws", chat_id="a"):
                with tool.bind_context("local_ws", "a"):
                    started.set()
                    await asyncio.Event().wait()
        task = asyncio.create_task(cancelled())
        await wait(started)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await tool.execute("still routed")
        self.assertEqual(baseline.await_args.args[0].chat_id, "default")
        captured.assert_not_awaited()

    async def test_spawn_and_cron_keep_origin_under_interleaving(self):
        with tempfile.TemporaryDirectory() as directory:
            cron = CronService(Path(directory) / "jobs.json")
            cron_tool = CronTool(cron)
            manager = SimpleNamespace(spawn=AsyncMock(return_value="queued"))
            spawn = SpawnTool(manager)
            ready = {key: asyncio.Event() for key in ("a", "b")}

            async def turn(key, other):
                with spawn.bind_context("local_ws", key, session_key=f"thread:{key}"):
                    with cron_tool.bind_context("local_ws", key):
                        ready[key].set()
                        await wait(ready[other])
                        await spawn.execute(f"task-{key}")
                        await cron_tool.execute("add", message=key, every_seconds=600)
            await asyncio.gather(turn("a", "b"), turn("b", "a"))
            origins = {call.kwargs["task"]: call.kwargs for call in manager.spawn.await_args_list}
            self.assertEqual(origins["task-a"]["session_key"], "thread:a")
            self.assertEqual(origins["task-b"]["origin_chat_id"], "b")
            self.assertEqual({(job.payload.message, job.payload.to) for job in cron.list_jobs()},
                             {("a", "a"), ("b", "b")})


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="navi-conversation-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.config = SimpleNamespace(data_dir=str(root), memory_dir=str(root / "memory"),
                                      layered_memory={"enabled": True, "semantic": False}, tracing={"enabled": True})
        self.tasks = []
        self.calls = []
        self.handler = None

        async def chat(**request):
            self.calls.append(request)
            if self.handler:
                return await self.handler(request)
            return LLMResponse("answer")
        self.provider = SimpleNamespace(chat_with_retry=chat, get_default_model=lambda: "fixture-model")
        self.stack_patch("config.get_config", return_value=self.config)
        self.stack_patch("db.init.get_config", return_value=self.config)
        self.stack_patch("api.chat_routes.get_config", return_value=self.config)
        self.stack_patch("agent.context.ContextBuilder.build_system_prompt", return_value="# Fixture")
        self.stack_patch("agent.loop.get_insights_engine", return_value=None)
        self.stack_patch("agent.loop.get_hint_tracker", return_value=None)
        self.stack_patch("agent.skill_dedup.get_skill_deduplicator", return_value=None)
        self.stack_patch("agent.loop.maybe_run_deep_analysis", new=AsyncMock())
        from db.init import init_db
        with redirect_stdout(io.StringIO()):
            init_db()
        self.agent = AgentLoop(MessageBus(), self.provider, root / "workspace",
                               runtime_config=self.config, max_iterations=4)
        self.finalize = AsyncMock()
        self.agent.layered_memory.finalize = self.finalize
        self.broadcaster = EventBroadcaster()
        self.stack_patch("channels.local_ws.get_broadcaster", return_value=self.broadcaster)
        self.stack_patch("channels.local_ws._STREAM_DELAY", new=0)
        self.channel = LocalWSChannel(self.agent.bus, self.agent)

    def stack_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.agent.close_mcp()

    def start(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def connect(self, chat="a"):
        socket = Socket()
        task = self.start(self.channel.handle(socket, chat))
        await wait(socket.accepted)
        return socket, task

    def messages(self, key="local_ws:a"):
        return self.agent.sessions.get_or_create(key).messages

    async def test_every_entry_point_serializes_same_session_before_saving(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(request):
            if not entered.is_set():
                entered.set()
                await wait(release)
            return LLMResponse("answer")
        self.handler = handler
        first = self.start(self.agent._process_message(inbound(content="first")))
        await wait(entered)
        second = self.start(self.agent.process_direct("second", session_key="local_ws:a", channel="local_ws", chat_id="a"))
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 1)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual([message["content"] for message in self.messages() if message["role"]=="user"], ["first", "second"])
        self.assertTrue(any(message.get("content")=="first" for message in self.calls[1]["messages"]))

    async def test_different_sessions_run_concurrently_and_do_not_share_sent_flag(self):
        entered = {key: asyncio.Event() for key in ("a", "b")}
        async def handler(request):
            key = "a" if "Chat ID: a" in request["messages"][-1]["content"] else "b"
            if request["messages"][-1]["role"] == "tool":
                return LLMResponse("done")
            entered[key].set()
            await wait(entered["b" if key=="a" else "a"])
            if key=="a":
                return LLMResponse(None, [ToolCallRequest("send-a", "message", {"content":"tool answer"})])
            return LLMResponse("plain answer")
        self.handler = handler
        a, b = await asyncio.gather(self.agent._process_message(inbound("a")), self.agent._process_message(inbound("b")))
        self.assertIsNone(a)
        self.assertEqual(b.content, "plain answer")
        outbound = self.agent.bus.outbound.get_nowait()
        while outbound.metadata.get("_progress"):
            outbound = self.agent.bus.outbound.get_nowait()
        self.assertEqual((outbound.chat_id, outbound.content), ("a", "tool answer"))
        with closing(sqlite3.connect(root_db := Path(self.config.data_dir) / "app.db")) as conn:
            rows = conn.execute("SELECT session_id,tool_name FROM tool_call_log").fetchall()
        self.assertEqual(rows, [("local_ws:a", "message")], str(root_db))
        self.assertIsNone(self.agent._current_session_key.get())
        self.assertFalse(self.agent.tools.get("message").sent_in_turn)

    async def test_system_result_uses_origin_lock_instead_of_system_queue_key(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def handler(request):
            if not entered.is_set():
                entered.set()
                await wait(release)
            return LLMResponse("answer")
        self.handler = handler
        first = self.start(self.agent._process_message(inbound()))
        await wait(entered)
        system = self.start(self.agent._dispatch(inbound("local_ws:a", "background result", "system")))
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 1)
        release.set()
        await asyncio.gather(first, system)
        self.assertEqual(len(self.messages()), 4)
        self.assertNotIn("system:local_ws:a", self.agent.sessions._cache)

    async def test_subagent_announcement_preserves_thread_session_override(self):
        message = inbound(content="thread question")
        message.session_key_override = "thread:one"
        await self.agent._process_message(message)
        await self.agent.subagents._announce_result(
            "fixture", "fixture", "task", "result",
            {"channel":"local_ws", "chat_id":"a", "session_key":"thread:one"}, "ok",
        )
        announcement = await self.agent.bus.consume_inbound()
        self.assertEqual(announcement.session_key_override, "thread:one")
        await self.agent._process_message(announcement)
        self.assertEqual(len(self.messages("thread:one")), 4)
        self.assertNotIn("local_ws:a", self.agent.sessions._cache)
        self.assertTrue(any(m.get("content")=="thread question" for m in self.calls[1]["messages"]))

    async def test_end_waits_for_turn_then_new_l0_survives_old_extraction(self):
        entered, release = asyncio.Event(), asyncio.Event()
        extracting, finish_extraction = asyncio.Event(), asyncio.Event()
        async def handler(request):
            if not entered.is_set():
                entered.set()
                await wait(release)
            return LLMResponse("answer")
        async def finalize(key, snapshot, provider):
            extracting.set()
            await wait(finish_extraction)
        self.handler = handler
        self.finalize.side_effect = finalize
        first = self.start(self.agent._process_message(inbound(content="old")))
        await wait(entered)
        ending = self.start(self.agent.end_session("local_ws:a"))
        await asyncio.sleep(0)
        self.assertFalse(extracting.is_set())
        release.set()
        await first
        await wait(extracting)
        await self.agent._process_message(inbound(content="new"))
        finish_extraction.set()
        self.assertTrue((await ending)["memory_saved"])
        self.assertEqual([m["content"] for m in self.messages() if m["role"]=="user"], ["new"])
        snapshot = self.finalize.await_args.args[1]
        self.assertEqual([m["content"] for m in snapshot if m["role"]=="user"], ["old"])

    async def test_snapshot_finalizations_preserve_end_order_without_blocking_chat(self):
        started, release = asyncio.Event(), asyncio.Event()
        results = []
        async def finalize(key, snapshot, provider):
            text = snapshot[0]["content"]
            if text=="old":
                started.set()
                await wait(release)
            results.append(text)
        self.finalize.side_effect = finalize
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "old")
        await self.agent.end_session("local_ws:a", background=True)
        await wait(started)
        await self.agent._process_message(inbound(content="new"))
        await self.agent.end_session("local_ws:a", background=True)
        await asyncio.sleep(0)
        self.assertEqual(self.finalize.await_count, 1)
        release.set()
        await self.agent.close_mcp()
        self.assertEqual(results, ["old", "new"])
        self.assertEqual(self.agent._pending_finalizations, {})

    async def test_failed_snapshot_does_not_block_next_finalization(self):
        self.finalize.side_effect = [RuntimeError("extraction unavailable"), None]
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "old")
        failed = await self.agent.end_session("local_ws:a")
        self.assertFalse(failed["memory_saved"])
        self.assertNotIn("local_ws:a", self.agent.sessions._cache)
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "new")
        succeeded = await self.agent.end_session("local_ws:a")
        self.assertTrue(succeeded["memory_saved"])
        self.assertEqual(self.finalize.await_count, 2)

    async def test_cancelled_end_request_keeps_detached_extraction_tracked(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def finalize(*args):
            started.set()
            await wait(release)
        self.finalize.side_effect = finalize
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "old")
        ending = self.start(self.agent.end_session("local_ws:a"))
        await wait(started)
        ending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await ending
        self.assertNotIn("local_ws:a", self.agent.sessions._cache)
        self.assertFalse(self.agent._pending_finalizations["local_ws:a"].cancelled())
        release.set()
        await self.agent.close_mcp()
        self.assertEqual(self.agent._pending_finalizations, {})

    async def test_background_extraction_has_complete_child_trace(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def finalize(*args):
            started.set()
            await wait(release)
            record("fixture_extracted")
        self.finalize.side_effect = finalize
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "old")
        await self.agent.end_session("local_ws:a", background=True)
        await wait(started)
        release.set()
        await self.agent.close_mcp()
        traces = [self.agent.trace_store.read(path.stem)
                  for path in self.agent.trace_store.directory.glob("*.jsonl")]
        self.assertEqual(len(traces), 2)
        for trace in traces:
            self.assertEqual(trace[-1]["event"], "run_finished")
        child = next(trace for trace in traces if trace[0]["kind"]=="memory_extract")
        parent = next(trace for trace in traces if trace[0]["kind"]=="memory_finalize")
        self.assertEqual(child[0]["parent_run_id"], parent[0]["run_id"])
        self.assertIn("fixture_extracted", [event["event"] for event in child])

    async def test_legacy_turn_is_saved_before_next_turn_without_background_resurrection(self):
        self.agent.layered_memory = None
        self.agent.sessions = SessionManager(Path(self.temp.name) / "legacy-workspace")
        self.agent.sessions.legacy_sessions_dir = Path(self.temp.name) / "legacy"
        self.agent.memory_consolidator.maybe_consolidate_by_tokens = AsyncMock()
        self.agent.memory_consolidator.on_session_end = AsyncMock()
        self.agent.memory_consolidator.archive_messages = AsyncMock()
        self.stack_patch("memory.fact_memory.get_fact_memory", return_value=None)
        await self.agent._process_message(inbound(content="first"))
        await self.agent._process_message(inbound(content="second"))
        self.assertTrue(any(message.get("content")=="first" for message in self.calls[1]["messages"]))
        await self.agent._process_message(inbound(content="/new"))
        await self.agent.close_mcp()
        self.assertEqual(self.messages(), [])

    async def test_new_command_does_not_deadlock_and_discards_previous_turn(self):
        await self.agent._process_message(inbound(content="old"))
        response = await asyncio.wait_for(self.agent._process_message(inbound(content="/new")), 3)
        self.assertEqual(response.content, "New session started.")
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.finalize.await_count, 1)

    async def test_cancelled_generation_releases_lock_and_route(self):
        entered = asyncio.Event()
        async def handler(request):
            entered.set()
            await asyncio.Event().wait()
        self.handler = handler
        task = self.start(self.agent._process_message(inbound()))
        await wait(entered)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.handler = None
        result = await asyncio.wait_for(self.agent._process_message(inbound(content="retry")), 3)
        self.assertEqual(result.content, "answer")
        self.assertIsNone(self.agent._current_session_key.get())
        self.assertEqual([m["content"] for m in self.messages() if m["role"]=="user"], ["retry"])

    async def test_closing_one_of_two_connections_keeps_shared_l0(self):
        first, first_task = await self.connect()
        second, second_task = await self.connect()
        self.agent.sessions.get_or_create("local_ws:a").add_message("user", "shared")
        await first.incoming.put(None)
        await first_task
        self.assertEqual(self.messages()[0]["content"], "shared")
        self.finalize.assert_not_awaited()
        self.assertEqual(self.channel._connections["a"], {second})
        await second.incoming.put(None)
        await second_task
        await self.agent.close_mcp()
        self.assertNotIn("local_ws:a", self.agent.sessions._cache)
        self.assertEqual(self.finalize.await_count, 1)

    async def test_reconnect_while_old_cleanup_waits_does_not_clear_new_connection(self):
        first, first_task = await self.connect()
        async with self.agent._get_session_lock("local_ws:a"):
            await first.incoming.put(None)
            # Observe the old socket unregistering while it waits for the lock.
            for _ in range(30):
                if not self.channel._connections.get("a"):
                    break
                await asyncio.sleep(0)
            self.assertNotIn("a", self.channel._connections)
            second, second_task = await self.connect()
            self.agent.sessions.get_or_create("local_ws:a").add_message("user", "keep")
        await first_task
        self.assertEqual(self.messages()[0]["content"], "keep")
        self.finalize.assert_not_awaited()
        await second.incoming.put(None)
        await second_task

    async def test_real_channel_capture_separates_parallel_tool_replies(self):
        ready = {key: asyncio.Event() for key in ("a", "b")}
        async def handler(request):
            if any(message["role"]=="tool" for message in request["messages"]):
                return LLMResponse("done")
            key = "a" if "Chat ID: a" in request["messages"][-1]["content"] else "b"
            ready[key].set()
            await wait(ready["b" if key=="a" else "a"])
            return LLMResponse(None, [ToolCallRequest(f"send-{key}", "message", {"content":f"answer-{key}"})])
        self.handler = handler
        a, at = await self.connect("a")
        b, bt = await self.connect("b")
        await a.incoming.put({"content":"hello-a", "tts":False})
        await b.incoming.put({"content":"hello-b", "tts":False})
        await asyncio.gather(wait(a.replied), wait(b.replied))
        for key, socket in (("a", a), ("b", b)):
            # Broadcast copies are shared by design; the originating stream must
            # contain only its own captured response.
            text = "".join(event["delta"] for event in socket.sent if event["type"]=="stream")
            self.assertEqual(text, f"answer-{key}")
        with closing(sqlite3.connect(Path(self.config.data_dir) / "app.db")) as conn:
            rows = conn.execute("SELECT session_id,content FROM chat_messages WHERE role='assistant' ORDER BY session_id").fetchall()
        self.assertEqual(rows, [("a", "answer-a"), ("b", "answer-b")])
        self.assertEqual(self.agent.bus.outbound_size, 0)
        await a.incoming.put(None)
        await b.incoming.put(None)
        await asyncio.gather(at, bt)

    async def test_connection_close_cancels_its_tts_work(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def synthesize(text):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        manager = SimpleNamespace(enabled=True, synthesize_to_base64=synthesize)
        self.stack_patch("tts.manager.get_tts_manager", return_value=manager)
        socket, task = await self.connect()
        await socket.incoming.put({"content":"hello"})
        await wait(started)
        await socket.incoming.put(None)
        await task
        self.assertTrue(cancelled.is_set())
        self.assertFalse(any(event["type"]=="tts_audio" for event in socket.sent))

    async def test_completed_session_locks_are_released(self):
        for index in range(30):
            async with self.agent._get_session_lock(str(index)):
                pass
        gc.collect()
        self.assertEqual(len(self.agent._session_locks), 0)

    async def test_slow_statistics_do_not_block_chat_or_overwrite_newer_counts(self):
        from agent.insights_engine import upsert_agent_session
        entered, release = asyncio.Event(), ThreadEvent()
        loop = asyncio.get_running_loop()
        counts = []
        def slow_write(*args, **kwargs):
            if kwargs["message_count"]==2:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(10):
                    raise TimeoutError("fixture write was not released")
            upsert_agent_session(*args, **kwargs)
            counts.append(kwargs["message_count"])
        self.stack_patch("agent.loop.upsert_agent_session", new=slow_write)
        await self.agent._process_message(inbound(content="first"))
        await wait(entered)
        try:
            second = await asyncio.wait_for(self.agent._process_message(inbound(content="second")), 3)
            self.assertEqual(second.content, "answer")
            self.assertEqual(counts, [])
        finally:
            release.set()
        await self.agent.close_mcp()
        self.assertEqual(counts, [2, 4])
        with closing(sqlite3.connect(Path(self.config.data_dir) / "app.db")) as conn:
            count = conn.execute("SELECT message_count FROM agent_sessions WHERE id='local_ws:a'").fetchone()[0]
        self.assertEqual(count, 4)

    async def test_statistics_connections_close_on_success_and_schema_errors(self):
        from agent.insights_engine import (InsightsEngine, get_skill_usage_stats, maybe_run_deep_analysis,
                                           record_skill_use, record_tool_call, upsert_agent_session)
        real_connect = sqlite3.connect
        connections = []

        class TrackedConnection(sqlite3.Connection):
            closed = False
            def close(self):
                self.closed = True
                return super().close()

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs, factory=TrackedConnection)
            connections.append(conn)
            return conn

        with patch("agent.insights_engine.sqlite3.connect", side_effect=connect):
            path = str(Path(self.config.data_dir) / "app.db")
            upsert_agent_session(path, "local_ws:a", message_count=2)
            record_tool_call(path, "local_ws:a", "message")
            record_skill_use(path, "fixture", session_id="local_ws:a")
            self.assertEqual(get_skill_usage_stats(path)["fixture"]["count"], 1)
            InsightsEngine(path).generate()
            llm = AsyncMock()
            await maybe_run_deep_analysis(path, llm)
            llm.assert_not_awaited()
            missing = str(Path(self.config.data_dir) / "missing-schema.db")
            upsert_agent_session(missing, "bad")
            record_tool_call(missing, "bad", "message")
            record_skill_use(missing, "fixture")
            self.assertEqual(get_skill_usage_stats(missing), {})
        self.assertGreaterEqual(len(connections), 10)
        self.assertTrue(all(conn.closed for conn in connections))


class RetiredSessionTests(unittest.TestCase):
    def test_late_save_cannot_reattach_ended_l0_or_overwrite_new_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            sessions = SessionManager(Path(directory), persistent=False)
            old = sessions.get_or_create("local_ws:a")
            old.add_message("user", "old")
            snapshot = sessions.end("local_ws:a")
            fresh = sessions.get_or_create("local_ws:a")
            fresh.add_message("user", "new")
            sessions.save(old)
            self.assertIs(sessions.get_or_create("local_ws:a"), fresh)
            self.assertEqual(snapshot[0]["content"], "old")
            self.assertEqual(old.messages, [])

    def test_invalidated_legacy_session_cannot_be_saved_by_old_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            sessions = SessionManager(Path(directory), persistent=True)
            sessions.legacy_sessions_dir = Path(directory) / "legacy"
            old = sessions.get_or_create("local_ws:a")
            old.add_message("user", "must not return")
            sessions.invalidate("local_ws:a")
            sessions.save(old)
            self.assertFalse(sessions._get_session_path("local_ws:a").exists())
            self.assertEqual(sessions.get_or_create("local_ws:a").messages, [])


if __name__ == "__main__":
    unittest.main()
