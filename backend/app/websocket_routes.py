import asyncio
from time import time
from typing import Annotated, Literal

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import Field, TypeAdapter, ValidationError
from pymongo.errors import PyMongoError
from starlette.websockets import WebSocketState

from .connections import ExperimentCreated, ParticipantConnection
from .models import ChatAction, ReconnectRequest, VoteAction
from .sessions import ActionRejected, InvalidParticipantToken, SessionService

router = APIRouter()
action_adapter = TypeAdapter(Annotated[ChatAction | VoteAction, Field(discriminator="type")])


class Authenticate(ReconnectRequest):
    type: Literal["authenticate"]


async def send_snapshots(
    websocket: WebSocket, connection: ParticipantConnection, send_lock: asyncio.Lock
) -> None:
    while True:
        snapshot = await connection.updates.get()
        async with send_lock:
            if snapshot is None:
                await websocket.close(code=4001, reason="Connection replaced")
                return
            if isinstance(snapshot, ExperimentCreated):
                await websocket.send_json(
                    {"type": "experiment_created", "session": snapshot.session.model_dump(mode="json")}
                )
                await websocket.close(code=4002, reason="New experiment created")
                return
            await websocket.send_json({
                "type": "session_snapshot",
                "server_time_ms": int(time() * 1000),
                "player": connection.player,
                "session": snapshot.model_dump(mode="json"),
            })


async def receive_actions(
    websocket: WebSocket, connection: ParticipantConnection, sessions: SessionService,
    send_lock: asyncio.Lock,
) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        try:
            command = action_adapter.validate_json(message.get("text") or "")
            if isinstance(command, ChatAction):
                await sessions.send_chat(
                    command.session_id, connection.player, command.round, command.text,
                    connection=connection,
                )
                continue
            await sessions.submit_vote(
                command.session_id, connection.player, command.round, command.candidate,
                connection=connection,
            )
            reply = {"type": "vote_accepted", "round": command.round}
        except ValidationError:
            reply = {"type": "error", "code": "invalid_action", "detail": "Invalid chat or vote payload"}
        except ActionRejected as error:
            reply = {"type": "error", "code": error.code, "detail": str(error)}
        except PyMongoError:
            reply = {"type": "error", "code": "unavailable", "detail": "Session temporarily unavailable"}

        async with send_lock:
            if websocket.application_state == WebSocketState.CONNECTED:
                await websocket.send_json(reply)


@router.websocket("/ws")
async def session_socket(websocket: WebSocket) -> None:
    origins = getattr(websocket.app.state, "allowed_origins", ())
    if origins and websocket.headers.get("origin") not in origins:
        await websocket.close(code=1008)
        return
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

    send_lock = asyncio.Lock()
    tasks = (
        asyncio.create_task(send_snapshots(websocket, connection, send_lock)),
        asyncio.create_task(receive_actions(websocket, connection, sessions, send_lock)),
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
