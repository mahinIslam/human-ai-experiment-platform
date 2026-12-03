import asyncio
import logging
import random
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from pymongo.errors import PyMongoError

from .config import Player
from .conversation import NOMINATION, discussion_trait
from .errors import ActionRejected
from .models import BallotRound, MessageDocument, Round, SessionDocument

if TYPE_CHECKING:
    from .sessions import SessionService

logger = logging.getLogger(__name__)
PLAYERS: tuple[Player, ...] = ("A", "B", "C")
RECENT_MESSAGES = 12


def choose_vote(
    player: Player, round_number: BallotRound, recent: list[MessageDocument], rng: random.Random,
    candidates: list[Player] | tuple[Player, ...] = PLAYERS,
) -> Player:
    scores = dict.fromkeys(PLAYERS, 0)
    endorsements: set[tuple[Round, Player, Player]] = set()
    contributions: set[tuple[Round, Player]] = set()
    for message in recent[-RECENT_MESSAGES:]:
        if message.sender == player:
            continue
        weight = 2 if message.round == min(round_number, 2) else 1
        nomination = NOMINATION.search(message.text)
        if nomination:
            candidate = cast(Player, nomination[1].upper())
            key = (message.round, message.sender, candidate)
            if key not in endorsements:
                endorsements.add(key)
                scores[candidate] += 3 * weight
        contribution = (message.round, message.sender)
        if discussion_trait(message.text) and contribution not in contributions:
            contributions.add(contribution)
            scores[message.sender] += weight
    highest = max(scores[candidate] for candidate in candidates)
    return rng.choice([candidate for candidate in candidates if scores[candidate] == highest])


class AICoordinator:
    def __init__(self, sessions: "SessionService", on_idle: Callable[["AICoordinator"], None]) -> None:
        self._sessions = sessions
        self._on_idle = on_idle
        self._rng = random.Random()
        self._tasks: set[asyncio.Task[None]] = set()
        self._wake: dict[Player, asyncio.Event] = {}
        self._latest_human: MessageDocument | None = None

    def respond_to_human(self, message: MessageDocument) -> None:
        self._latest_human = message
        for event in self._wake.values():
            event.set()

    def cancel_pending(self) -> list[asyncio.Task[None]]:
        current = asyncio.current_task()
        # A vote can advance the phase from inside its own task. Let that write finish.
        pending = [task for task in self._tasks if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        return pending

    def schedule(self, session: SessionDocument, round_number: BallotRound) -> None:
        if session.phase_deadline_at is not None and session.phase_deadline_at <= datetime.now(timezone.utc):
            return
        players = [player for player in PLAYERS if session.config.role_for(player) != "human"]
        self._rng.shuffle(players)
        for position, player in enumerate(players):
            wake = asyncio.Event()
            if session.phase.endswith("_discussion"):
                self._wake[player] = wake
            task = asyncio.create_task(self._participate(session, round_number, player, position, wake))
            self._tasks.add(task)
            task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Automated participant task failed", exc_info=task.exception())
        if not self._tasks:
            self._on_idle(self)

    async def _participate(
        self, session: SessionDocument, round_number: BallotRound, player: Player, position: int, wake: asyncio.Event
    ) -> None:
        session_id = str(session.id)
        try:
            if session.phase.endswith("_voting"):
                await asyncio.sleep(self._rng.uniform(0.5, 0.8) + position * 0.35)
                candidate = None
                while True:
                    try:
                        if candidate is None:
                            recent = await self._sessions.repository.recent_messages(session.id, RECENT_MESSAGES)
                            candidate = choose_vote(
                                player, round_number, recent, self._rng, session.tie_break_candidates or PLAYERS
                            )
                        await self._sessions.submit_vote(session_id, player, round_number, candidate)
                        return
                    except PyMongoError:
                        logger.warning("Scheduled participant vote could not be saved. Retrying in one second.")
                        await asyncio.sleep(1)

            if round_number in (1, 2):
                await self._discuss(session, round_number, player, position, wake)
        except ActionRejected:
            # A resumed vote may already exist, or the action may have missed its phase.
            return
        except PyMongoError:
            logger.warning("Scheduled participant action could not be saved")

    async def _discuss(
        self, session: SessionDocument, round_number: Round, player: Player, position: int, wake: asyncio.Event
    ) -> None:
        deadline = session.phase_deadline_at
        if deadline is None:
            return
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        scale = min(1.0, remaining / 11)
        sent = await self._sessions.repository.player_message_count(session.id, round_number, player)
        answered = None
        while sent < 6:
            if sent >= 2:
                await wake.wait()
            if sent == 0:
                delay = self._rng.uniform(2, 2.8) + position * 2
            else:
                delay = self._rng.uniform(2, 3.2) + position * 1.4
            await asyncio.sleep(delay * scale)
            if datetime.now(timezone.utc) >= deadline:
                return
            wake.clear()
            latest = self._latest_human
            priority = latest if latest is not None and latest.id != answered else None
            if sent >= 2 and priority is None:
                continue
            if await self._sessions.send_automated_chat(str(session.id), player, round_number, self._rng, priority=priority):
                sent += 1
            if priority is not None:
                answered = priority.id
