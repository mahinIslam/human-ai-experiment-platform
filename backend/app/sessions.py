import asyncio
import logging
import random
import secrets
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import digest

from bson import ObjectId
from pydantic import ValidationError
from pymongo.errors import PyMongoError

from .ai import AICoordinator
from .config import ExperimentConfig, Player
from .connections import ConnectionManager, ParticipantConnection
from .conversation import discussion_message
from .errors import ActionRejected
from .models import (
    BallotRound,
    DemoAvailability,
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
    "tie_break_voting": "results",
}
DISCUSSION_PHASES = {"round_1_discussion", "round_2_discussion"}
VOTING_PHASES = {"round_1_voting", "round_2_voting", "tie_break_voting"}
DEMO_WAIT_SECONDS = 3
RECOVERY_GRACE = timedelta(minutes=15)
PHASE_ROUND: dict[Phase, BallotRound] = {
    "round_1_discussion": 1,
    "round_1_voting": 1,
    "round_2_discussion": 2,
    "round_2_voting": 2,
    "tie_break_voting": 3,
}


class SessionFull(Exception):
    pass


class InvalidParticipantToken(Exception):
    pass


def _token_hash(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _successor_token(token: str, successor_id: ObjectId) -> str:
    # Derive the same capability on an HTTP retry without storing plaintext tokens.
    key = digest(token.encode("ascii"), b"demo-successor:" + successor_id.binary, "sha256")
    return urlsafe_b64encode(key).decode("ascii").rstrip("=")


def _public_session(session: SessionDocument) -> PublicSession:
    return PublicSession(
        session_id=str(session.id),
        demo_mode=session.config.demo_mode,
        phase=session.phase,
        phase_deadline_at=session.phase_deadline_at,
        revision=session.revision,
        tie_break_candidates=session.tie_break_candidates if session.phase == "tie_break_voting" else [],
    )


class SessionService:
    def __init__(self, repository: ExperimentRepository):
        self.repository = repository
        self._lock = asyncio.Lock()
        self._connections = ConnectionManager()
        self._timers: dict[ObjectId, asyncio.Task[None]] = {}
        self._automated: dict[ObjectId, AICoordinator] = {}
        self._started_at = datetime.now(timezone.utc)

    async def initialize(self, config: ExperimentConfig) -> None:
        async with self._lock:
            self._config = config
            await self.repository.ensure_indexes()
            if config.demo_mode:
                # Restore existing demos by token when their visitors return.
                return
            now = datetime.now(timezone.utc)
            session = await self._find_active_locked()
            if session is None:
                session = await self.repository.get_or_create_session(
                    SessionDocument(config=config, created_at=now)
                )
            await self._ensure_slots(session)
            if (
                session.phase == "waiting"
                and session.config != config
                and not await self.repository.has_joined_human(session.id)
            ):
                session = await self._replace_session_locked(session, now)
            await self._resume_locked(session)

    async def _resume_locked(self, session: SessionDocument) -> SessionDocument:
        now = datetime.now(timezone.utc)
        if session.phase in VOTING_PHASES and session.phase_deadline_at is not None:
            session = await self.repository.transition_phase(session, session.phase, None, now) or session
        if session.phase_deadline_at is not None and session.phase_deadline_at <= now:
            return await self._transition_locked(session, now) or session
        if session.phase == "waiting" and not await self.repository.open_human_slot(session.id):
            return await self._start_waiting_session(session, now) or session
        if session.phase in VOTING_PHASES and await self.repository.round_has_all_votes(
            session.id, PHASE_ROUND[session.phase]
        ):
            return await self._transition_locked(session, now) or session
        self._schedule(session)
        return session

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
            public_result = PublicResult.model_validate(result.model_dump())
        return SessionSnapshot(**_public_session(session).model_dump(), messages=messages, result=public_result)

    async def close(self) -> None:
        async with self._lock:
            pending = list(self._timers.values())
            for timer in pending:
                timer.cancel()
            for coordinator in self._automated.values():
                pending.extend(coordinator.cancel_pending())
            self._timers.clear()
            self._automated.clear()
        await asyncio.gather(*pending, return_exceptions=True)

    async def snapshot(self) -> PublicSession | DemoAvailability:
        async with self._lock:
            if self._config.demo_mode:
                return DemoAvailability()
            return _public_session(await self._active_session())

    async def join(self) -> JoinResponse:
        async with self._lock:
            if self._config.demo_mode:
                session = await self.repository.get_or_create_session(
                    SessionDocument(config=self._config, created_at=datetime.now(timezone.utc))
                )
                await self._ensure_slots(session)
                return await self._claim_waiting_slot_locked(session, secrets.token_urlsafe(32))

            session = await self._active_session()
            if await self._can_recover_locked(session, datetime.now(timezone.utc)):
                session = await self._replace_session_locked(session, datetime.now(timezone.utc))
            return await self._claim_waiting_slot_locked(session, secrets.token_urlsafe(32))

    async def _claim_waiting_slot_locked(self, session: SessionDocument, token: str) -> JoinResponse:
        slot = await self.repository.open_human_slot(session.id) if session.phase == "waiting" else None
        if slot is None:
            raise SessionFull

        now = datetime.now(timezone.utc)
        await self.repository.touch_participant_activity(session.id, now)
        session = await self.repository.increment_revision(session.id)
        if not await self.repository.claim_slot(slot.id, _token_hash(token), now):
            raise SessionFull
        if not await self.repository.open_human_slot(session.id):
            updated = await self._start_waiting_session(session, now)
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
            was_current = self._connections.is_current(connection)
            self._connections.unregister(connection)
            if was_current:
                await self.repository.touch_participant_activity(
                    ObjectId(connection.session_id), datetime.now(timezone.utc)
                )

    async def _authenticate_locked(self, token: str) -> ParticipantSession:
        participant = await self.repository.find_participant(_token_hash(token))
        if participant is None:
            raise InvalidParticipantToken
        session = await self.repository.session_by_id(participant.session_id)
        if session is None or not session.is_active:
            raise InvalidParticipantToken
        if session.config.demo_mode and session.id not in self._timers and session.id not in self._automated:
            session = await self._resume_locked(session)
        await self.repository.touch_participant_activity(session.id, datetime.now(timezone.utc))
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
            await self._record_chat_locked(session, message)
            coordinator = self._automated.get(session.id)
            if coordinator is not None and session.config.role_for(player) == "human":
                coordinator.respond_to_human(message)

    async def send_automated_chat(
        self, session_id: str, player: Player, round_number: Round, rng: random.Random,
        *, priority: MessageDocument | None = None,
    ) -> bool:
        async with self._lock:
            session, now = await self._validate_action(
                session_id, player, round_number, DISCUSSION_PHASES, None
            )
            human_players = {slot for slot in session.config.slot_types if session.config.role_for(slot) == "human"}
            if player in human_players:
                raise ActionRejected("invalid_player", "This player cannot send automated messages")
            history = await self.repository.chat_history(session.id)
            line = discussion_message(player, round_number, history, rng, priority=priority, human_players=human_players)
            if line is None:
                return False
            await self._record_chat_locked(session, MessageDocument(
                session_id=session.id, round=round_number, sender=player, text=line.text,
                created_at=now, template_id=line.template_id,
            ))
            return True

    async def _record_chat_locked(self, session: SessionDocument, message: MessageDocument) -> None:
        updated = await self.repository.increment_revision(session.id)
        await self.repository.add_message(message)
        self._connections.broadcast(await self._snapshot(updated))

    async def submit_vote(
        self, session_id: str, player: Player, round_number: BallotRound, candidate: Player,
        *, connection: ParticipantConnection | None = None,
    ) -> None:
        async with self._lock:
            session, now = await self._validate_action(
                session_id, player, round_number, VOTING_PHASES, connection
            )
            choices = session.tie_break_candidates if session.phase == "tie_break_voting" else ("A", "B", "C")
            if candidate not in choices:
                raise ActionRejected("invalid_candidate", "Choose an eligible player")
            vote = VoteDocument(
                session_id=session.id, round=round_number, voter=player, candidate=candidate, recorded_at=now
            )
            accepted = await self.repository.insert_vote(vote)
            if await self.repository.round_has_all_votes(session.id, round_number):
                await self._transition_locked(session, datetime.now(timezone.utc))
            if not accepted:
                raise ActionRejected("duplicate_vote", "Your vote for this round is already recorded")

    async def _validate_action(
        self, session_id: str, player: Player, round_number: BallotRound, allowed_phases: set[str],
        connection: ParticipantConnection | None,
    ) -> tuple[SessionDocument, datetime]:
        if connection is not None and connection.session_id != session_id:
            raise ActionRejected("wrong_session", "The experiment has changed")
        session = await self.repository.session_by_id(ObjectId(session_id))
        if session is None or not session.is_active:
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
        if session.phase in DISCUSSION_PHASES and (
            session.phase_deadline_at is None or now >= session.phase_deadline_at
        ):
            raise ActionRejected("deadline_passed", "The phase deadline has passed")
        return session, now

    async def start_new(self, session_id: ObjectId, token: str) -> PublicSession | JoinResponse:
        async with self._lock:
            participant = await self.repository.find_participant(_token_hash(token))
            if participant is None or participant.session_id != session_id:
                raise InvalidParticipantToken
            completed = await self.repository.session_by_id(session_id)
            if completed is None or completed.phase != "results":
                raise ActionRejected("not_completed", "The experiment is still in progress")
            if completed.config.demo_mode:
                return await self._restart_demo_locked(completed, participant.player, token)

            active = await self._active_session()
            if active.id == completed.id:
                successor = await self._replace_session_locked(completed, datetime.now(timezone.utc))
            else:
                successor = await self.repository.successor(completed.id)
                if successor is None:
                    raise ActionRejected("wrong_session", "The completed experiment has no successor")
            snapshot = _public_session(successor)
            self._connections.end_session(str(completed.id), snapshot)
            return snapshot

    async def _restart_demo_locked(self, completed: SessionDocument, player: Player, token: str) -> JoinResponse:
        config = self._config if self._config.demo_mode else completed.config
        successor = await self.repository.prepare_successor(
            SessionDocument(config=config, created_at=datetime.now(timezone.utc), previous_session_id=completed.id)
        )
        if not successor.config.demo_mode or successor.abandoned_at is not None:
            raise InvalidParticipantToken
        if not successor.is_active and successor.phase == "waiting":
            # An older deployment could stop after staging the successor.
            successor = await self.repository.activate_successor(successor)
        new_token = _successor_token(token, successor.id)
        participant = await self.repository.find_participant(_token_hash(new_token))
        if participant is None:
            await self._ensure_slots(successor)
            joined = await self._claim_waiting_slot_locked(successor, new_token)
        else:
            restored = await self._authenticate_locked(new_token)
            joined = JoinResponse(token=new_token, **restored.model_dump())
        await self.repository.archive_session(completed.id)
        self._connections.retire_participant(str(completed.id), player)
        return joined

    async def advance_phase(self, expected: SessionDocument) -> bool:
        async with self._lock:
            session = await self.repository.session_by_id(expected.id)
            if session is None or not session.is_active or (
                session.phase, session.phase_deadline_at
            ) != (expected.phase, expected.phase_deadline_at):
                return False
            now = datetime.now(timezone.utc)
            deadline = session.phase_deadline_at
            if session.phase not in DISCUSSION_PHASES | {"waiting"} or deadline is None or now < deadline:
                return False
            return await self._transition_locked(session, now) is not None

    async def _transition_locked(
        self, expected: SessionDocument, now: datetime
    ) -> SessionDocument | None:
        phase = NEXT_PHASE[expected.phase]
        candidates = None
        if phase == "results" and await self.repository.final_result(expected.id) is None:
            votes = await self.repository.submitted_votes(expected.id)
            result = calculate_result(expected.id, votes, now)
            if result.method == "tie_break_required":
                phase, candidates = "tie_break_voting", result.tied_players
            else:
                await self.repository.save_result(result)

        now = datetime.now(timezone.utc)
        deadline = None
        if phase in DISCUSSION_PHASES:
            deadline = now + timedelta(seconds=expected.config.discussion_seconds)
        session = await self.repository.transition_phase(
            expected, phase, deadline, now, tie_break_candidates=candidates
        )
        if session is not None:
            self._schedule(session)
            self._connections.broadcast(await self._snapshot(session))
        return session

    def _schedule(self, session: SessionDocument) -> None:
        self._cancel_runtime(session.id)
        round_number = PHASE_ROUND.get(session.phase)
        if round_number is not None and (session.config.demo_mode or "ai" in session.config.slot_types.values()):
            coordinator = AICoordinator(self, lambda idle: self._forget_coordinator(session.id, idle))
            self._automated[session.id] = coordinator
            coordinator.schedule(session, round_number)
        if session.phase_deadline_at is not None and session.phase in DISCUSSION_PHASES | {"waiting"}:
            self._timers[session.id] = asyncio.create_task(self._run_timer(session, session.phase_deadline_at))

    def _cancel_runtime(self, session_id: ObjectId) -> None:
        coordinator = self._automated.pop(session_id, None)
        if coordinator is not None:
            coordinator.cancel_pending()
        timer = self._timers.pop(session_id, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    def _forget_coordinator(self, session_id: ObjectId, coordinator: AICoordinator) -> None:
        if self._automated.get(session_id) is coordinator:
            del self._automated[session_id]

    async def _run_timer(self, expected: SessionDocument, deadline: datetime) -> None:
        try:
            while True:
                await asyncio.sleep(max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
                try:
                    if await self.advance_phase(expected) or datetime.now(timezone.utc) >= deadline:
                        return
                except PyMongoError:
                    logger.warning("Could not advance the expired phase. Retrying in one second.")
                    await asyncio.sleep(1)
        finally:
            if self._timers.get(expected.id) is asyncio.current_task():
                del self._timers[expected.id]

    async def _active_session(self) -> SessionDocument:
        session = await self._find_active_locked()
        if session is None:
            raise RuntimeError("The active experiment session must be initialized at startup")
        return session

    async def _can_recover_locked(self, session: SessionDocument, now: datetime) -> bool:
        if self._connections.has_participants(str(session.id)):
            return False
        latest_activity = max(
            self._started_at, session.last_human_activity_at or session.created_at,
            session.completed_at or session.created_at,
        )
        return now - latest_activity >= RECOVERY_GRACE and (
            session.phase != "waiting" or await self.repository.has_joined_human(session.id)
        )

    async def _replace_session_locked(self, previous: SessionDocument, now: datetime) -> SessionDocument:
        config = previous.config if self._config.demo_mode else self._config
        successor = await self.repository.prepare_successor(
            SessionDocument(config=config, created_at=now, previous_session_id=previous.id, is_active=False)
        )
        await self._ensure_slots(successor)
        if previous.phase == "results":
            await self.repository.archive_session(previous.id)
        else:
            await self.repository.abandon_session(previous.id, now)
        self._cancel_runtime(previous.id)
        successor = await self.repository.activate_successor(successor)
        self._schedule(successor)
        return successor

    async def _find_active_locked(self) -> SessionDocument | None:
        session = await self.repository.active_session()
        if session is None:
            successor = await self.repository.pending_successor()
            if successor is not None:
                await self._ensure_slots(successor)
                session = await self.repository.activate_successor(successor)
        return session
