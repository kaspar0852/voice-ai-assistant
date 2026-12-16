from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from typing import Any, Protocol

LIVE_URL = "wss://api.openai.com/v1/live/sessions"
START_TIMEOUT_SECONDS = 10.0


class LiveUnavailable(RuntimeError):
    pass


class LiveConnection(Protocol):
    async def send(self, event: dict[str, Any]) -> None: ...
    def events(self) -> AsyncIterator[dict[str, Any]]: ...
    async def close(self) -> None: ...


class WebSocketLiveConnection:
    def __init__(self, socket: Any) -> None:
        self._socket = socket

    async def send(self, event: dict[str, Any]) -> None:
        await self._socket.send(json.dumps(event))

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        async for raw in self._socket:
            yield json.loads(raw)

    async def close(self) -> None:
        await self._socket.close()


async def connect_live(api_key: str) -> LiveConnection:
    import websockets

    try:
        socket = await websockets.connect(
            LIVE_URL, additional_headers={"Authorization": f"Bearer {api_key}"}, open_timeout=START_TIMEOUT_SECONDS
        )
    except Exception as exc:
        raise LiveUnavailable(f"Could not reach GPT-Live ({type(exc).__name__}).") from exc
    return WebSocketLiveConnection(socket)


def build_session_config(
    *,
    model: str,
    instructions: str,
    voice: str | dict[str, str],
    delegate_model: str,
    backend_instructions: str,
    tools: list[dict[str, Any]],
    webrtc: bool = False,
) -> dict[str, Any]:
    audio: dict[str, Any] = {"output": {"voice": voice}}
    if not webrtc:
        audio["format"] = {"type": "audio/pcm", "rate": 24000}
    return {
        "model": model,
        "instructions": instructions,
        "audio": audio,
        "delegation": {
            "type": "responses",
            "responses": {
                "model": delegate_model,
                "instructions": backend_instructions,
                "tools": tools,
                "tool_choice": "auto",
                "parallel_tool_calls": False,
            },
        },
    }


def build_session_start(**kwargs: Any) -> dict[str, Any]:
    return {"type": "session.start", "session": build_session_config(**kwargs)}


async def connect_live_sideband(api_key: str, session_id: str) -> LiveConnection:
    import websockets

    try:
        socket = await websockets.connect(
            f"{LIVE_URL}/{session_id}/attach",
            additional_headers={"Authorization": f"Bearer {api_key}"},
            open_timeout=START_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        raise LiveUnavailable(f"Could not attach to the live session ({type(exc).__name__}).") from exc
    return WebSocketLiveConnection(socket)


async def open_live_session(
    connector: Any, api_key: str, start_event: dict[str, Any]
) -> tuple[LiveConnection, dict[str, Any]]:
    connection = await connector(api_key)
    try:
        await connection.send(start_event)
        events = connection.events()
        first = await asyncio.wait_for(events.__anext__(), timeout=START_TIMEOUT_SECONDS)
    except Exception as exc:
        await connection.close()
        raise LiveUnavailable(f"GPT-Live did not start ({type(exc).__name__}).") from exc
    if first.get("type") != "session.started":
        await connection.close()
        code = (first.get("error") or {}).get("code") or first.get("type")
        raise LiveUnavailable(f"GPT-Live refused the session ({code}).")
    return connection, first
