import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from bson import ObjectId
from pydantic import ValidationError
from pymongo.errors import PyMongoError

from .ai import AICoordinator
from .config import ExperimentConfig, Player
from .connections import ConnectionManager, ParticipantConnection
from .errors import ActionRejected
from .models import (
    JoinResponse,
    MessageDocument,
    ParticipantDocument,
    ParticipantSession,
    Phase,
    PublicMessage,
    PublicResult,
    PublicSession,
    ReconnectResponse,
    Round,
    SessionDocument,
    SessionSnapshot,
    VoteDocument,
)
from .repositories import ExperimentRepository
from .scoring import calculate_result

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
DEMO_WAIT_SECONDS = 3
PHASE_ROUND: dict[Phase, Round] = {
    "round_1_discussion": 1,
    "round_1_voting": 1,
    "round_2_discussion": 2,
    "round_2_voting": 2,
}


class SessionFull(Exception):
    pass


class InvalidParticipantToken(Exception):
    pass


def _token_hash(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _public_session(session: SessionDocument) -> PublicSession:
    return PublicSession(
        session_id=str(session.id),
        demo_mode=session.config.demo_mode,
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
        self._ai = AICoordinator(self)

    async def initialize(self, config: ExperimentConfig) -> None:
        async with self._lock:
            self._config = config
            await self.repository.ensure_indexes()
            now = datetime.now(timezone.utc)
            session = await self._find_active_locked()
            if session is None:
                session = await self.repository.get_or_create_session(
                    SessionDocument(config=config, created_at=now)
                )
            await self._ensure_slots(session)
            if session.phase == "waiting" and not await self.repository.open_human_slot(session.id):
                await self._start_waiting_session(session, now)
            elif session.phase in VOTING_PHASES and await self.repository.round_has_all_votes(
                session.id, PHASE_ROUND[session.phase]
            ):
                await self._transition_locked(session, now)
            else:
                self._schedule(session)

    async def _ensure_slots(self, session: SessionDocument) -> None:
        for player in session.config.slot_types:
            participant_type = session.config.role_for(player)
            await self.repository.ensure_slot(
                ParticipantDocument(
                    session_id=session.id,
                    player=player,
                    participant_type=participant_type,
                    claimed_at=session.created_at if participant_type != "human" else None,
                )
            )

    async def _snapshot(self, session: SessionDocument) -> SessionSnapshot:
        messages = [
            PublicMessage(
                message_id=str(message.id), round=message.round, sender=message.sender,
                text=message.text, created_at=message.created_at,
            )
            for message in await self.repository.chat_history(session.id)
        ]
        result = await self.repository.final_result(session.id) if session.phase == "results" else None
        public_result = None
        if result is not None:
            public_result = PublicResult(
                round_totals=result.round_totals,
                combined_totals=result.combined_totals,
                decision_maker=result.decision_maker,
            )
        return SessionSnapshot(**_public_session(session).model_dump(), messages=messages, result=public_result)

    async def close(self) -> None:
        async with self._lock:
            timer, self._timer = self._timer, None
            pending = self._ai.cancel_pending()
            if timer is not None:
                timer.cancel()
                pending.append(timer)
        await asyncio.gather(*pending, return_exceptions=True)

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
                updated = await self._start_waiting_session(session, datetime.now(timezone.utc))
                if updated is not None:
                    return JoinResponse(player=slot.player, token=token, session=await self._snapshot(updated))
            snapshot = await self._snapshot(session)
            self._connections.broadcast(snapshot)
            return JoinResponse(player=slot.player, token=token, session=snapshot)

    async def _start_waiting_session(self, session: SessionDocument, now: datetime) -> SessionDocument | None:
        if not session.config.demo_mode:
            return await self._transition_locked(session, now)
        if session.phase_deadline_at is None:
            updated = await self.repository.transition_phase(
                session, "waiting", now + timedelta(seconds=DEMO_WAIT_SECONDS), now
            )
            if updated is None:
                return None
            session = updated
        self._schedule(session)
        self._connections.broadcast(await self._snapshot(session))
        return session

    async def reconnect(self, token: str) -> ReconnectResponse:
        async with self._lock:
            participant = await self._authenticate_locked(token)
            rounds = await self.repository.voted_rounds(
                ObjectId(participant.session.session_id), participant.player
            )
            return ReconnectResponse(player=participant.player, session=participant.session, voted_rounds=rounds)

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
        return ParticipantSession(player=participant.player, session=await self._snapshot(session))

    async def send_chat(
        self, session_id: str, player: Player, round_number: Round, text: str,
        *, connection: ParticipantConnection | None = None,
    ) -> None:
        async with self._lock:
            session, now = await self._validate_action(
                session_id, player, round_number, DISCUSSION_PHASES, connection
            )
            try:
                message = MessageDocument(
                    session_id=session.id, round=round_number, sender=player, text=text, created_at=now
                )
            except ValidationError:
                raise ActionRejected("invalid_chat", "Enter a message of 1–1000 characters") from None
            updated = await self.repository.increment_revision(session.id)
            await self.repository.add_message(message)
            self._connections.broadcast(await self._snapshot(updated))

    async def submit_vote(
        self, session_id: str, player: Player, round_number: Round, candidate: Player,
        *, connection: ParticipantConnection | None = None,
    ) -> None:
        async with self._lock:
            session, now = await self._validate_action(
                session_id, player, round_number, VOTING_PHASES, connection
            )
            if candidate not in ("A", "B", "C"):
                raise ActionRejected("invalid_candidate", "Choose player A, B, or C")
            vote = VoteDocument(
                session_id=session.id, round=round_number, voter=player, candidate=candidate, recorded_at=now
            )
            if not await self.repository.insert_vote(vote):
                raise ActionRejected("duplicate_vote", "Your vote for this round is already recorded")
            if await self.repository.round_has_all_votes(session.id, round_number):
                await self._transition_locked(session, datetime.now(timezone.utc))

    async def _validate_action(
        self, session_id: str, player: Player, round_number: Round, allowed_phases: set[str],
        connection: ParticipantConnection | None,
    ) -> tuple[SessionDocument, datetime]:
        session = await self._active_session()
        if str(session.id) != session_id:
            raise ActionRejected("wrong_session", "The experiment has changed")
        if connection is not None:
            if (
                not self._connections.is_current(connection)
                or connection.session_id != session_id
                or connection.player != player
            ):
                raise ActionRejected("stale_connection", "Reconnect before submitting an action")
        elif not await self.repository.is_claimed(session.id, player):
            raise ActionRejected("invalid_player", "This player has no assigned slot")
        now = datetime.now(timezone.utc)
        if session.phase not in allowed_phases or PHASE_ROUND.get(session.phase) != round_number:
            raise ActionRejected("wrong_phase", "This action is unavailable in the current phase")
        if session.phase_deadline_at is None or now >= session.phase_deadline_at:
            raise ActionRejected("deadline_passed", "The phase deadline has passed")
        return session, now

    async def start_new(self, session_id: ObjectId, token: str) -> PublicSession:
        async with self._lock:
            participant = await self.repository.find_participant(session_id, _token_hash(token))
            if participant is None:
                raise InvalidParticipantToken
            completed = await self.repository.session_by_id(session_id)
            if completed is None or completed.phase != "results":
                raise ActionRejected("not_completed", "The experiment is still in progress")

            active = await self._active_session()
            if active.id == completed.id:
                successor = await self.repository.prepare_successor(
                    SessionDocument(
                        config=self._config, created_at=datetime.now(timezone.utc),
                        previous_session_id=completed.id, is_active=False,
                    )
                )
                await self._ensure_slots(successor)
                # Stage the successor before archiving so a restart can finish an interrupted reset.
                await self.repository.archive_session(completed.id)
                successor = await self.repository.activate_successor(successor)
                self._schedule(successor)
            else:
                successor = await self.repository.successor(completed.id)
                if successor is None:
                    raise ActionRejected("wrong_session", "The completed experiment has no successor")
            snapshot = _public_session(successor)
            self._connections.end_session(str(completed.id), snapshot)
            return snapshot

    async def advance_phase(self, expected: SessionDocument) -> bool:
        async with self._lock:
            session = await self._active_session()
            if (session.id, session.phase, session.phase_deadline_at) != (
                expected.id, expected.phase, expected.phase_deadline_at
            ):
                return False
            now = datetime.now(timezone.utc)
            deadline = session.phase_deadline_at
            if deadline is None or now < deadline:
                return False
            return await self._transition_locked(session, now) is not None

    async def _transition_locked(
        self, expected: SessionDocument, now: datetime
    ) -> SessionDocument | None:
        phase = NEXT_PHASE[expected.phase]
        if (
            expected.phase in VOTING_PHASES
            and expected.phase_deadline_at is not None
            and now >= expected.phase_deadline_at
        ):
            await self.repository.record_abstentions(expected.id, PHASE_ROUND[expected.phase], now)
        if phase == "results" and await self.repository.final_result(expected.id) is None:
            votes = await self.repository.submitted_votes(expected.id)
            await self.repository.save_result(calculate_result(expected.id, votes, now))

        now = datetime.now(timezone.utc)
        deadline = None
        if phase in DISCUSSION_PHASES:
            deadline = now + timedelta(seconds=expected.config.discussion_seconds)
        elif phase in VOTING_PHASES:
            deadline = now + timedelta(seconds=expected.config.voting_seconds)
        session = await self.repository.transition_phase(expected, phase, deadline, now)
        if session is not None:
            self._schedule(session)
            self._connections.broadcast(await self._snapshot(session))
        return session

    def _schedule(self, session: SessionDocument) -> None:
        self._ai.schedule(session, PHASE_ROUND.get(session.phase))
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
        session = await self._find_active_locked()
        if session is None:
            raise RuntimeError("The active experiment session must be initialized at startup")
        return session

    async def _find_active_locked(self) -> SessionDocument | None:
        session = await self.repository.active_session()
        if session is None:
            successor = await self.repository.pending_successor()
            if successor is not None:
                await self._ensure_slots(successor)
                session = await self.repository.activate_successor(successor)
        return session
