"""gpt-realtime audio transport with an explicit slow-model tool handoff.

Browser protocol: PCM16 mono 24 kHz base64 audio.append, audio.commit,
interrupt, session.end. Model events retain their OpenAI event names.
No transcription → text model → TTS chain is inserted into the fast lane.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid

from observability.trace import record

DEEP_TOOL = {
    "type": "function", "name": "think_deeply",
    "description": ("Delegate requests that need multi-step reasoning, memory lookup or tools to the slow text agent. "
                    "Supply the complete user request and necessary conversation context. "
                    "Use the returned result to answer naturally in audio."),
    "parameters": {"type": "object", "properties": {"request": {"type": "string"}},
                   "required": ["request"], "additionalProperties": False},
}


def parse_deep_request(arguments: str) -> str:
    data = json.loads(arguments)
    request = data.get("request") if isinstance(data, dict) else None
    if not isinstance(request, str) or not request.strip() or len(request) > 16000:
        raise ValueError("think_deeply requires a non-empty request of at most 16000 characters")
    return request.strip()


class RealtimeVoiceSession:
    def __init__(self, agent, config: dict):
        self.agent = agent
        self.config = config
        self.pending: dict[str, asyncio.Task] = {}
        self.transcript: list[dict] = []
        self._send_lock = asyncio.Lock()
        self._epoch = 0
        self._response_done = asyncio.Event()
        self._response_done.set()

    async def handle(self, websocket, chat_id: str) -> None:
        from openai import AsyncOpenAI
        from fastapi import WebSocketDisconnect

        api_key = os.getenv(self.config.get("api_key_env", "OPENAI_REALTIME_API_KEY"), "")
        if not self.config.get("enabled") or not api_key:
            await websocket.close(code=1008, reason="Realtime voice is disabled or its API key is missing")
            return
        await websocket.accept()
        # One connection is one L0 voice conversation, even when the UI reuses chat_id.
        key = f"voice:{chat_id}:{uuid.uuid4().hex}"
        with self.agent.trace_store.run("voice", chat_id=chat_id, session_key=key):
            try:
                async with AsyncOpenAI(api_key=api_key, base_url=self.config.get("base_url")) as client:
                    async with client.realtime.connect(model=self.config.get("model", "gpt-realtime")) as connection:
                        self.connection = connection
                        self.websocket = websocket
                        instructions = (
                            "You are NAVI, a personal desktop companion. Speak naturally and briefly in Chinese. "
                            "For complex reasoning or actions, use think_deeply and wait for its actual result. "
                            "Do not claim tools succeeded before their results arrive."
                        )
                        if self.agent.layered_memory:
                            instructions += "\n" + self.agent.layered_memory.context_catalog()
                        session = {
                            "type": "realtime", "instructions": instructions,
                            "output_modalities": ["audio"], "tools": [DEEP_TOOL], "tool_choice": "auto",
                            "audio": {
                                "input": {"format": {"type": "audio/pcm", "rate": 24000},
                                          "transcription": {"model": "gpt-4o-mini-transcribe"},
                                          "turn_detection": None},
                                "output": {"format": {"type": "audio/pcm", "rate": 24000},
                                           "voice": self.config.get("voice", "marin")},
                            },
                        }
                        record("model_request", model=self.config.get("model", "gpt-realtime"), session=session)
                        await connection.session.update(session=session)
                        await websocket.send_json({"type": "voice.ready", "sample_rate": 24000})
                        pumps = [asyncio.create_task(self._browser_events()), asyncio.create_task(self._model_events(key))]
                        try:
                            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                task.result()
                        finally:
                            for task in pumps:
                                task.cancel()
                            await asyncio.gather(*pumps, return_exceptions=True)
                            await self._cancel_slow()
            except WebSocketDisconnect:
                record("voice_disconnected")
            finally:
                # Fast-lane transcripts also participate in session distillation.
                # Agent L0 is detached first; remote MemoryCore retention is service-managed.
                slow_messages = self.agent.sessions.end(key)
                snapshot = self.transcript or slow_messages
                record("l0_cleared", session_key=key, message_count=len(snapshot))
                if self.agent.layered_memory and snapshot:
                    try:
                        await self.agent.layered_memory.finalize(key, snapshot, self.agent.provider)
                    except Exception as exc:
                        record("memory_finalize_failed", error=str(exc))
                self.transcript.clear()

    async def _browser_events(self) -> None:
        while True:
            event = await self.websocket.receive_json()
            kind = event.get("type")
            if kind == "audio.append":
                audio = event.get("audio", "")
                if not isinstance(audio, str) or len(audio) > 1400000:
                    raise ValueError("Audio chunk exceeds the PCM frame limit")
                pcm = base64.b64decode(audio, validate=True)
                if not pcm or len(pcm) % 2:
                    raise ValueError("Expected non-empty PCM16 mono data")
                await self.connection.input_audio_buffer.append(audio=audio)
                # Binary audio stays out of JSONL; transcript and model outputs are recorded.
                record("audio_input", byte_count=len(pcm))
            elif kind == "audio.commit":
                await self.connection.input_audio_buffer.commit()
                await self.connection.response.create()
            elif kind == "interrupt":
                await self._cancel_slow()
                await self.connection.response.cancel()
                await self.connection.input_audio_buffer.clear()
                await self.websocket.send_json({"type": "voice.interrupted"})
            elif kind == "session.end":
                return
            else:
                await self.websocket.send_json({"type": "voice.error", "message": f"Unknown voice event: {kind}"})

    async def _model_events(self, session_key: str) -> None:
        async for event in self.connection:
            payload = event.model_dump(mode="json", exclude_none=True)
            kind = payload.get("type", "")
            if kind == "response.created":
                self._response_done.clear()
            elif kind == "response.done":
                self._response_done.set()
            if kind == "response.function_call_arguments.done" and payload.get("name") == "think_deeply":
                call_id = payload["call_id"]
                if call_id not in self.pending:
                    task = asyncio.create_task(self._slow_handoff(payload, session_key, self._epoch))
                    self.pending[call_id] = task
                    task.add_done_callback(lambda _, key=call_id: self.pending.pop(key, None))
            elif kind == "conversation.item.input_audio_transcription.completed":
                self.transcript.append({"role": "user", "content": payload.get("transcript", "")})
                record("voice_transcript", role="user", content=payload.get("transcript", ""))
            elif kind == "response.output_audio_transcript.done":
                self.transcript.append({"role": "assistant", "content": payload.get("transcript", "")})
                record("voice_transcript", role="assistant", content=payload.get("transcript", ""))
            elif kind == "response.done":
                record("model_response", model=self.config.get("model", "gpt-realtime"), response=payload.get("response"))
            if kind in {"response.output_audio.delta", "response.output_audio_transcript.delta",
                        "conversation.item.input_audio_transcription.completed", "response.done", "error"}:
                await self.websocket.send_json(payload)

    async def _cancel_slow(self) -> None:
        self._epoch += 1
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()

    async def _slow_handoff(self, event: dict, session_key: str, epoch: int) -> None:
        call_id = event["call_id"]
        record("tool_call", name="think_deeply", call_id=call_id, arguments=event.get("arguments"))
        cancelled = False
        try:
            request = parse_deep_request(event.get("arguments", "{}"))
            await self.websocket.send_json({"type": "voice.slow_started", "call_id": call_id})
            result = await asyncio.wait_for(
                self.agent.process_direct(request, session_key=session_key, channel="voice", chat_id=session_key,
                                          model_override=self.config.get("slow_model") or None),
                timeout=float(self.config.get("slow_timeout_sec", 90)),
            )
            output = {"status": "completed", "result": result}
        except asyncio.CancelledError:
            cancelled = True
            output = {"status": "cancelled"}
        except asyncio.TimeoutError:
            output = {"status": "timeout", "message": "Slow reasoning exceeded the time budget"}
        except Exception as exc:
            output = {"status": "error", "message": str(exc)}
        record("tool_result", name="think_deeply", call_id=call_id, output=output,
               success=output["status"] == "completed")
        try:
            async with self._send_lock:
                await self.connection.conversation.item.create(item={
                    "type": "function_call_output", "call_id": call_id,
                    "output": json.dumps(output, ensure_ascii=False),
                })
                if not cancelled and epoch == self._epoch:
                    # Tool arguments may arrive before the fast response is marked
                    # done. Avoid creating two simultaneous Realtime responses.
                    await asyncio.wait_for(self._response_done.wait(), timeout=30)
                    if epoch == self._epoch:
                        await self.connection.response.create()
                        await self.websocket.send_json({"type": "voice.slow_finished", "call_id": call_id,
                                                        "status": output["status"]})
        except Exception as exc:
            record("voice_delivery_failed", call_id=call_id, error=str(exc))
