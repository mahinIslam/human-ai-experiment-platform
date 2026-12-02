import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from pymongo.errors import PyMongoError

from .config import ExperimentConfig
from .connections import ConnectionManager, ParticipantConnection
from .models import JoinResponse, ParticipantDocument, ParticipantSession, Phase, PublicSession, SessionDocument
from .repositories import ExperimentRepository

logger = logging.getLogger(__name__)

NEXT_PHASE: dict[Phase, Phase] = {
    "waiting": "round_1_discussion",
    "round_1_discussion": "round_1_voting",
    "round_1_voting": "round_2_discussion",
    "round_2_discussion": "round_2_voting",
    "round_2_voting": "results",
}
DISCUSSION_PHASES = {"round_1_discussion", "round_2_discussion"}
VOTING_PHASES = {"round_1_voting", "round_2_voting"}


class SessionFull(Exception):
    pass


class InvalidParticipantToken(Exception):
    pass


def _token_hash(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _public_session(session: SessionDocument) -> PublicSession:
    return PublicSession(
        session_id=str(session.id),
        phase=session.phase,
        phase_deadline_at=session.phase_deadline_at,
        revision=session.revision,
    )


class SessionService:
    def __init__(self, repository: ExperimentRepository):
        self.repository = repository
        self._lock = asyncio.Lock()
        self._connections = ConnectionManager()
        self._timer: asyncio.Task[None] | None = None

    async def initialize(self, config: ExperimentConfig) -> None:
        async with self._lock:
            await self.repository.ensure_indexes()
            now = datetime.now(timezone.utc)
            session = await self.repository.get_or_create_session(
                SessionDocument(config=config, created_at=now)
            )
            for player, participant_type in session.config.slot_types.items():
                await self.repository.ensure_slot(
                    ParticipantDocument(
                        session_id=session.id,
                        player=player,
                        participant_type=participant_type,
                        claimed_at=now if participant_type == "ai" else None,
                    )
                )
            if session.phase == "waiting" and not await self.repository.open_human_slot(session.id):
                await self._transition_locked(session, now)
            else:
                self._schedule(session)

    async def close(self) -> None:
        async with self._lock:
            timer, self._timer = self._timer, None
            if timer is not None:
                timer.cancel()
        if timer is not None:
            await asyncio.gather(timer, return_exceptions=True)

    async def snapshot(self) -> PublicSession:
        async with self._lock:
            return _public_session(await self._active_session())

    async def join(self) -> JoinResponse:
        async with self._lock:
            session = await self._active_session()
            if session.phase != "waiting":
                raise SessionFull
            slot = await self.repository.open_human_slot(session.id)
            if slot is None:
                raise SessionFull

            token = secrets.token_urlsafe(32)
            # Reserve the revision first so issuing a token requires no further database write.
            session = await self.repository.increment_revision(session.id)
            if not await self.repository.claim_slot(slot.id, _token_hash(token), datetime.now(timezone.utc)):
                raise SessionFull
            if not await self.repository.open_human_slot(session.id):
                updated = await self._transition_locked(session, datetime.now(timezone.utc))
                if updated is not None:
                    return JoinResponse(player=slot.player, token=token, session=_public_session(updated))
            snapshot = _public_session(session)
            self._connections.broadcast(snapshot)
            return JoinResponse(player=slot.player, token=token, session=snapshot)

    async def reconnect(self, token: str) -> ParticipantSession:
        async with self._lock:
            return await self._authenticate_locked(token)

    async def connect(self, token: str) -> ParticipantConnection:
        async with self._lock:
            participant = await self._authenticate_locked(token)
            return self._connections.register(participant.player, participant.session)

    async def disconnect(self, connection: ParticipantConnection) -> None:
        async with self._lock:
            self._connections.unregister(connection)

    async def _authenticate_locked(self, token: str) -> ParticipantSession:
        session = await self._active_session()
        participant = await self.repository.find_participant(session.id, _token_hash(token))
        if participant is None:
            raise InvalidParticipantToken
        return ParticipantSession(player=participant.player, session=_public_session(session))

    async def advance_phase(self, expected: SessionDocument, *, voting_complete: bool = False) -> bool:
        """Advance an expired phase, or let future vote handling close a fully voted round."""
        async with self._lock:
            now = datetime.now(timezone.utc)
            deadline = expected.phase_deadline_at
            if deadline is None or expected.phase not in DISCUSSION_PHASES | VOTING_PHASES:
                return False
            if now < deadline and not (voting_complete and expected.phase in VOTING_PHASES):
                return False
            return await self._transition_locked(expected, now) is not None

    async def _transition_locked(
        self, expected: SessionDocument, now: datetime
    ) -> SessionDocument | None:
        phase = NEXT_PHASE[expected.phase]
        deadline = None
        if phase in DISCUSSION_PHASES:
            deadline = now + timedelta(seconds=expected.config.discussion_seconds)
        elif phase in VOTING_PHASES:
            deadline = now + timedelta(seconds=expected.config.voting_seconds)
        # Future vote finalization and result persistence belong before publishing this transition.
        session = await self.repository.transition_phase(expected, phase, deadline, now)
        if session is not None:
            self._schedule(session)
            self._connections.broadcast(_public_session(session))
        return session

    def _schedule(self, session: SessionDocument) -> None:
        if self._timer is not None and self._timer is not asyncio.current_task():
            self._timer.cancel()
        self._timer = None
        if session.phase_deadline_at is not None:
            self._timer = asyncio.create_task(self._run_timer(session, session.phase_deadline_at))

    async def _run_timer(self, expected: SessionDocument, deadline: datetime) -> None:
        while True:
            await asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
            try:
                if await self.advance_phase(expected) or datetime.now(timezone.utc) >= deadline:
                    return
            except PyMongoError:
                logger.warning("Could not advance the expired phase. Retrying in one second.")
                await asyncio.sleep(1)

    async def _active_session(self) -> SessionDocument:
        session = await self.repository.active_session()
        if session is None:
            raise RuntimeError("The active experiment session must be initialized at startup")
        return session
