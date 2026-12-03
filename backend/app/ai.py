import asyncio
import logging
import random
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from pymongo.errors import PyMongoError

from .config import Player
from .errors import ActionRejected
from .models import MessageDocument, Round, SessionDocument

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
    "hearing everyone out": r"listen|hear everyone|hear from everyone|everyone gets a say",
    "explaining the reasoning": r"explain|reasoning|transparent|justify|logic|evidence",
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
    player: Player, round_number: Round, recent: list[MessageDocument], rng: random.Random
) -> str:
    recent = recent[-RECENT_MESSAGES:]
    own = {message.text for message in recent if message.sender == player and message.round == round_number}
    others = [message for message in recent if message.sender != player]

    def pick(*options: str) -> str:
        return rng.choice([option for option in options if option not in own] or list(options))

    for message in reversed([item for item in others if item.round == round_number]):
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
    player: Player, round_number: Round, recent: list[MessageDocument], rng: random.Random
) -> Player:
    scores = dict.fromkeys(PLAYERS, 0)
    endorsements: set[tuple[Round, Player, Player]] = set()
    contributions: set[tuple[Round, Player]] = set()
    for message in recent[-RECENT_MESSAGES:]:
        if message.sender == player:
            continue
        weight = 2 if message.round == round_number else 1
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
    highest = max(scores.values())
    return rng.choice([candidate for candidate in PLAYERS if scores[candidate] == highest])


class AICoordinator:
    def __init__(self, sessions: "SessionService") -> None:
        self._sessions = sessions
        self._rng = random.Random()
        self._tasks: set[asyncio.Task[None]] = set()

    def cancel_pending(self) -> list[asyncio.Task[None]]:
        current = asyncio.current_task()
        # A vote can advance the phase from inside its own task. Let that write finish.
        pending = [task for task in self._tasks if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        return pending

    def schedule(self, session: SessionDocument, round_number: Round | None) -> None:
        self.cancel_pending()
        if round_number is None or session.phase_deadline_at is None:
            return
        remaining = (session.phase_deadline_at - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            return
        players = [player for player in PLAYERS if session.config.role_for(player) != "human"]
        self._rng.shuffle(players)
        for position, player in enumerate(players):
            task = asyncio.create_task(self._participate(session, round_number, player, position, remaining))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _participate(
        self, session: SessionDocument, round_number: Round, player: Player, position: int, remaining: float
    ) -> None:
        session_id = str(session.id)
        try:
            if session.phase.endswith("_voting"):
                await asyncio.sleep(remaining * self._rng.uniform(0.25 + 0.18 * position, 0.40 + 0.18 * position))
                recent = await self._sessions.repository.recent_messages(session.id, RECENT_MESSAGES)
                await self._sessions.submit_vote(session_id, player, round_number, choose_vote(
                    player, round_number, recent, self._rng
                ))
                return

            start = asyncio.get_running_loop().time()
            fractions = (0.13 + 0.22 * position, 0.57 + 0.21 * position)
            sent = await self._sessions.repository.player_message_count(session.id, round_number, player)
            for fraction in fractions[sent:]:
                delay = remaining * (fraction + self._rng.uniform(-0.035, 0.035))
                await asyncio.sleep(max(0, start + delay - asyncio.get_running_loop().time()))
                recent = await self._sessions.repository.recent_messages(session.id, RECENT_MESSAGES)
                text = discussion_message(player, round_number, recent, self._rng)
                await self._sessions.send_chat(session_id, player, round_number, text)
        except ActionRejected:
            # A resumed vote may already exist, or the action may have missed its phase.
            return
        except PyMongoError:
            logger.warning("Scheduled participant action could not be saved")
