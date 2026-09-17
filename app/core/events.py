import asyncio
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

QUEUE_SIZE = 100


class EventBroker:
    """Fan-out of guild scoped panel events to connected SSE clients.

    The frontend's panel stream connects to `/sse/{guildId}` and reacts to
    `{"action": ..., "data": ...}` frames by re-fetching the affected section,
    so payloads stay small on purpose.
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

    def subscribe(self, guild_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers.setdefault(guild_id, set()).add(queue)
        return queue

    def unsubscribe(self, guild_id: str, queue: asyncio.Queue) -> None:
        listeners = self._subscribers.get(guild_id)
        if not listeners:
            return
        listeners.discard(queue)
        if not listeners:
            self._subscribers.pop(guild_id, None)

    def listeners(self, guild_id: str) -> int:
        return len(self._subscribers.get(guild_id, ()))

    def publish(self, guild_id: str, action: str, data: Any = None) -> None:
        listeners = self._subscribers.get(str(guild_id))
        if not listeners:
            return

        frame = json.dumps({"action": action, "data": data})
        for queue in list(listeners):
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                logger.warning("panel stream queue for guild %s is full, dropping frame", guild_id)


broker = EventBroker()
