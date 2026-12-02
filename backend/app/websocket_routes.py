import asyncio
from typing import Literal

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from pymongo.errors import PyMongoError

from .connections import ParticipantConnection
from .models import ReconnectRequest
from .sessions import InvalidParticipantToken

router = APIRouter()


class Authenticate(ReconnectRequest):
    type: Literal["authenticate"]


async def send_snapshots(websocket: WebSocket, connection: ParticipantConnection) -> None:
    while True:
        snapshot = await connection.updates.get()
        if snapshot is None:
            await websocket.close(code=4001, reason="Connection replaced")
            return
        await websocket.send_json(
            {
                "type": "session_snapshot",
                "player": connection.player,
                "session": snapshot.model_dump(mode="json"),
            }
        )


async def receive_until_disconnect(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        # Client actions will be dispatched here when chat and voting are added.


@router.websocket("/ws")
async def session_socket(websocket: WebSocket) -> None:
    sessions = websocket.app.state.sessions
    await websocket.accept()
    try:
        first_message = await asyncio.wait_for(websocket.receive(), timeout=5)
        if first_message["type"] == "websocket.disconnect":
            return
        auth = Authenticate.model_validate_json(first_message.get("text") or "")
        connection = await sessions.connect(auth.token)
    except (TimeoutError, ValidationError, InvalidParticipantToken):
        await websocket.close(code=1008, reason="Participant authentication required")
        return
    except PyMongoError:
        await websocket.close(code=1013, reason="Session temporarily unavailable")
        return

    tasks = (
        asyncio.create_task(send_snapshots(websocket, connection)),
        asyncio.create_task(receive_until_disconnect(websocket)),
    )
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await sessions.disconnect(connection)
