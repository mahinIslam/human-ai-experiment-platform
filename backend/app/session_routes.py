from typing import Annotated

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .models import JoinResponse, NewExperimentRequest, ParticipantSession, PublicSession, ReconnectRequest
from .sessions import ActionRejected, InvalidParticipantToken, SessionFull, SessionService

router = APIRouter(prefix="/api/session", tags=["session"])


def get_sessions(request: Request, response: Response) -> SessionService:
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.sessions


Sessions = Annotated[SessionService, Depends(get_sessions)]


@router.get("")
async def snapshot(sessions: Sessions) -> PublicSession:
    return await sessions.snapshot()


@router.post("/join", status_code=201)
async def join(sessions: Sessions) -> JoinResponse:
    try:
        return await sessions.join()
    except SessionFull:
        raise HTTPException(409, "No slots are available to join") from None


@router.post("/reconnect")
async def reconnect(body: ReconnectRequest, sessions: Sessions) -> ParticipantSession:
    try:
        return await sessions.reconnect(body.token)
    except InvalidParticipantToken:
        raise HTTPException(401, "Invalid participant token") from None


@router.post("/new")
async def new_experiment(body: NewExperimentRequest, sessions: Sessions) -> PublicSession:
    try:
        return await sessions.start_new(ObjectId(body.session_id), body.token)
    except InvalidParticipantToken:
        raise HTTPException(401, "Invalid participant token") from None
    except ActionRejected as error:
        raise HTTPException(409, str(error)) from None
