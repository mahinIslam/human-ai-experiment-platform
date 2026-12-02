import asyncio
import os
import unittest
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.config import ExperimentConfig
from app.database import create_client
from app.models import ResultDocument, VoteDocument
from app.repositories import ExperimentRepository
from app.sessions import InvalidParticipantToken, SessionFull, SessionService


def configuration(ai_slots=""):
    return ExperimentConfig(
        slot_types={player: "ai" if player in ai_slots else "human" for player in "ABC"}
    )


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        uri = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017/experiment")
        self.client = create_client(uri)
        self.addAsyncCleanup(self.client.close)
        self.database = self.client[f"experiment_test_{uuid4().hex}"]
        self.addAsyncCleanup(self.client.drop_database, self.database.name)
        self.repository = ExperimentRepository(self.database)
        self.service = SessionService(self.repository)

    async def test_creation_and_restart_preserve_session_and_slots(self):
        await self.service.initialize(configuration("AC"))
        first = await self.service.snapshot()
        joined = await self.service.join()
        slots = await self.repository.participants.find().sort("player").to_list()

        restarted = SessionService(self.repository)
        await restarted.initialize(configuration())

        self.assertEqual(first.revision, 0)
        self.assertEqual(first.phase, "waiting")
        self.assertIsNone(first.phase_deadline_at)
        self.assertEqual((await restarted.snapshot()), joined.session)
        self.assertEqual((await restarted.reconnect(joined.token)).player, "B")
        self.assertEqual(await self.repository.sessions.count_documents({}), 1)
        self.assertEqual(await self.repository.participants.find().sort("player").to_list(), slots)
        self.assertEqual((await self.repository.active_session()).config, configuration("AC"))

    async def test_three_humans_join_in_stable_order(self):
        await self.assert_configuration("", "ABC")

    async def test_two_humans_and_one_ai(self):
        await self.assert_configuration("B", "AC")

    async def test_one_human_and_two_ai(self):
        await self.assert_configuration("AC", "B")

    async def assert_configuration(self, ai_slots, human_slots):
        config = configuration(ai_slots)
        await self.service.initialize(config)
        slots = await self.repository.participants.find().sort("player").to_list()
        self.assertEqual([slot["player"] for slot in slots], list("ABC"))
        for slot in slots:
            player = slot["player"]
            self.assertEqual(slot["participant_type"], config.slot_types[player])
            self.assertEqual(slot["claimed_at"] is not None, player in ai_slots)
            self.assertNotIn("token_hash", slot)

        for revision, player in enumerate(human_slots, start=1):
            joined = await self.service.join()
            self.assertEqual(joined.player, player)
            self.assertEqual(joined.session.revision, revision)
        with self.assertRaises(SessionFull):
            await self.service.join()
        self.assertEqual((await self.service.snapshot()).revision, len(human_slots))

    async def test_concurrent_joins_cannot_claim_same_slot(self):
        await self.service.initialize(configuration("C"))
        outcomes = await asyncio.gather(
            *(self.service.join() for _ in range(8)), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(item, SessionFull) for item in outcomes), 6)
        joined = [item for item in outcomes if not isinstance(item, Exception)]
        self.assertEqual({item.player for item in joined}, {"A", "B"})
        self.assertEqual({item.session.revision for item in joined}, {1, 2})
        self.assertEqual(len({item.token for item in joined}), 2)

    async def test_reconnection_is_read_only_and_responses_are_anonymous(self):
        await self.service.initialize(configuration("BC"))
        joined = await self.service.join()
        stored = await self.repository.participants.find_one({"player": "A"})
        self.assertEqual(stored["token_hash"], sha256(joined.token.encode()).hexdigest())
        self.assertNotIn(joined.token, str(stored))
        for _ in range(2):
            returning = await self.service.reconnect(joined.token)
            self.assertEqual(returning.player, joined.player)
            self.assertEqual(returning.session, joined.session)
        with self.assertRaises(InvalidParticipantToken):
            await self.service.reconnect("x" * 43)
        self.assertEqual(await self.repository.participants.count_documents({}), 3)
        public = (await self.service.snapshot()).model_dump()
        self.assertEqual(set(public), {"session_id", "phase", "phase_deadline_at", "revision", "players"})
        self.assertEqual(public["players"], ("A", "B", "C"))
        self.assertEqual(set(joined.model_dump()), {"player", "session", "token"})
        self.assertEqual(set(returning.model_dump()), {"player", "session"})

    async def test_mongodb_enforces_unique_session_slot_vote_and_result(self):
        await self.service.initialize(configuration())
        self.assertEqual(
            set(await self.database.list_collection_names()),
            {"sessions", "participants", "messages", "votes", "results"},
        )
        session = await self.repository.active_session()
        fields = session.model_dump(by_alias=True, exclude={"previous_session_id"})
        with self.assertRaises(DuplicateKeyError):
            await self.repository.sessions.insert_one({**fields, "_id": ObjectId()})
        successor = {**fields, "is_active": False, "previous_session_id": session.id}
        await self.repository.sessions.insert_one({**successor, "_id": ObjectId()})
        with self.assertRaises(DuplicateKeyError):
            await self.repository.sessions.insert_one({**successor, "_id": ObjectId()})
        slot = await self.repository.participants.find_one({"player": "A"})
        with self.assertRaises(DuplicateKeyError):
            await self.repository.participants.insert_one({**slot, "_id": ObjectId()})
        joined = await self.service.join()
        token_hash = sha256(joined.token.encode()).hexdigest()
        with self.assertRaises(DuplicateKeyError):
            await self.repository.participants.update_one(
                {"player": "B"}, {"$set": {"token_hash": token_hash}}
            )

        now = datetime.now(timezone.utc)
        vote = VoteDocument(session_id=session.id, round=1, voter="A", candidate="A", recorded_at=now)
        await self.repository.votes.insert_one(vote.model_dump(by_alias=True))
        with self.assertRaises(DuplicateKeyError):
            await self.repository.votes.insert_one(
                {**vote.model_dump(by_alias=True), "_id": ObjectId(), "candidate": None}
            )
        totals = {"A": 1, "B": 0, "C": 0}
        result = ResultDocument.model_validate(
            {
                "_id": session.id,
                "round_totals": [
                    {"round": 1, "counts": totals},
                    {"round": 2, "counts": dict.fromkeys("ABC", 0)},
                ],
                "combined_totals": totals,
                "decision_maker": "A",
                "calculated_at": now,
            }
        )
        await self.repository.results.insert_one(result.model_dump(by_alias=True))
        with self.assertRaises(DuplicateKeyError):
            await self.repository.results.insert_one(result.model_dump(by_alias=True))
