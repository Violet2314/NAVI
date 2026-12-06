"""Deliver one identifiable proactive message to desktop and, if available, WeChat."""
from __future__ import annotations

import asyncio
import logging
import uuid

from proactive.constants import PROACTIVE_SESSION_KEY, PROACTIVE_DB_SESSION_ID

logger = logging.getLogger(__name__)


class Dispatcher:
    def __init__(self, ws_channel, session_manager, db_path: str = "", experience=None):
        self.ws_channel = ws_channel
        self.session_manager = session_manager
        self.db_path = db_path
        self.experience = experience
        self._background = set()

    async def dispatch(self, message, trigger, strategy, emotion=None, *, can_deliver=None) -> str | None:
        # Last synchronous policy check immediately before the first visible side effect.
        # User feedback / a quiet request may have arrived while the model was thinking.
        if can_deliver and not can_deliver():
            return None
        event_id = f"proactive_{uuid.uuid4().hex[:12]}"
        self.experience.register_proactive_event(event_id, trigger.type, strategy, message)
        try:
            from api.chat_routes import save_message, ensure_session
            ensure_session(PROACTIVE_DB_SESSION_ID, title="主动对话")
            message_id = save_message(PROACTIVE_DB_SESSION_ID, "assistant", message)
            # This is an available desktop delivery. A UI read receipt is still required
            # before non-response can be interpreted as ignore. It also supports reloads.
            self.experience.delivered(event_id, 'local_ws', PROACTIVE_DB_SESSION_ID, message_id=message_id)
            self._write_session(message, trigger, strategy, event_id)
        except Exception:
            self.experience.cancel(event_id, 'persist_failed')
            raise
        from bus.broadcaster import get_broadcaster
        payload = {"type": "reply", "content": message, "emotion": emotion,
                   "chat_id": PROACTIVE_DB_SESSION_ID, "proactive": True,
                   "event_id": event_id, "message_id": message_id,
                   "trigger_type": trigger.type, "strategy": strategy,
                   "proactive_feedback": {"event_id": event_id, "status": "pending"}}
        await get_broadcaster().broadcast(payload, can_deliver=can_deliver)
        # Await delivery before returning: exceptions cannot produce a false WeChat receipt,
        # and there are no detached pushes that can outlive a later quiet request.
        if not can_deliver or can_deliver():
            await self._push_wechat(message, event_id, can_deliver)
        if not can_deliver or can_deliver():
            task = asyncio.create_task(self._do_tts(message, event_id, can_deliver))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        return event_id

    def _write_session(self, message, trigger, strategy, event_id):
        if self.session_manager:
            session = self.session_manager.get_or_create(PROACTIVE_SESSION_KEY)
            session.add_message('assistant', message, proactive=True, event_id=event_id,
                                trigger_type=trigger.type, strategy=strategy)
            self.session_manager.save(session)

    async def _push_wechat(self, message, event_id, can_deliver):
        from channels.wechat import WeChatChannel, WECHAT_DB_SESSION_ID
        wechat = WeChatChannel.get_instance()
        if not wechat or not wechat.is_online or not wechat.last_user_id:
            return
        recipient = wechat.last_user_id  # Freeze the recipient rather than reading 'last' again after await.
        try:
            for segment in (s.strip() for s in message.split('[SPLIT]') if s.strip()):
                if can_deliver and not can_deliver():
                    return
                await wechat.send_text(recipient, segment)
        except Exception as exc:
            logger.warning('Proactive WeChat send failed for %s: %s', event_id, exc)
            return
        self.experience.delivered(event_id, 'wechat', WECHAT_DB_SESSION_ID, recipient)
        # A successful send is not a read: WeChat has no reliable read receipt here.
        # A clearly classified reply can supply the acknowledgement later.
        try:
            from api.chat_routes import ensure_session, save_message
            ensure_session(WECHAT_DB_SESSION_ID, title='微信对话')
            save_message(WECHAT_DB_SESSION_ID, 'assistant', f'[主动对话] {message}')
            from bus.broadcaster import get_broadcaster
            await get_broadcaster().broadcast({'type': 'wechat_message', 'role': 'assistant',
                'content': f'[主动对话] {message}', 'chat_id': WECHAT_DB_SESSION_ID})
        except Exception as exc:
            logger.warning('WeChat mirror failed for %s: %s', event_id, exc)

    async def _do_tts(self, message, event_id, can_deliver):
        try:
            from tts.manager import get_tts_manager
            from channels.local_ws import _strip_markdown
            manager = get_tts_manager()
            if not manager.enabled or (can_deliver and not can_deliver()):
                return
            audio = await manager.synthesize_to_base64(_strip_markdown(message))
            if can_deliver and not can_deliver():
                return
            from bus.broadcaster import get_broadcaster
            await get_broadcaster().broadcast({'type': 'tts_audio', 'audio': audio,
                'format': 'mp3', 'chat_id': PROACTIVE_DB_SESSION_ID, 'event_id': event_id}, can_deliver=can_deliver)
        except Exception as exc:
            logger.warning('Proactive audio failed for %s: %s', event_id, exc)

    async def close(self):
        tasks = list(self._background)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background.clear()
