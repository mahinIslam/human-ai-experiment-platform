from datetime import datetime
from typing import Annotated, Literal

from bson import ObjectId
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt, StringConstraints

from .config import ExperimentConfig, ParticipantRole, Player

Round = Literal[1, 2]
TokenHash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
SessionId = Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
ChatText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=1000)]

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
    participant_type: ParticipantRole
    claimed_at: AwareDatetime | None = None
    token_hash: TokenHash | None = None


class MessageDocument(MongoDocument):
    session_id: ObjectId
    round: Round
    sender: Player
    text: ChatText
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
    demo_mode: bool
    players: tuple[Player, Player, Player] = ("A", "B", "C")


class PublicMessage(BaseModel):
    message_id: str
    round: Round
    sender: Player
    text: str
    created_at: AwareDatetime


class PublicResult(BaseModel):
    round_totals: list[RoundTotals]
    combined_totals: VoteTotals
    decision_maker: Player


class SessionSnapshot(PublicSession):
    messages: list[PublicMessage]
    result: PublicResult | None = None


class ParticipantSession(BaseModel):
    player: Player
    session: SessionSnapshot


class JoinResponse(ParticipantSession):
    token: str


class ReconnectResponse(ParticipantSession):
    voted_rounds: list[Round]


class ReconnectRequest(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class NewExperimentRequest(ReconnectRequest):
    session_id: SessionId


class RoundAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: SessionId
    round: int = Field(strict=True, ge=1, le=2)


class ChatAction(RoundAction):
    type: Literal["chat"]
    text: ChatText


class VoteAction(RoundAction):
    type: Literal["vote"]
    candidate: Player
