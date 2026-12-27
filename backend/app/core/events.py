from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

logger = logging.getLogger(__name__)

_TERMINAL_STAGES = ("completed", "degraded", "failed", "done", "error")
_MAX_STAGES = 256
_REPLAY_CAPACITY = 128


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

    Memory-bounded by per-subscriber queue size and replay ring buffer so slow/disconnected
    clients never leak RAM while reconnects seamlessly catch up via Last-Event-ID.
    """

    def __init__(self, max_queue_size: int = 64, max_subscribers: int = 64) -> None:
        self.max_subscribers = max_subscribers
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[tuple[str, str, bool]]] = set()
        self._stages: dict[str, PipelineStageState] = {}
        self._replay: deque[tuple[int, str, str | None, str]] = deque(maxlen=_REPLAY_CAPACITY)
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
        if stage in _TERMINAL_STAGES:
            self._stages.pop(item_id, None)
        else:
            self._stages.pop(item_id, None)
            self._stages[item_id] = PipelineStageState(item_id=item_id, stage=stage, detail=detail)
            while len(self._stages) > _MAX_STAGES:
                self._stages.pop(next(iter(self._stages)), None)
        self.publish(
            "item_stage",
            {"item_id": item_id, "stage": stage, "detail": detail},
        )

    @staticmethod
    def _enqueue_bounded(q: asyncio.Queue[tuple[str, str, bool]], item: tuple[str, str, bool]) -> None:
        if not q.full():
            q.put_nowait(item)
            return
        queued: list[tuple[str, str, bool]] = []
        while True:
            try:
                queued.append(q.get_nowait())
            except asyncio.QueueEmpty:
                break
        # Preferentially evict the oldest intermediate item_stage frame instead of
        # critical terminal/update events (item_completed, item_created, app_update_available).
        drop_idx = next((idx for idx, (_, _, intermediate) in enumerate(queued) if intermediate), None)
        if drop_idx is not None:
            del queued[drop_idx]
            queued.append(item)
        elif not item[2]:
            if queued:
                del queued[0]
            queued.append(item)
        for entry in queued:
            q.put_nowait(entry)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        self._seq += 1
        seq = self._seq
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        frame = f"id: {seq}\nevent: {event}\ndata: {payload}\n\n"
        item_id = str(data.get("item_id") or "") or None if event == "item_stage" else None
        self._replay.append((seq, event, item_id, frame))

        intermediate = event == "item_stage" and data.get("stage") not in _TERMINAL_STAGES
        item = (event, frame, intermediate)
        dead: list[asyncio.Queue[tuple[str, str, bool]]] = []
        for q in list(self._subscribers):
            try:
                self._enqueue_bounded(q, item)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def _collect_replay_frames(self, last_event_id: str | None) -> list[str]:
        if last_event_id is None:
            return []
        try:
            last_id = int(str(last_event_id).strip())
        except (ValueError, TypeError):
            return []
        if last_id < 0:
            return []
        missed = [entry for entry in self._replay if entry[0] > last_id]
        if not missed:
            return []
        latest_stage_seq: dict[str, int] = {}
        for seq, ev, iid, _ in missed:
            if ev == "item_stage" and iid:
                latest_stage_seq[iid] = seq
        frames: list[str] = []
        for seq, ev, iid, frame in missed:
            if ev == "item_stage" and iid and latest_stage_seq.get(iid) != seq:
                continue
            frames.append(frame)
        return frames

    async def subscribe(
        self,
        heartbeat_sec: float = 20.0,
        *,
        latest_apk_code: int = 0,
        last_event_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Yield SSE-formatted event frames with optional Last-Event-ID replay and keep-alive comments."""
        if self.subscriber_count >= self.max_subscribers:
            raise SubscriberLimitError
        q: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        try:
            replay_frames = self._collect_replay_frames(last_event_id)
            # Initial handshake frame carrying any currently active pipeline jobs
            hello = json.dumps(
                {"connected": True, "active_stages": self.get_active_stages(), "latest_apk_code": latest_apk_code},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            yield f"event: hello\ndata: {hello}\n\n"
            for frame in replay_frames:
                yield frame
            while True:
                try:
                    _, frame, _ = await asyncio.wait_for(q.get(), timeout=heartbeat_sec)
                    yield frame
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            self._subscribers.discard(q)
