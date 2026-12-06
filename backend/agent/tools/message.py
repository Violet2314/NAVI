"""Message tool for sending messages to users."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

from agent.tools.routing import RoutedTool
from bus.events import OutboundMessage


class MessageTool(RoutedTool):
    """Tool to send messages to users on chat channels."""

    def __init__(
        self,
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
        default_channel: str = "",
        default_chat_id: str = "",
        default_message_id: str | None = None,
    ):
        super().__init__(default_channel, default_chat_id, default_message_id)
        self._send_callback = send_callback
        self._capture = ContextVar("message_capture", default=None)
        self._sent = ContextVar("message_sent_in_turn", default=False)

    @contextmanager
    def capture(self, callback: Callable[[OutboundMessage], Awaitable[None]],
                *, channel: str, chat_id: str):
        """Capture this destination in this task; other destinations use the normal sender."""
        token = self._capture.set((channel, chat_id, callback))
        try:
            yield
        finally:
            self._capture.reset(token)

    @contextmanager
    def bind_context(self, *args, **kwargs):
        token = self._sent.set(False)
        try:
            with super().bind_context(*args, **kwargs):
                yield
        finally:
            self._sent.reset(token)

    @property
    def sent_in_turn(self) -> bool:
        return self._sent.get()

    def set_send_callback(self, callback: Callable[[OutboundMessage], Awaitable[None]]) -> None:
        """Set the callback for sending messages."""
        self._send_callback = callback

    def start_turn(self) -> None:
        """Reset per-turn send tracking."""
        self._sent.set(False)

    @property
    def name(self) -> str:
        return "message"

    @property
    def description(self) -> str:
        return "Send a message to the user. Use this when you want to communicate something."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The message content to send"
                },
                "channel": {
                    "type": "string",
                    "description": "Optional: target channel (telegram, discord, etc.)"
                },
                "chat_id": {
                    "type": "string",
                    "description": "Optional: target chat/user ID"
                },
                "media": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional: list of file paths to attach (images, audio, documents)"
                }
            },
            "required": ["content"]
        }

    async def execute(
        self,
        content: str,
        channel: str | None = None,
        chat_id: str | None = None,
        message_id: str | None = None,
        media: list[str] | None = None,
        **kwargs: Any
    ) -> str:
        route = self._route.get()
        channel = channel or route.channel
        chat_id = chat_id or route.chat_id
        message_id = message_id or route.message_id

        if not channel or not chat_id:
            return "Error: No target channel/chat specified"

        callback = self._send_callback
        capture = self._capture.get()
        if capture and (channel, chat_id) == capture[:2]:
            callback = capture[2]
        if not callback:
            return "Error: Message sending not configured"

        msg = OutboundMessage(
            channel=channel,
            chat_id=chat_id,
            content=content,
            media=media or [],
            metadata={
                "message_id": message_id,
            },
        )

        try:
            await callback(msg)
            if (channel, chat_id) == (route.channel, route.chat_id):
                self._sent.set(True)
            media_info = f" with {len(media)} attachments" if media else ""
            return f"Message sent to {channel}:{chat_id}{media_info}"
        except Exception as e:
            return f"Error sending message: {str(e)}"
