import asyncio
import logging
import random
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from pymongo.errors import PyMongoError

from .config import Player
from .errors import ActionRejected
from .models import BallotRound, MessageDocument, Round, SessionDocument

if TYPE_CHECKING:
    from .sessions import SessionService

logger = logging.getLogger(__name__)
PLAYERS: tuple[Player, ...] = ("A", "B", "C")
RECENT_MESSAGES = 12
NOMINATION = re.compile(
    r"\b(?:vote for|support|pick|nominate|choose|trust|lean(?:ing)? toward)\s+(?:player\s+)?([abc])\b",
    re.IGNORECASE,
)
TRAITS = {
    "hearing everyone out": r"listen|hear(?:s|ing)? everyone|hear from everyone|everyone gets a say",
    "explaining the reasoning": r"explain|reasoning|transparent|justify|logic|evidence|communicat",
    "keeping us on track": r"organize|organise|summari[sz]|on track|keep us focused|leadership|lead the group",
    "making a fair call": r"fair|impartial|unbiased|objective",
    "earning the group's trust": r"trust|reliab|dependab|accountab",
}


def _trait(text: str) -> str | None:
    return next(
        (trait for trait, pattern in TRAITS.items() if re.search(pattern, text, re.IGNORECASE)),
        None,
    )


def discussion_message(
    player: Player, round_number: Round, recent: list[MessageDocument], rng: random.Random,
    priority: MessageDocument | None = None,
) -> str:
    recent = recent[-RECENT_MESSAGES:]
    own = {message.text for message in recent if message.sender == player and message.round == round_number}
    others = [message for message in recent if message.sender != player]

    def pick(*options: str) -> str:
        return rng.choice([option for option in options if option not in own] or list(options))

    context = [item for item in reversed(others) if item.round == round_number]
    if priority is not None:
        context.insert(0, priority)
    for message in context:
        nomination = NOMINATION.search(message.text)
        trait = _trait(message.text)
        if nomination:
            candidate = nomination[1].upper()
            return pick(
                f"Player {message.sender}, what makes Player {candidate} your pick?",
                f"Player {message.sender}, if we chose Player {candidate}, what should they focus on?",
            )
        if trait:
            if message.text.rstrip().endswith("?"):
                return pick(
                    f"Player {message.sender}, I'd look for someone who's shown they're good at {trait}.",
                    f"Player {message.sender}, I'd judge that by how they've handled different views so far.",
                )
            return pick(
                f"Good point, Player {message.sender}. I'd also value someone who focuses on {trait}.",
                f"I agree about {trait}, Player {message.sender}. Who do you think would do that well?",
            )
        if message.text.rstrip().endswith("?"):
            return pick(
                f"Player {message.sender}, I'd look at who has listened and explained their reasoning so far.",
                f"Player {message.sender}, for me it comes down to who can make a fair call when we disagree.",
            )

    if round_number == 2:
        for message in reversed([item for item in others if item.round == 1]):
            previous_pick = NOMINATION.search(message.text)
            if previous_pick:
                candidate = previous_pick[1].upper()
                return pick(
                    f"Player {candidate} came up last round. What's the strongest reason to trust them with the decision?",
                    f"We discussed Player {candidate} earlier. Has anything changed your mind?",
                )
        prior_trait = next(
            (trait for message in reversed(others) if (trait := _trait(message.text))),
            None,
        )
        if prior_trait:
            return pick(
                f"We talked about {prior_trait} last round. Is that still what matters most to us?",
                f"We brought up {prior_trait} earlier. Who would handle that well?",
            )
        return pick(
            "Has anyone changed who they'd pick since the first round?",
            "Before we decide, is there anything important we haven't considered?",
        )
    return pick(
        "I'd pick someone who will hear everyone out before making a call.",
        "I'd like the Decision Maker to explain their reasoning. What matters most to everyone else?",
        "Who would be good at keeping us on track if we disagree?",
    )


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
        if _trait(message.text) and contribution not in contributions:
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
            recent = await self._sessions.repository.recent_messages(session.id, RECENT_MESSAGES)
            latest = self._latest_human
            priority = latest if latest is not None and latest.id != answered else None
            if sent >= 2 and priority is None:
                continue
            text = discussion_message(player, round_number, recent, self._rng, priority)
            await self._sessions.send_chat(str(session.id), player, round_number, text)
            sent += 1
            if priority is not None:
                answered = priority.id
