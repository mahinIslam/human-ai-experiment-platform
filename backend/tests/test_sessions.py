import asyncio
import json
import os
import socket
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4
from unittest.mock import patch

import uvicorn
from bson import ObjectId
from fastapi import FastAPI
from pymongo.errors import DuplicateKeyError, PyMongoError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.config import ExperimentConfig
from app.database import create_client
from app.models import ResultDocument, SessionDocument, VoteDocument
from app.repositories import ExperimentRepository
from app.sessions import ActionRejected, InvalidParticipantToken, RECOVERY_GRACE, SessionFull, SessionService
from app.scoring import calculate_result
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
        restored = await restarted.reconnect(joined.token)
        self.assertEqual(restored.session, joined.session)
        self.assertEqual(restored.player, "B")
        self.assertEqual(
            (await restarted.snapshot()).model_dump(),
            restored.session.model_dump(exclude={"messages", "result"}),
        )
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
        self.assertEqual(set(public), {"session_id", "demo_mode", "phase", "phase_deadline_at", "revision", "players", "tie_break_candidates"})
        self.assertEqual(public["players"], ("A", "B", "C"))
        self.assertEqual(set(joined.model_dump()), {"player", "session", "token"})
        self.assertEqual(set(returning.model_dump()), {"player", "session", "voted_rounds"})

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

    async def test_discussion_deadlines_do_not_expire_voting(self):
        await self.service.initialize(configuration(discussion_seconds=1, voting_seconds=1))
        before_join = datetime.now(timezone.utc)
        for _ in range(3):
            joined = await self.service.join()
        self.assertEqual(joined.session.phase, "round_1_discussion")
        self.assertAlmostEqual(
            (joined.session.phase_deadline_at - before_join).total_seconds(), 1, delta=0.25
        )

        voting = await self.wait_for_phase("round_1_voting")
        self.assertIsNone(voting.phase_deadline_at)
        self.assertFalse(self.service._timers)
        await asyncio.sleep(1.05)
        self.assertEqual((await self.service.reconnect(joined.token)).session.phase, "round_1_voting")
        self.assertEqual(await self.repository.votes.count_documents({}), 0)
        for number in (1, 2):
            voting = await self.wait_for_phase(f"round_{number}_voting")
            self.assertIsNone(voting.phase_deadline_at)
            await self.cast_round(str(voting.id), number, "BBB")
        self.assertEqual((await self.service.snapshot()).phase, "results")
        self.assertEqual(await self.repository.votes.count_documents({"candidate": None}), 0)

    async def test_concurrent_transition_rejects_stale_and_early_requests(self):
        await self.service.initialize(configuration(discussion_seconds=1, voting_seconds=1))
        for _ in range(3):
            await self.service.join()
        discussing = await self.repository.active_session()
        self.assertFalse(await self.service.advance_phase(discussing))
        voting = await self.wait_for_phase("round_1_voting")
        self.assertFalse(await self.service.advance_phase(voting))
        await self.service.submit_vote(str(voting.id), "A", 1, "A")
        await self.service.submit_vote(str(voting.id), "B", 1, "A")
        outcomes = await asyncio.gather(
            *(self.service.submit_vote(str(voting.id), "C", 1, "B") for _ in range(8)),
            return_exceptions=True,
        )
        self.assertEqual(outcomes.count(None), 1)
        self.assertTrue(all(isinstance(outcome, ActionRejected) for outcome in outcomes if outcome is not None))
        updated = await self.repository.active_session()
        self.assertEqual(updated.phase, "round_2_discussion")
        self.assertEqual(updated.revision, voting.revision + 1)
        self.assertFalse(await self.service.advance_phase(voting))
        round_two = await self.wait_for_phase("round_2_voting")
        self.assertEqual(round_two.revision, updated.revision + 1)

    async def websocket_url(self, origins=()):
        app = FastAPI()
        app.state.sessions = self.service
        app.state.allowed_origins = origins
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
        self.assertEqual(set(event), {"type", "player", "session", "server_time_ms"})
        self.assertIsInstance(event["server_time_ms"], int)
        self.assertEqual(event["type"], "session_snapshot")
        self.assertEqual(event["player"], player)
        state = event["session"]
        self.assertEqual(
            set(state), {"session_id", "demo_mode", "phase", "phase_deadline_at", "revision", "players", "tie_break_candidates", "messages", "result"}
        )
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

    async def test_websocket_origin_allowlist(self):
        await self.service.initialize(configuration())
        joined = await self.service.join()
        origin = "https://mahinislam.github.io"
        url = await self.websocket_url([origin])
        for rejected in (None, "https://example.org"):
            with self.assertRaises(InvalidStatus) as error:
                await connect(url, origin=rejected)
            self.assertEqual(error.exception.response.status_code, 403)
        async with connect(url, origin=origin) as ws:
            await ws.send(json.dumps({"type": "authenticate", "token": joined.token}))
            await self.read_ws_snapshot(ws, "A", "waiting")

    async def test_websocket_replacement_reconnect_and_synchronized_snapshots(self):
        await self.service.initialize(configuration(discussion_seconds=1, voting_seconds=1))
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
            await self.read_ws_snapshot(current, "A", "waiting")
            await self.service.join()
            started = await self.read_ws_snapshot(current, "A", "round_1_discussion")
            self.assertGreater(started["revision"], waiting["revision"])
            async with connect(url) as other:
                await other.send(json.dumps({"type": "authenticate", "token": second.token}))
                self.assertEqual(await self.read_ws_snapshot(other, "B", "round_1_discussion"), started)
                voting = await self.read_ws_snapshot(current, "A", "round_1_voting")
                self.assertEqual(await self.read_ws_snapshot(other, "B", "round_1_voting"), voting)
                self.assertEqual(voting["revision"], started["revision"] + 1)

        await self.cast_round(first.session.session_id, 1, "BBB")
        await self.wait_for_phase("round_2_discussion")
        async with connect(url) as reconnected:
            await reconnected.send(auth)
            latest = await self.read_ws_snapshot(reconnected, "A", "round_2_discussion")
            self.assertGreater(latest["revision"], voting["revision"])
        self.assertEqual(await self.repository.participants.count_documents({"claimed_at": {"$ne": None}}), 3)

    async def expire_now(self):
        session = await self.repository.active_session()
        await self.repository.sessions.update_one(
            {"_id": session.id},
            {"$set": {"phase_deadline_at": datetime.now(timezone.utc) - timedelta(seconds=1)}},
        )
        return await self.repository.active_session()

    async def cast_round(self, session_id, number, candidates):
        for player, candidate in zip("ABC", candidates, strict=True):
            await self.service.submit_vote(session_id, player, number, candidate)

    async def test_chat_validation_broadcast_and_history(self):
        await self.service.initialize(configuration("C"))
        first = await self.service.join()
        second = await self.service.join()
        session_id = first.session.session_id
        url = await self.websocket_url()
        async with connect(url) as sender, connect(url) as receiver:
            for ws, joined in ((sender, first), (receiver, second)):
                await ws.send(json.dumps({"type": "authenticate", "token": joined.token}))
                await self.read_ws_snapshot(ws, joined.player, "round_1_discussion")
            for text in ("   ", "a" * 1001, 123):
                await sender.send(json.dumps({"type": "chat", "session_id": session_id, "round": 1, "text": text}))
                error = json.loads(await asyncio.wait_for(sender.recv(), timeout=2))
                self.assertEqual(error["code"], "invalid_action")
            await sender.send(json.dumps({"type": "chat", "session_id": session_id, "round": 1, "text": "  Hello  "}))
            updated = await self.read_ws_snapshot(sender, "A", "round_1_discussion")
            self.assertEqual(await self.read_ws_snapshot(receiver, "B", "round_1_discussion"), updated)
            self.assertEqual(updated["revision"], second.session.revision + 1)
            self.assertEqual(len(updated["messages"]), 1)
            message = updated["messages"][0]
            self.assertEqual((message["text"], message["sender"], message["round"]), ("Hello", "A", 1))
            self.assertIsNone(updated["result"])
            await self.expire_now()
            await sender.send(json.dumps({"type": "chat", "session_id": session_id, "round": 1, "text": "Late"}))
            error = json.loads(await asyncio.wait_for(sender.recv(), timeout=2))
            self.assertEqual(error["code"], "deadline_passed")

        self.assertEqual(await self.repository.messages.count_documents({}), 1)
        restored = await self.service.reconnect(first.token)
        self.assertEqual(restored.session.messages[0].model_dump(mode="json"), message)
        self.assertNotIn("messages", (await self.service.snapshot()).model_dump())

    async def test_vote_validation_and_only_the_voter_receives_an_ack(self):
        await self.service.initialize(configuration("C"))
        first = await self.service.join()
        second = await self.service.join()
        session_id = first.session.session_id
        with self.assertRaisesRegex(ActionRejected, "current phase"):
            await self.service.submit_vote(session_id, "A", 1, "A")
        await self.service.advance_phase(await self.expire_now())
        url = await self.websocket_url()
        async with connect(url) as voter, connect(url) as observer:
            for ws, joined in ((voter, first), (observer, second)):
                await ws.send(json.dumps({"type": "authenticate", "token": joined.token}))
                state = await self.read_ws_snapshot(ws, joined.player, "round_1_voting")
                self.assertIsNone(state["result"])
            command = {"type": "vote", "session_id": session_id, "round": 1, "candidate": "A"}
            for override, code in (
                ({"candidate": "D"}, "invalid_action"),
                ({"session_id": "0" * 24}, "wrong_session"),
                ({"round": 2}, "wrong_phase"),
                ({"voter": "B"}, "invalid_action"),
            ):
                await voter.send(json.dumps({**command, **override}))
                self.assertEqual(json.loads(await asyncio.wait_for(voter.recv(), timeout=2))["code"], code)
            await voter.send(json.dumps(command))
            self.assertEqual(
                json.loads(await asyncio.wait_for(voter.recv(), timeout=2)),
                {"type": "vote_accepted", "round": 1},
            )
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(observer.recv(), timeout=0.1)
            self.assertEqual((await self.service.reconnect(first.token)).voted_rounds, [1])
            self.assertEqual((await self.service.reconnect(second.token)).voted_rounds, [])
            await voter.send(json.dumps({**command, "candidate": "C"}))
            self.assertEqual(json.loads(await asyncio.wait_for(voter.recv(), timeout=2))["code"], "duplicate_vote")
            self.assertIsNone((await self.service.snapshot()).phase_deadline_at)
            await observer.send(json.dumps(command))
            self.assertEqual(json.loads(await asyncio.wait_for(observer.recv(), timeout=2))["type"], "vote_accepted")
        self.assertEqual((await self.repository.votes.find_one({"voter": "A"}))["candidate"], "A")

    async def test_second_round_preference_persistence_and_concurrent_restart(self):
        await self.service.initialize(configuration("C"))
        first = await self.service.join()
        second = await self.service.join()
        session_id = first.session.session_id
        with self.assertRaises(ActionRejected):
            await self.service.start_new(ObjectId(session_id), first.token)
        await self.service.send_chat(session_id, "A", 1, "Keep this in the archive")
        await self.service.advance_phase(await self.expire_now())
        await self.cast_round(session_id, 1, "AAB")
        self.assertIsNone((await self.service.reconnect(first.token)).session.result)
        await self.service.advance_phase(await self.expire_now())
        await self.cast_round(session_id, 2, "BBA")
        stored = await self.repository.final_result(ObjectId(session_id))
        self.assertEqual(stored.method, "second_round")
        self.assertEqual(stored.combined_totals.model_dump(), {"A": 3, "B": 3, "C": 0})

        with patch("app.sessions.calculate_result", side_effect=AssertionError("Winner was recalculated")):
            self.assertEqual((await self.service.reconnect(first.token)).session.result.decision_maker, "B")
            connection = await self.service.connect(first.token)
            final = connection.updates.get_nowait()

        self.assertEqual(set(final.result.model_dump()), {
            "round_totals", "combined_totals", "decision_maker", "method", "rationale", "peer_support", "tie_break_totals",
        })
        self.assertEqual(
            [row.counts.model_dump() for row in final.result.round_totals],
            [{"A": 2, "B": 1, "C": 0}, {"A": 1, "B": 2, "C": 0}],
        )
        successors = await asyncio.gather(
            self.service.start_new(ObjectId(session_id), first.token),
            self.service.start_new(ObjectId(session_id), second.token),
        )
        self.assertEqual(successors[0], successors[1])
        self.assertEqual(successors[0].phase, "waiting")
        self.assertNotEqual(successors[0].session_id, session_id)
        self.assertEqual(connection.updates.get_nowait().session, successors[0])
        self.assertEqual(await self.repository.sessions.count_documents({"is_active": True}), 1)
        self.assertEqual(await self.repository.sessions.count_documents({}), 2)
        self.assertEqual(await self.repository.participants.count_documents({}), 6)
        self.assertEqual(await self.repository.messages.count_documents({}), 1)
        self.assertEqual(await self.repository.votes.count_documents({}), 6)
        self.assertEqual(await self.repository.final_result(ObjectId(session_id)), stored)
        with self.assertRaises(InvalidParticipantToken):
            await self.service.reconnect(first.token)
        self.assertEqual((await self.service.join()).player, "A")

    def test_scoring_equal_round_weight_and_clear_winner(self):
        session_id = ObjectId()
        now = datetime.now(timezone.utc)
        votes = [
            VoteDocument(session_id=session_id, round=1, voter="A", candidate="B", recorded_at=now),
            VoteDocument(session_id=session_id, round=2, voter="B", candidate="B", recorded_at=now),
            VoteDocument(session_id=session_id, round=2, voter="C", candidate="A", recorded_at=now),
        ]
        result = calculate_result(session_id, votes, now)
        self.assertEqual(result.method, "combined")
        self.assertEqual(result.decision_maker, "B")
        self.assertEqual(result.combined_totals.model_dump(), {"A": 1, "B": 2, "C": 0})

    def test_scoring_peer_support_and_unresolved_tie_are_deterministic(self):
        sid = ObjectId()
        now = datetime.now(timezone.utc)

        def score(*rounds):
            ballots = [
                VoteDocument(session_id=sid, round=number, voter=player, candidate=candidate, recorded_at=now)
                for number, choices in enumerate(rounds, start=1)
                for player, candidate in zip("ABC", choices, strict=True)
            ]
            result = calculate_result(sid, ballots, now)
            self.assertEqual(result, calculate_result(sid, list(reversed(ballots)), now))
            return result

        peer = score("ACB", "BAC")
        self.assertEqual((peer.method, peer.decision_maker), ("peer_support", "B"))
        self.assertEqual(peer.peer_support.model_dump(), {"A": 1, "B": 2, "C": 1})
        unresolved = score("ABC", "BCA", "ABC")
        self.assertEqual((unresolved.method, unresolved.decision_maker), ("unresolved", None))
        self.assertEqual(unresolved.tie_break_totals.model_dump(), {"A": 1, "B": 1, "C": 1})

    async def test_tie_break_is_untimed_restricted_and_restorable(self):
        await self.service.initialize(configuration())
        joined = [await self.service.join() for _ in range(3)]
        sid = joined[0].session.session_id
        await self.service.advance_phase(await self.expire_now())
        await self.cast_round(sid, 1, "ABC")
        await self.service.advance_phase(await self.expire_now())
        await self.cast_round(sid, 2, "ACB")
        pending = await self.service.reconnect(joined[0].token)
        self.assertEqual(pending.session.phase, "tie_break_voting")
        self.assertIsNone(pending.session.result)
        self.assertIsNone(pending.session.phase_deadline_at)
        self.assertEqual(pending.session.tie_break_candidates, ["B", "C"])
        self.assertIsNone(await self.repository.final_result(ObjectId(sid)))
        with self.assertRaisesRegex(ActionRejected, "eligible"):
            await self.service.submit_vote(sid, "A", 3, "A")
        await self.service.submit_vote(sid, "A", 3, "B")
        self.assertEqual((await self.service.reconnect(joined[0].token)).voted_rounds, [1, 2, 3])
        await self.service.submit_vote(sid, "B", 3, "C")
        waiting = await self.service.reconnect(joined[1].token)
        self.assertEqual(waiting.session.phase, "tie_break_voting")
        self.assertEqual(waiting.voted_rounds, [1, 2, 3])
        self.assertIsNone(await self.repository.final_result(ObjectId(sid)))
        with self.assertRaisesRegex(ActionRejected, "already recorded"):
            await self.service.submit_vote(sid, "B", 3, "B")
        await self.service.submit_vote(sid, "C", 3, "B")
        final = (await self.service.reconnect(joined[2].token)).session.result
        self.assertEqual((final.method, final.decision_maker), ("tie_break", "B"))
        self.assertEqual(final.tie_break_totals.model_dump(), {"A": 0, "B": 2, "C": 1})
        self.assertEqual(final.combined_totals.model_dump(), {"A": 2, "B": 2, "C": 2})

    async def test_recovery_archives_inactive_run_but_protects_connected_participant(self):
        await self.service.initialize(configuration())
        joined = [await self.service.join() for _ in range(3)]
        connection = await self.service.connect(joined[0].token)
        sid = ObjectId(joined[0].session.session_id)
        await self.service.advance_phase(await self.expire_now())
        await self.service.submit_vote(str(sid), "A", 1, "B")
        old = datetime.now(timezone.utc) - RECOVERY_GRACE * 2
        self.service._started_at = old
        await self.repository.sessions.update_one(
            {"_id": sid}, {"$set": {"created_at": old, "last_human_activity_at": old}}
        )
        with self.assertRaises(SessionFull):
            await self.service.join()
        await self.service.disconnect(connection)
        with self.assertRaises(SessionFull):
            await self.service.join()
        await self.repository.sessions.update_one({"_id": sid}, {"$set": {"last_human_activity_at": old}})
        new = await self.service.join()
        self.assertNotEqual(new.session.session_id, str(sid))
        archived = await self.repository.session_by_id(sid)
        self.assertFalse(archived.is_active)
        self.assertIsNotNone(archived.abandoned_at)
        self.assertEqual(await self.repository.votes.count_documents({"session_id": sid}), 1)

    async def test_switching_demo_mode_keeps_the_normal_waiting_room(self):
        await self.service.initialize(configuration())
        prior = await self.service.snapshot()
        demo = configuration(demo_mode=True)
        await self.service.initialize(demo)
        joined = await self.service.join()
        self.assertTrue(joined.session.demo_mode)
        self.assertNotEqual(joined.session.session_id, prior.session_id)
        await self.service.initialize(configuration())
        self.assertEqual((await self.service.snapshot()).session_id, prior.session_id)
        self.assertEqual(await self.repository.sessions.count_documents({}), 2)

    async def test_legacy_global_index_migrates_with_completed_normal_session(self):
        sessions = self.repository.sessions
        await sessions.create_index("is_active", unique=True, partialFilterExpression={"is_active": True})
        now = datetime.now(timezone.utc)
        legacy = SessionDocument(config=configuration(), created_at=now, phase="results", completed_at=now)
        fields = legacy.model_dump(by_alias=True, exclude={"previous_session_id"})
        del fields["config"]["demo_mode"]
        await sessions.insert_one(fields)
        await self.service.initialize(configuration(demo_mode=True))
        self.assertEqual((await self.repository.active_session()).id, legacy.id)
        first, second = await asyncio.gather(self.service.join(), self.service.join())
        self.assertNotEqual(first.session.session_id, second.session.session_id)
        self.assertEqual(await sessions.count_documents({"is_active": True}), 3)
        with self.assertRaises(DuplicateKeyError):
            await sessions.insert_one({**fields, "_id": ObjectId(), "config": configuration().model_dump()})
        self.assertEqual((await self.repository.session_by_id(legacy.id)).phase, "results")

    async def test_abandoned_demo_remains_available_by_token_after_backend_restart(self):
        config = configuration(demo_mode=True)
        await self.service.initialize(config)
        prior = await self.service.join()
        sid = ObjectId(prior.session.session_id)
        connection = await self.service.connect(prior.token)
        await self.service.disconnect(connection)
        await self.service.close()
        old = datetime.now(timezone.utc) - RECOVERY_GRACE * 2
        await self.repository.sessions.update_one(
            {"_id": sid}, {"$set": {"last_human_activity_at": old, "phase_deadline_at": old}}
        )

        restarted = SessionService(self.repository)
        self.addAsyncCleanup(restarted.close)
        await restarted.initialize(config)
        newcomer = await restarted.join()
        self.assertNotEqual(newcomer.session.session_id, str(sid))
        self.assertEqual((await self.repository.session_by_id(sid)).phase, "waiting")
        restored = await restarted.reconnect(prior.token)
        self.assertEqual(restored.session.session_id, str(sid))
        self.assertEqual(restored.session.phase, "round_1_discussion")
        self.assertEqual((await restarted.reconnect(newcomer.token)).session, newcomer.session)
        self.assertEqual(await self.repository.sessions.count_documents({}), 2)

    async def test_demo_websockets_reject_another_sessions_commands(self):
        await self.service.initialize(configuration(demo_mode=True))
        first, second = await asyncio.gather(self.service.join(), self.service.join())
        url = await self.websocket_url()
        async with connect(url) as first_socket, connect(url) as second_socket:
            for ws, joined in ((first_socket, first), (second_socket, second)):
                await ws.send(json.dumps({"type": "authenticate", "token": joined.token}))
                state = await self.read_ws_snapshot(ws, "A", "waiting")
                self.assertEqual(state["session_id"], joined.session.session_id)
            for action in ({"type": "chat", "text": "Other session"}, {"type": "vote", "candidate": "A"}):
                await first_socket.send(json.dumps({**action, "session_id": second.session.session_id, "round": 1}))
                error = json.loads(await asyncio.wait_for(first_socket.recv(), timeout=2))
                self.assertEqual((error["type"], error["code"]), ("error", "wrong_session"))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(second_socket.recv(), timeout=0.1)
            self.assertEqual(await self.repository.messages.count_documents({}), 0)
            self.assertEqual(await self.repository.votes.count_documents({}), 0)

    async def test_result_write_and_successor_activation_can_be_retried(self):
        await self.service.initialize(configuration("BC"))
        joined = await self.service.join()
        session_id = joined.session.session_id
        self.assertTrue(await self.service.advance_phase(await self.expire_now()))
        await self.cast_round(session_id, 1, "BBB")
        self.assertTrue(await self.service.advance_phase(await self.expire_now()))
        await self.service.submit_vote(session_id, "A", 2, "B")
        await self.service.submit_vote(session_id, "B", 2, "B")
        expired = await self.repository.active_session()

        with patch.object(self.repository, "transition_phase", side_effect=PyMongoError("test")):
            with self.assertRaises(PyMongoError):
                await self.service.submit_vote(session_id, "C", 2, "B")
        stored = await self.repository.final_result(expired.id)
        self.assertIsNotNone(stored)
        hidden = await self.service.reconnect(joined.token)
        self.assertEqual(hidden.session.phase, "round_2_voting")
        self.assertIsNone(hidden.session.result)

        with patch("app.sessions.calculate_result", side_effect=AssertionError("Winner was recalculated")):
            with self.assertRaisesRegex(ActionRejected, "already recorded"):
                await self.service.submit_vote(session_id, "C", 2, "A")
        self.assertEqual(
            (await self.service.reconnect(joined.token)).session.result.decision_maker,
            stored.decision_maker,
        )

        with patch.object(self.repository, "activate_successor", side_effect=PyMongoError("test")):
            with self.assertRaises(PyMongoError):
                await self.service.start_new(expired.id, joined.token)
        self.assertIsNone(await self.repository.active_session())
        pending = await self.repository.pending_successor()

        successor = await self.service.start_new(expired.id, joined.token)
        self.assertEqual(successor.session_id, str(pending.id))
        self.assertEqual(await self.repository.sessions.count_documents({}), 2)
