from datetime import datetime
from typing import Annotated, Literal

from bson import ObjectId
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt

from .config import ExperimentConfig, ParticipantType, Player

Round = Literal[1, 2]
TokenHash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]

Phase = Literal[
    "waiting",
    "round_1_discussion",
    "round_1_voting",
    "round_2_discussion",
    "round_2_voting",
    "results",
]


class SessionState(BaseModel):
    """Fields stored on a session for phase and WebSocket synchronization."""

    phase: Phase = "waiting"
    phase_deadline_at: datetime | None = None
    revision: int = Field(default=0, ge=0, strict=True)


class MongoDocument(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, populate_by_name=True)

    id: ObjectId = Field(default_factory=ObjectId, alias="_id")


class SessionDocument(MongoDocument, SessionState):
    config: ExperimentConfig
    created_at: AwareDatetime
    completed_at: AwareDatetime | None = None
    previous_session_id: ObjectId | None = None
    is_active: bool = True


class ParticipantDocument(MongoDocument):
    session_id: ObjectId
    player: Player
    participant_type: ParticipantType
    claimed_at: AwareDatetime | None = None
    token_hash: TokenHash | None = None


class MessageDocument(MongoDocument):
    session_id: ObjectId
    round: Round
    sender: Player
    text: str = Field(min_length=1)
    created_at: AwareDatetime


class VoteDocument(MongoDocument):
    session_id: ObjectId
    round: Round
    voter: Player
    candidate: Player | None
    recorded_at: AwareDatetime


class VoteTotals(BaseModel):
    A: NonNegativeInt
    B: NonNegativeInt
    C: NonNegativeInt


class RoundTotals(BaseModel):
    round: Round
    counts: VoteTotals


class ResultDocument(MongoDocument):
    # A result uses the session's ID, which also makes the result unique per session.
    id: ObjectId = Field(alias="_id")
    round_totals: list[RoundTotals] = Field(min_length=2, max_length=2)
    combined_totals: VoteTotals
    decision_maker: Player
    tied_players: list[Player] = Field(default_factory=list)
    calculated_at: AwareDatetime


class PublicSession(SessionState):
    session_id: str
    players: tuple[Player, Player, Player] = ("A", "B", "C")


class ParticipantSession(BaseModel):
    player: Player
    session: PublicSession


class JoinResponse(ParticipantSession):
    token: str


class ReconnectRequest(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
