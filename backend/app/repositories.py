from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import CollectionInvalid

from .models import ParticipantDocument, Phase, SessionDocument


class ExperimentRepository:
    def __init__(self, database: AsyncDatabase):
        self.sessions = database["sessions"]
        self.participants = database["participants"]
        self.messages = database["messages"]
        self.votes = database["votes"]
        self.results = database["results"]

    async def ensure_indexes(self) -> None:
        await self.sessions.create_index(
            "is_active", unique=True, partialFilterExpression={"is_active": True}
        )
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
        document = await self.sessions.find_one({"is_active": True})
        return SessionDocument.model_validate(document) if document else None

    async def get_or_create_session(self, session: SessionDocument) -> SessionDocument:
        fields = session.model_dump(by_alias=True)
        if session.previous_session_id is None:
            fields.pop("previous_session_id")
        document = await self.sessions.find_one_and_update(
            {"is_active": True},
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
        self, expected: SessionDocument, next_phase: Phase, deadline: datetime | None, now: datetime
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

    async def find_participant(self, session_id: ObjectId, token_hash: str) -> ParticipantDocument | None:
        document = await self.participants.find_one(
            {"session_id": session_id, "token_hash": token_hash, "participant_type": "human"}
        )
        return ParticipantDocument.model_validate(document) if document else None
