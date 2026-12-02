import asyncio
import secrets
from datetime import datetime, timezone
from hashlib import sha256

from .config import ExperimentConfig
from .models import JoinResponse, ParticipantDocument, ParticipantSession, PublicSession, SessionDocument
from .repositories import ExperimentRepository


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
            return JoinResponse(player=slot.player, token=token, session=_public_session(session))

    async def reconnect(self, token: str) -> ParticipantSession:
        async with self._lock:
            session = await self._active_session()
            participant = await self.repository.find_participant(session.id, _token_hash(token))
            if participant is None:
                raise InvalidParticipantToken
            return ParticipantSession(player=participant.player, session=_public_session(session))

    async def _active_session(self) -> SessionDocument:
        session = await self.repository.active_session()
        if session is None:
            raise RuntimeError("The active experiment session must be initialized at startup")
        return session
