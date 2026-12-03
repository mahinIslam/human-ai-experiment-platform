import asyncio
import os
import random
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from bson import ObjectId

from app.ai import choose_vote, discussion_message
from app.config import ExperimentConfig
from app.database import create_client
from app.models import MessageDocument
from app.repositories import ExperimentRepository
from app.sessions import SessionService


class AIPolicyTests(unittest.TestCase):
    def test_round_openers_and_nomination_response(self):
        rng = random.Random(2)
        first = discussion_message("A", 1, [], rng)
        self.assertIn(first, (
            "I'd pick someone who will hear everyone out before making a call.",
            "I'd like the Decision Maker to explain their reasoning. What matters most to everyone else?",
            "Who would be good at keeping us on track if we disagree?",
        ))
        self.assertNotEqual(first, discussion_message("A", 2, [], rng))
        endorsement = self.message("B", 2, "I would vote for Player C.")
        reply = discussion_message("A", 2, [endorsement], rng)
        self.assertIn("Player B", reply)
        self.assertIn("Player C", reply)
        follow_up = discussion_message("A", 2, [endorsement, self.message("A", 2, reply)], rng)
        self.assertNotEqual(reply, follow_up)

    def test_round_two_carries_forward_relevant_context(self):
        message = self.message("C", 1, "The Decision Maker should listen to the whole group.")
        reply = discussion_message("A", 2, [message], random.Random(4))
        self.assertIn("hearing everyone out", reply)

    def test_vote_weights_recent_context_and_falls_back_to_all_valid_choices(self):
        old = self.message("B", 1, "I vote for Player A.")
        repeated = [old] * 5
        current = self.message("A", 2, "I'd support Player B.")
        self.assertEqual(choose_vote("C", 2, [*repeated, current], random.Random(0)), "B")
        self.assertEqual(choose_vote("C", 1, [old], random.Random(0)), "A")
        fallback = {choose_vote("C", 1, [], random.Random(seed)) for seed in range(20)}
        self.assertEqual(fallback, {"A", "B", "C"})

    @staticmethod
    def message(player, round_number, text):
        return MessageDocument(
            session_id=ObjectId(), sender=player, round=round_number,
            text=text, created_at=datetime.now(timezone.utc),
        )


class AIIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        uri = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017/experiment")
        client = create_client(uri)
        self.addAsyncCleanup(client.close)
        database = client[f"experiment_ai_test_{uuid4().hex}"]
        self.addAsyncCleanup(client.drop_database, database.name)
        self.repository = ExperimentRepository(database)
        self.service = SessionService(self.repository)
        self.addAsyncCleanup(self.service.close)

    async def configure(self, ai_slots, duration=1, demo_mode=False):
        await self.service.initialize(ExperimentConfig(
            discussion_seconds=duration,
            voting_seconds=duration,
            demo_mode=demo_mode,
            slot_types={player: "ai" if player in ai_slots else "human" for player in "ABC"},
        ))

    async def wait_for_phase(self, phase):
        async def poll():
            while True:
                session = await self.service.snapshot()
                if session.phase == phase or isinstance(phase, tuple) and session.phase in phase:
                    return session
                await asyncio.sleep(0.02)

        return await asyncio.wait_for(poll(), timeout=4)

    async def test_complete_three_human_flow(self):
        await self.complete_experiment("")

    async def test_complete_two_human_one_ai_flow(self):
        await self.complete_experiment("C")

    async def test_complete_one_human_two_ai_flow(self):
        await self.complete_experiment("BC")

    async def test_demo_three_human_condition(self):
        await self.complete_demo("")

    async def test_demo_two_human_one_ai_condition(self):
        await self.complete_demo("B")

    async def test_demo_one_human_two_ai_condition(self):
        await self.complete_demo("AB")

    async def complete_demo(self, ai_slots):
        await self.configure(ai_slots, demo_mode=True)
        waiting = await self.service.snapshot()
        self.assertTrue(waiting.demo_mode)
        self.assertIsNone(waiting.phase_deadline_at)
        joined_at = datetime.now(timezone.utc)
        joined = await self.service.join()
        visitor = next(player for player in "ABC" if player not in ai_slots)
        session_id = ObjectId(waiting.session_id)
        self.assertEqual(joined.player, visitor)
        self.assertEqual(joined.session.phase, "waiting")
        self.assertGreater((joined.session.phase_deadline_at - joined_at).total_seconds(), 2.9)
        self.assertLess((joined.session.phase_deadline_at - joined_at).total_seconds(), 3.5)
        self.assertEqual((await self.service.reconnect(joined.token)).session, joined.session)
        self.assertEqual(await self.repository.chat_history(session_id), [])
        stored = await self.repository.active_session()
        self.assertTrue(stored.config.demo_mode)
        participants = await self.repository.participants.find({"session_id": session_id}).to_list()
        self.assertEqual(
            {row["player"]: row["participant_type"] for row in participants},
            {player: (
                "ai" if player in ai_slots else "human" if player == visitor else "simulated_human"
            ) for player in "ABC"},
        )
        self.assertEqual([row["player"] for row in participants if "token_hash" in row], [visitor])
        await self.wait_for_phase("round_1_discussion")
        await self.service.send_chat(
            waiting.session_id, visitor, 1, "I believe a good Decision Maker should listen to everyone and remain fair."
        )
        for round_number in (1, 2):
            await self.wait_for_phase(f"round_{round_number}_voting")
            await self.service.submit_vote(waiting.session_id, visitor, round_number, "B")
        await self.finish_if_tied(waiting.session_id, [visitor])
        final = (await self.service.reconnect(joined.token)).session
        self.assertTrue(final.demo_mode)
        self.assertEqual(sum(final.result.combined_totals.model_dump().values()), 6)
        for round_number in (1, 2):
            automated = {message.sender for message in final.messages if message.round == round_number}
            self.assertTrue((set("ABC") - {visitor}).issubset(automated))
        contextual = {
            message.sender for message in final.messages
            if message.round == 1 and f"Player {visitor}" in message.text and "hearing everyone out" in message.text
        }
        self.assertEqual(contextual, set("ABC") - {visitor})
        self.assertNotIn("simulated_human", final.model_dump_json())
        self.assertEqual(await self.repository.votes.count_documents({"candidate": None}), 0)

    async def complete_experiment(self, ai_slots):
        await self.configure(ai_slots)
        state = await self.service.snapshot()
        self.assertEqual(state.phase, "waiting")
        self.assertFalse(self.service._ai._tasks)
        humans = [await self.service.join() for _ in range(3 - len(ai_slots))]
        self.assertFalse(await self.repository.chat_history(ObjectId(state.session_id)))

        for round_number in (1, 2):
            round_state = await self.wait_for_phase(f"round_{round_number}_voting")
            for human in humans:
                await self.service.submit_vote(state.session_id, human.player, round_number, "B")
            self.assertIsNone(round_state.phase_deadline_at)

        await self.finish_if_tied(state.session_id, [human.player for human in humans])
        restored = await self.service.reconnect(humans[0].token)
        session_id = ObjectId(state.session_id)
        votes = await self.repository.submitted_votes(session_id)
        self.assertEqual({(vote.round, vote.voter) for vote in votes}, {
            (round_number, player) for round_number in (1, 2) for player in "ABC"
        } | ({(3, player) for player in "ABC"} if restored.session.result.tie_break_totals else set()))
        self.assertTrue(all(vote.candidate in ("A", "B", "C") for vote in votes))
        self.assertEqual(sum(restored.session.result.combined_totals.model_dump().values()), 6)
        self.assertEqual({message.sender for message in restored.session.messages}, set(ai_slots))
        for round_number in (1, 2):
            messages = [message for message in restored.session.messages if message.round == round_number]
            self.assertEqual(len(messages), 2 * len(ai_slots))
            for message in messages:
                self.assertEqual(set(message.model_dump()), {"message_id", "round", "sender", "text", "created_at"})
            if len(ai_slots) == 2:
                self.assertTrue(any(
                    f"Player {peer}" in message.text
                    for message in messages for peer in ai_slots if peer != message.sender
                ))
        serialized = restored.model_dump_json()
        for hidden_key in ("participant_type", "slot_types", "token_hash"):
            self.assertNotIn(hidden_key, serialized)
        self.assertFalse(self.service._ai._tasks)

    async def finish_if_tied(self, session_id, humans):
        state = await self.wait_for_phase(("results", "tie_break_voting"))
        if state.phase == "tie_break_voting":
            for player in humans:
                await self.service.submit_vote(session_id, player, 3, state.tie_break_candidates[0])
            await self.wait_for_phase("results")

    async def test_phase_changes_and_shutdown_cancel_delayed_actions(self):
        await self.configure("BC", duration=60)
        joined = await self.service.join()
        session_id = ObjectId(joined.session.session_id)
        discussion_tasks = set(self.service._ai._tasks)
        self.assertEqual(len(discussion_tasks), 2)

        async def expire():
            await self.repository.sessions.update_one(
                {"_id": session_id},
                {"$set": {"phase_deadline_at": datetime.now(timezone.utc) - timedelta(seconds=1)}},
            )
            session = await self.repository.active_session()
            return await self.service.advance_phase(session)

        self.assertTrue(await expire())
        await asyncio.gather(*discussion_tasks, return_exceptions=True)
        self.assertTrue(all(task.cancelled() for task in discussion_tasks))
        self.assertEqual(await self.repository.messages.count_documents({"session_id": session_id}), 0)
        voting_tasks = set(self.service._ai._tasks)
        self.assertEqual(len(voting_tasks), 2)
        self.assertFalse(await self.service.advance_phase(await self.repository.active_session()))
        for player in "ABC":
            await self.service.submit_vote(str(session_id), player, 1, "B")
        await asyncio.gather(*voting_tasks, return_exceptions=True)
        self.assertTrue(all(task.cancelled() for task in voting_tasks))
        self.assertEqual(len(await self.repository.submitted_votes(session_id)), 3)
        self.assertTrue(await expire())
        for player in "ABC":
            await self.service.submit_vote(str(session_id), player, 2, "B")
        successor = await self.service.start_new(session_id, joined.token)
        next_player = await self.service.join()
        successor_tasks = set(self.service._ai._tasks)
        self.assertEqual(next_player.session.session_id, successor.session_id)
        self.assertEqual(len(successor_tasks), 2)
        await self.service.close()
        self.assertTrue(all(task.cancelled() for task in successor_tasks))
        self.assertFalse(await self.repository.chat_history(ObjectId(successor.session_id)))

    async def test_automated_players_cast_restricted_tie_break_votes(self):
        await self.configure("BC", duration=1)
        joined = await self.service.join()
        sid = joined.session.session_id
        for round_number, choices in ((1, "ABC"), (2, "ACB")):
            await self.wait_for_phase(f"round_{round_number}_voting")
            for player, candidate in zip("ABC", choices, strict=True):
                await self.service.submit_vote(sid, player, round_number, candidate)
        runoff = await self.wait_for_phase("tie_break_voting")
        self.assertEqual(runoff.tie_break_candidates, ["B", "C"])
        await self.service.submit_vote(sid, "A", 3, "B")
        await self.wait_for_phase("results")
        votes = await self.repository.submitted_votes(ObjectId(sid))
        additional = [vote for vote in votes if vote.round == 3]
        self.assertEqual({vote.voter for vote in additional}, set("ABC"))
        self.assertTrue(all(vote.candidate in ("B", "C") for vote in additional))
