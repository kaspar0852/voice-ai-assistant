from __future__ import annotations

import asyncio
import queue
import time
from typing import Any, Callable

from app.services.live_client import LiveUnavailable


class FakeLive:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.closed = False

    def push(self, event: dict[str, Any]) -> None:
        self._inbox.put(event)

    async def send(self, event: dict[str, Any]) -> None:
        self.sent.append(event)

    async def events(self):
        yield {"type": "session.started", "session": {"id": "sess_1"}}
        while True:
            event = await asyncio.to_thread(self._inbox.get)
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self.closed = True
        self._inbox.put(None)

    def wait_for(self, predicate: Callable[[dict[str, Any]], bool], timeout: float = 4.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            for event in list(self.sent):
                if predicate(event):
                    return event
            time.sleep(0.02)
        raise AssertionError(f"Expected event never sent. Sent types: {[e.get('type') for e in self.sent]}")


class FakeConnector:
    def __init__(self, live: FakeLive | None = None, fail: bool = False) -> None:
        self.live = live or FakeLive()
        self.fail = fail
        self.calls = 0

    async def __call__(self, api_key: str) -> FakeLive:
        self.calls += 1
        if self.fail:
            raise LiveUnavailable("down")
        return self.live


def function_call_event(name: str, arguments: str, call_id: str = "call_1", delegation_id: str = "dlg_1") -> dict[str, Any]:
    return {
        "type": "response.event",
        "delegation_id": delegation_id,
        "event": {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": call_id, "name": name, "arguments": arguments}},
    }
