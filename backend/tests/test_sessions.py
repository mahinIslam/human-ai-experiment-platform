import asyncio
import json
import os
import socket
import unittest
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

import uvicorn
from bson import ObjectId
from fastapi import FastAPI
from pymongo.errors import DuplicateKeyError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.config import ExperimentConfig
from app.database import create_client
from app.models import ResultDocument, VoteDocument
from app.repositories import ExperimentRepository
from app.sessions import InvalidParticipantToken, SessionFull, SessionService
from app.websocket_routes import router as websocket_router


def configuration(ai_slots="", **durations):
    return ExperimentConfig(
        slot_types={player: "ai" if player in ai_slots else "human" for player in "ABC"},
        **durations,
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
        self.addAsyncCleanup(self.service.close)

    async def test_creation_and_restart_preserve_session_and_slots(self):
        await self.service.initialize(configuration("AC"))
        first = await self.service.snapshot()
        joined = await self.service.join()
        slots = await self.repository.participants.find().sort("player").to_list()

        await self.service.close()
        restarted = SessionService(self.repository)
        self.addAsyncCleanup(restarted.close)
        await restarted.initialize(configuration())

        self.assertEqual(first.revision, 0)
        self.assertEqual(first.phase, "waiting")
        self.assertIsNone(first.phase_deadline_at)
        self.assertEqual(joined.session.phase, "round_1_discussion")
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
            final_slot = revision == len(human_slots)
            self.assertEqual(joined.session.revision, revision + int(final_slot))
            self.assertEqual(joined.session.phase, "round_1_discussion" if final_slot else "waiting")
        with self.assertRaises(SessionFull):
            await self.service.join()
        self.assertEqual((await self.service.snapshot()).revision, len(human_slots) + 1)

    async def test_concurrent_joins_cannot_claim_same_slot(self):
        await self.service.initialize(configuration("C"))
        outcomes = await asyncio.gather(
            *(self.service.join() for _ in range(8)), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(item, SessionFull) for item in outcomes), 6)
        joined = [item for item in outcomes if not isinstance(item, Exception)]
        self.assertEqual({item.player for item in joined}, {"A", "B"})
        self.assertEqual({item.session.revision for item in joined}, {1, 3})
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

    async def wait_for_phase(self, phase):
        async def poll():
            while True:
                session = await self.repository.active_session()
                if session.phase == phase:
                    return session
                await asyncio.sleep(0.02)

        return await asyncio.wait_for(poll(), timeout=3)

    async def test_server_deadlines_advance_entire_sequence_without_clients(self):
        await self.service.initialize(configuration("BC", discussion_seconds=1, voting_seconds=1))
        before_join = datetime.now(timezone.utc)
        joined = await self.service.join()
        self.assertEqual(joined.session.phase, "round_1_discussion")
        self.assertAlmostEqual(
            (joined.session.phase_deadline_at - before_join).total_seconds(), 1, delta=0.25
        )

        previous = joined.session
        for phase in ("round_1_voting", "round_2_discussion", "round_2_voting", "results"):
            session = await self.wait_for_phase(phase)
            self.assertEqual(session.revision, previous.revision + 1)
            if phase != "results":
                self.assertAlmostEqual(
                    (session.phase_deadline_at - previous.phase_deadline_at).total_seconds(), 1, delta=0.25
                )
            previous = session

        self.assertIsNone(session.phase_deadline_at)
        self.assertIsNotNone(session.completed_at)
        self.assertEqual((await self.service.reconnect(joined.token)).session.phase, "results")
        self.assertEqual(await self.repository.votes.count_documents({}), 0)
        self.assertEqual(await self.repository.results.count_documents({}), 0)

    async def test_concurrent_transition_rejects_stale_and_early_requests(self):
        await self.service.initialize(configuration("BC", discussion_seconds=1, voting_seconds=1))
        await self.service.join()
        discussing = await self.repository.active_session()
        self.assertFalse(await self.service.advance_phase(discussing, voting_complete=True))
        voting = await self.wait_for_phase("round_1_voting")
        self.assertFalse(await self.service.advance_phase(voting))
        outcomes = await asyncio.gather(
            *(self.service.advance_phase(voting, voting_complete=True) for _ in range(8))
        )
        self.assertEqual(sum(outcomes), 1)
        updated = await self.repository.active_session()
        self.assertEqual(updated.phase, "round_2_discussion")
        self.assertEqual(updated.revision, voting.revision + 1)
        self.assertFalse(await self.service.advance_phase(voting, voting_complete=True))
        round_two = await self.wait_for_phase("round_2_voting")
        self.assertEqual(round_two.revision, updated.revision + 1)

    async def websocket_url(self):
        app = FastAPI()
        app.state.sessions = self.service
        app.include_router(websocket_router)
        sock = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(sock.close)
        url = f"ws://127.0.0.1:{sock.getsockname()[1]}/ws"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def stop():
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)

        self.addAsyncCleanup(stop)

        async def started():
            while not server.started:
                if task.done():
                    task.result()
                    self.fail("WebSocket test server exited before startup")
                await asyncio.sleep(0.01)

        await asyncio.wait_for(started(), timeout=3)
        return url

    async def read_ws_snapshot(self, ws, player, phase):
        event = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
        self.assertEqual(set(event), {"type", "player", "session"})
        self.assertEqual(event["type"], "session_snapshot")
        self.assertEqual(event["player"], player)
        state = event["session"]
        self.assertEqual(set(state), {"session_id", "phase", "phase_deadline_at", "revision", "players"})
        self.assertEqual(state["players"], ["A", "B", "C"])
        self.assertEqual(state["phase"], phase)
        return state

    async def test_websocket_rejects_bad_authentication_without_sending_state(self):
        await self.service.initialize(configuration())
        url = await self.websocket_url()
        for message in (b"{}", "{invalid", json.dumps({"type": "authenticate", "token": "x" * 43})):
            async with connect(url) as ws:
                await ws.send(message)
                with self.assertRaises(ConnectionClosed) as error:
                    await asyncio.wait_for(ws.recv(), timeout=2)
                self.assertEqual(error.exception.rcvd.code, 1008)

    async def test_websocket_replacement_reconnect_and_synchronized_snapshots(self):
        await self.service.initialize(configuration("C", discussion_seconds=1, voting_seconds=1))
        url = await self.websocket_url()
        first = await self.service.join()
        auth = json.dumps({"type": "authenticate", "token": first.token})
        async with connect(url) as stale, connect(url) as current:
            await stale.send(auth)
            waiting = await self.read_ws_snapshot(stale, "A", "waiting")
            await current.send(auth)
            self.assertEqual(await self.read_ws_snapshot(current, "A", "waiting"), waiting)
            with self.assertRaises(ConnectionClosed) as error:
                await asyncio.wait_for(stale.recv(), timeout=2)
            self.assertEqual(error.exception.rcvd.code, 4001)

            second = await self.service.join()
            started = await self.read_ws_snapshot(current, "A", "round_1_discussion")
            self.assertGreater(started["revision"], waiting["revision"])
            async with connect(url) as other:
                await other.send(json.dumps({"type": "authenticate", "token": second.token}))
                self.assertEqual(await self.read_ws_snapshot(other, "B", "round_1_discussion"), started)
                voting = await self.read_ws_snapshot(current, "A", "round_1_voting")
                self.assertEqual(await self.read_ws_snapshot(other, "B", "round_1_voting"), voting)
                self.assertEqual(voting["revision"], started["revision"] + 1)

        await self.wait_for_phase("round_2_discussion")
        async with connect(url) as reconnected:
            await reconnected.send(auth)
            latest = await self.read_ws_snapshot(reconnected, "A", "round_2_discussion")
            self.assertGreater(latest["revision"], voting["revision"])
        self.assertEqual(await self.repository.participants.count_documents({"claimed_at": {"$ne": None}}), 3)
