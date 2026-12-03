from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import CollectionInvalid, DuplicateKeyError, OperationFailure

from .config import Player
from .models import BallotRound, MessageDocument, ParticipantDocument, Phase, ResultDocument, Round, SessionDocument, VoteDocument


class ExperimentRepository:
    def __init__(self, database: AsyncDatabase):
        self.sessions = database["sessions"]
        self.participants = database["participants"]
        self.messages = database["messages"]
        self.votes = database["votes"]
        self.results = database["results"]

    async def ensure_indexes(self) -> None:
        # Older normal sessions did not persist the demo flag. Include them in
        # the new partial index before retiring the legacy global constraint.
        await self.sessions.update_many(
            {"config.demo_mode": {"$exists": False}}, {"$set": {"config.demo_mode": False}}
        )
        await self.sessions.create_index(
            [("is_active", 1), ("config.demo_mode", 1)], unique=True,
            partialFilterExpression={"is_active": True, "config.demo_mode": False},
        )
        try:
            await self.sessions.drop_index("is_active_1")
        except OperationFailure as error:
            if error.code != 27:  # IndexNotFound
                raise
        await self.sessions.create_index("previous_session_id", unique=True, sparse=True)
        await self.participants.create_index([("session_id", 1), ("player", 1)], unique=True)
        await self.participants.create_index("token_hash", unique=True, sparse=True)
        await self.messages.create_index(
            [("session_id", 1), ("round", 1), ("created_at", 1), ("_id", 1)]
        )
        await self.votes.create_index([("session_id", 1), ("round", 1), ("voter", 1)], unique=True)
        # MongoDB supplies the unique _id index when the results collection is created.
        try:
            await self.results.database.create_collection(self.results.name)
        except CollectionInvalid:
            pass

    async def active_session(self) -> SessionDocument | None:
        document = await self.sessions.find_one({"is_active": True, "config.demo_mode": False})
        return SessionDocument.model_validate(document) if document else None

    async def session_by_id(self, session_id: ObjectId) -> SessionDocument | None:
        document = await self.sessions.find_one({"_id": session_id})
        return SessionDocument.model_validate(document) if document else None

    async def successor(self, session_id: ObjectId) -> SessionDocument | None:
        document = await self.sessions.find_one({"previous_session_id": session_id})
        return SessionDocument.model_validate(document) if document else None

    async def pending_successor(self) -> SessionDocument | None:
        document = await self.sessions.find_one(
            {"is_active": False, "config.demo_mode": False, "previous_session_id": {"$exists": True},
             "phase": "waiting", "abandoned_at": None}
        )
        return SessionDocument.model_validate(document) if document else None

    async def prepare_successor(self, session: SessionDocument) -> SessionDocument:
        document = await self.sessions.find_one_and_update(
            {"previous_session_id": session.previous_session_id},
            {"$setOnInsert": session.model_dump(by_alias=True)},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return SessionDocument.model_validate(document)

    async def archive_session(self, session_id: ObjectId) -> None:
        await self.sessions.update_one(
            {"_id": session_id, "phase": "results", "is_active": True},
            {"$set": {"is_active": False}},
        )

    async def abandon_session(self, session_id: ObjectId, now: datetime) -> None:
        await self.sessions.update_one(
            {"_id": session_id, "is_active": True},
            {"$set": {"is_active": False, "abandoned_at": now}},
        )

    async def touch_participant_activity(self, session_id: ObjectId, now: datetime) -> None:
        await self.sessions.update_one(
            {"_id": session_id, "is_active": True}, {"$max": {"last_human_activity_at": now}}
        )

    async def has_joined_human(self, session_id: ObjectId) -> bool:
        return await self.participants.count_documents(
            {"session_id": session_id, "participant_type": "human", "claimed_at": {"$ne": None}}
        ) > 0

    async def activate_successor(self, session: SessionDocument) -> SessionDocument:
        document = await self.sessions.find_one_and_update(
            {"_id": session.id, "phase": "waiting"},
            {"$set": {"is_active": True}},
            return_document=ReturnDocument.AFTER,
        )
        return SessionDocument.model_validate(document)

    async def get_or_create_session(self, session: SessionDocument) -> SessionDocument:
        fields = session.model_dump(by_alias=True)
        if session.previous_session_id is None:
            fields.pop("previous_session_id")
        if session.config.demo_mode:
            await self.sessions.insert_one(fields)
            return session
        document = await self.sessions.find_one_and_update(
            {"is_active": True, "config.demo_mode": False},
            {"$setOnInsert": fields},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return SessionDocument.model_validate(document)

    async def ensure_slot(self, participant: ParticipantDocument) -> None:
        await self.participants.update_one(
            {"session_id": participant.session_id, "player": participant.player},
            {"$setOnInsert": participant.model_dump(by_alias=True, exclude={"token_hash"})},
            upsert=True,
        )

    async def open_human_slot(self, session_id: ObjectId) -> ParticipantDocument | None:
        document = await self.participants.find_one(
            {"session_id": session_id, "participant_type": "human", "claimed_at": None},
            sort=[("player", 1)],
        )
        return ParticipantDocument.model_validate(document) if document else None

    async def increment_revision(self, session_id: ObjectId) -> SessionDocument:
        document = await self.sessions.find_one_and_update(
            {"_id": session_id},
            {"$inc": {"revision": 1}},
            return_document=ReturnDocument.AFTER,
        )
        return SessionDocument.model_validate(document)

    async def transition_phase(
        self, expected: SessionDocument, next_phase: Phase, deadline: datetime | None, now: datetime,
        *, tie_break_candidates: list[Player] | None = None,
    ) -> SessionDocument | None:
        document = await self.sessions.find_one_and_update(
            {
                "_id": expected.id,
                "is_active": True,
                "phase": expected.phase,
                "phase_deadline_at": expected.phase_deadline_at,
            },
            {
                "$set": {
                    "phase": next_phase,
                    "phase_deadline_at": deadline,
                    "completed_at": now if next_phase == "results" else None,
                    "tie_break_candidates": tie_break_candidates or expected.tie_break_candidates,
                },
                "$inc": {"revision": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        return SessionDocument.model_validate(document) if document else None

    async def claim_slot(self, slot_id: ObjectId, token_hash: str, now: datetime) -> bool:
        result = await self.participants.update_one(
            {"_id": slot_id, "participant_type": "human", "claimed_at": None},
            {"$set": {"token_hash": token_hash, "claimed_at": now}},
        )
        return result.modified_count == 1

    async def find_participant(self, token_hash: str) -> ParticipantDocument | None:
        document = await self.participants.find_one(
            {"token_hash": token_hash, "participant_type": "human"}
        )
        return ParticipantDocument.model_validate(document) if document else None

    async def is_claimed(self, session_id: ObjectId, player: Player) -> bool:
        document = await self.participants.find_one(
            {"session_id": session_id, "player": player, "claimed_at": {"$ne": None}},
            projection={"_id": 1},
        )
        return document is not None

    async def add_message(self, message: MessageDocument) -> None:
        await self.messages.insert_one(message.model_dump(by_alias=True, exclude_none=True))

    async def chat_history(self, session_id: ObjectId) -> list[MessageDocument]:
        documents = await self.messages.find({"session_id": session_id}).sort(
            [("round", 1), ("created_at", 1), ("_id", 1)]
        ).to_list()
        return [MessageDocument.model_validate(document) for document in documents]

    async def recent_messages(self, session_id: ObjectId, limit: int) -> list[MessageDocument]:
        documents = await self.messages.find({"session_id": session_id}).sort(
            [("round", -1), ("created_at", -1), ("_id", -1)]
        ).limit(limit).to_list()
        return [MessageDocument.model_validate(document) for document in reversed(documents)]

    async def player_message_count(self, session_id: ObjectId, round_number: Round, player: Player) -> int:
        return await self.messages.count_documents({"session_id": session_id, "round": round_number, "sender": player})

    async def insert_vote(self, vote: VoteDocument) -> bool:
        try:
            await self.votes.insert_one(vote.model_dump(by_alias=True))
        except DuplicateKeyError:
            # A legacy deadline may have created an abstention before a failed phase change.
            replaced = await self.votes.update_one(
                {"session_id": vote.session_id, "round": vote.round, "voter": vote.voter, "candidate": None},
                {"$set": {"candidate": vote.candidate, "recorded_at": vote.recorded_at}},
            )
            return replaced.modified_count == 1
        return True

    async def round_has_all_votes(self, session_id: ObjectId, round_number: BallotRound) -> bool:
        count = await self.votes.count_documents(
            {"session_id": session_id, "round": round_number, "candidate": {"$ne": None}}
        )
        return count == 3

    async def submitted_votes(self, session_id: ObjectId) -> list[VoteDocument]:
        documents = await self.votes.find({"session_id": session_id, "candidate": {"$ne": None}}).to_list()
        return [VoteDocument.model_validate(document) for document in documents]

    async def voted_rounds(self, session_id: ObjectId, player: Player) -> list[BallotRound]:
        documents = await self.votes.find(
            {"session_id": session_id, "voter": player, "candidate": {"$ne": None}},
            projection={"round": 1, "_id": 0},
        ).sort("round").to_list()
        return [document["round"] for document in documents]

    async def final_result(self, session_id: ObjectId) -> ResultDocument | None:
        document = await self.results.find_one({"_id": session_id})
        return ResultDocument.model_validate(document) if document else None

    async def save_result(self, result: ResultDocument) -> None:
        await self.results.update_one(
            {"_id": result.id}, {"$setOnInsert": result.model_dump(by_alias=True)}, upsert=True
        )
