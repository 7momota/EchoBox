from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

logger = logging.getLogger(__name__)


@dataclass
class PipelineStageState:
    item_id: str
    stage: str  # queued | parsing | summarizing | auditing | completed | degraded | failed
    detail: str = ""
    updated_at: float = field(default_factory=time.time)


class SubscriberLimitError(RuntimeError):
    pass


class EventBus:
    """Lightweight in-process pub/sub bus for real-time SSE streaming & pipeline telemetry.

    Memory-bounded by per-subscriber queue size so slow/disconnected clients never leak RAM.
    """

    def __init__(self, max_queue_size: int = 64, max_subscribers: int = 64) -> None:
        self.max_subscribers = max_subscribers
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._stages: dict[str, PipelineStageState] = {}
        self._seq: int = 0
        self.latest_apk_code = 0

    def notify_app_update(self, version_code: int, version_name: str) -> None:
        if version_code == self.latest_apk_code:
            return
        self.latest_apk_code = version_code
        self.publish("app_update_available", {"version_code": version_code, "version_name": version_name})

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def get_active_stages(self) -> list[dict[str, Any]]:
        """Return currently in-flight item pipeline stages (auto-pruning entries older than 10 min)."""
        cutoff = time.time() - 600.0
        stale = [iid for iid, st in self._stages.items() if st.updated_at < cutoff]
        for iid in stale:
            self._stages.pop(iid, None)
        return [
            {"item_id": st.item_id, "stage": st.stage, "detail": st.detail}
            for st in self._stages.values()
        ]

    def set_stage(self, item_id: str, stage: str, detail: str = "") -> None:
        if stage in ("completed", "degraded", "failed"):
            self._stages.pop(item_id, None)
        else:
            self._stages[item_id] = PipelineStageState(item_id=item_id, stage=stage, detail=detail)
        self.publish(
            "item_stage",
            {"item_id": item_id, "stage": stage, "detail": detail},
        )

    def publish(self, event: str, data: dict[str, Any]) -> None:
        self._seq += 1
        envelope = {
            "id": self._seq,
            "event": event,
            "ts": int(time.time() * 1000),
            "data": data,
        }
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(envelope)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    async def subscribe(self, heartbeat_sec: float = 20.0, *, latest_apk_code: int = 0) -> AsyncIterator[str]:
        """Yield SSE-formatted event frames with periodic keep-alive comments."""
        if self.subscriber_count >= self.max_subscribers:
            raise SubscriberLimitError
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        try:
            # Initial handshake frame carrying any currently active pipeline jobs
            hello = json.dumps(
                {"connected": True, "active_stages": self.get_active_stages(), "latest_apk_code": latest_apk_code},
                ensure_ascii=False,
            )
            yield f"event: hello\ndata: {hello}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=heartbeat_sec)
                    payload = json.dumps(msg["data"], ensure_ascii=False)
                    yield f"id: {msg['id']}\nevent: {msg['event']}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            self._subscribers.discard(q)
