import asyncio
import os
import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from bson import ObjectId

from app.ai import choose_vote
from app.conversation import discussion_message
from app.config import ExperimentConfig
from app.database import create_client
from app.models import MessageDocument
from app.repositories import ExperimentRepository
from app.sessions import SessionService


class AIPolicyTests(unittest.TestCase):
    def test_openers_have_distinct_perspectives_and_vary_across_sessions(self):
        openings = {
            player: {discussion_message(player, 1, [], random.Random(seed)).text for seed in range(10)}
            for player in "ABC"
        }
        for player, cues in {
            "A": ("quieter voices", "a view you disagree with"),
            "B": ("competence", "evidence"),
            "C": ("a minute left", "workable plan"),
        }.items():
            self.assertEqual(len(openings[player]), 2)
            self.assertTrue(all(any(cue in line for cue in cues) for line in openings[player]))
        self.assertEqual(len(set.union(*openings.values())), 6)

    def test_candidate_nominations_and_questions_are_addressed(self):
        endorsement = self.message("B", 1, "I would vote for Player C.")
        nomination = discussion_message("A", 1, [endorsement], random.Random(2))
        self.assertIn("Player B", nomination.text)
        self.assertIn("Player C", nomination.text)
        response_to_own_nomination = discussion_message("C", 1, [endorsement], random.Random(2))
        self.assertIn("I'd take responsibility", response_to_own_nomination.text)
        self.assertNotIn("Player C", response_to_own_nomination.text)
        question = self.message("A", 1, "What makes Player C a good representative?")
        reply = discussion_message("B", 1, [question], random.Random(4))
        self.assertIn("Player A", reply.text)
        self.assertIn("Player C's suitability", reply.text)
        self.assertNotEqual(nomination.template_id, reply.template_id)
        peer_question = self.message("A", 1, "Player C, would Player B be able to listen to objections?")
        peer_reply = discussion_message("C", 1, [peer_question], random.Random(4))
        self.assertIn("Player B's suitability", peer_reply.text)

    def test_repeated_context_cannot_reuse_a_template_with_different_player_names(self):
        first_prompt = self.message("C", 1, "I'd support Player B.")
        first = discussion_message("A", 1, [first_prompt], random.Random(0))
        second_prompt = self.message("B", 1, "I'd support Player C.")
        prior = self.message("A", 1, first.text, template_id=first.template_id)
        reply = discussion_message("A", 1, [first_prompt, prior, second_prompt], random.Random(0), priority=second_prompt)
        self.assertNotEqual(first.template_id, reply.template_id)
        self.assertIn("Player C", reply.text)

    def test_legacy_and_other_players_messages_also_prevent_repeat(self):
        prompt = self.message("C", 1, "I'd support Player B.")
        original = discussion_message("A", 1, [prompt], random.Random(0))
        legacy = self.message("B", 1, original.text.replace("Player C", "Player A"))
        alternative = discussion_message("A", 1, [prompt, legacy], random.Random(0), priority=prompt)
        self.assertNotEqual(original.template_id, alternative.template_id)
        self.assertNotEqual(original.text, alternative.text)

    def test_round_two_carries_forward_relevant_context(self):
        message = self.message("C", 1, "The Decision Maker should listen to the whole group.")
        for player in "AB":
            reply = discussion_message(player, 2, [message], random.Random(4), human_players={"C"})
            self.assertIn("hearing everyone out", reply.text)
            self.assertIn(":continuity:", reply.template_id)
            self.assertNotIn("votes", reply.text)
        nomination = self.message("C", 1, "I nominate Player B.")
        reply = discussion_message("A", 2, [nomination], random.Random(4), human_players={"C"})
        self.assertIn("Player B", reply.text)
        self.assertIn(":preference:", reply.template_id)

    def test_vote_weights_recent_context_and_falls_back_to_all_valid_choices(self):
        old = self.message("B", 1, "I vote for Player A.")
        repeated = [old] * 5
        current = self.message("A", 2, "I'd support Player B.")
        self.assertEqual(choose_vote("C", 2, [*repeated, current], random.Random(0)), "B")
        self.assertEqual(choose_vote("C", 1, [old], random.Random(0)), "A")
        fallback = {choose_vote("C", 1, [], random.Random(seed)) for seed in range(20)}
        self.assertEqual(fallback, {"A", "B", "C"})

    @staticmethod
    def message(player, round_number, text, template_id=None):
        return MessageDocument(
            session_id=ObjectId(), sender=player, round=round_number,
            text=text, created_at=datetime.now(timezone.utc), template_id=template_id,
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

    async def wait_for_phase(self, phase, session_id=None):
        async def poll():
            while True:
                session = await (self.repository.session_by_id(ObjectId(session_id)) if session_id else self.service.snapshot())
                if session.phase == phase or isinstance(phase, tuple) and session.phase in phase:
                    return session
                await asyncio.sleep(0.02)

        return await asyncio.wait_for(poll(), timeout=4)

    async def wait_for_ballots(self, session_id, round_number, count):
        async def poll():
            while True:
                votes = await self.repository.submitted_votes(ObjectId(session_id))
                ballots = {vote.voter: vote.candidate for vote in votes if vote.round == round_number}
                if len(ballots) >= count:
                    return ballots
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

    async def test_demo_visitors_complete_independent_experiments_and_restart(self):
        await self.configure("BC", duration=2, demo_mode=True)
        first = await self.service.join()
        await self.wait_for_phase("round_1_discussion", first.session.session_id)
        second = await self.service.join()
        self.assertNotEqual(first.session.session_id, second.session.session_id)
        self.assertNotEqual(first.token, second.token)
        self.assertEqual(second.session.phase, "waiting")

        async def finish(joined, text, nominee, discussion_key):
            sid = joined.session.session_id
            await self.wait_for_phase("round_1_discussion", sid)
            connection = await self.service.connect(joined.token)
            await self.service.send_chat(sid, joined.player, 1, text, connection=connection)
            for number in (1, 2):
                await self.wait_for_phase(f"round_{number}_voting", sid)
                await self.service.submit_vote(sid, joined.player, number, nominee, connection=connection)
            await self.finish_if_tied(sid, [joined.player])
            restored = await self.service.reconnect(joined.token)
            final = connection.updates.get_nowait()
            self.assertEqual(final, restored.session)
            self.assertEqual(final.session_id, sid)
            self.assertEqual(sum(final.result.combined_totals.model_dump().values()), 6)
            self.assertEqual(
                [vote.candidate for vote in await self.repository.submitted_votes(ObjectId(sid))
                 if vote.voter == joined.player and vote.round != 3],
                [nominee, nominee],
            )
            self.assertEqual({message.sender for message in final.messages if message.text != text}, {"B", "C"})
            self.assertEqual([message.text for message in final.messages if message.sender == joined.player], [text])
            rows = await self.repository.chat_history(ObjectId(sid))
            automated = [row for row in rows if row.sender != joined.player]
            self.assertEqual(len({row.text for row in automated}), len(automated))
            self.assertEqual(len({row.template_id for row in automated}), len(automated))
            for number in (1, 2):
                self.assertEqual(
                    {row.sender for row in automated if row.round == number and discussion_key in row.text},
                    {"B", "C"},
                )
            self.assertNotIn("template_id", final.model_dump_json())
            return final

        first_final, second_final = await asyncio.gather(
            finish(first, "Fairness matters in session one.", "B", "making a fair call"),
            finish(second, "Listening matters in session two.", "C", "hearing everyone out"),
        )

        completed_id = ObjectId(first.session.session_id)
        # A retry returns the same successor and credentials without touching other demos.
        restarted, retried = await asyncio.gather(*(
            self.service.start_new(completed_id, first.token) for _ in range(2)
        ))
        self.assertEqual(restarted.token, retried.token)
        self.assertEqual(restarted.session.session_id, retried.session.session_id)
        self.assertNotEqual(restarted.session.session_id, first.session.session_id)
        self.assertEqual(restarted.session.phase, "waiting")
        self.assertEqual(restarted.session.messages, [])
        self.assertEqual((await self.service.reconnect(second.token)).session, second_final)
        self.assertEqual(await self.repository.results.count_documents({}), 2)
        stored = await self.repository.final_result(completed_id)
        self.assertEqual(stored.combined_totals, first_final.result.combined_totals)

        later = await self.service.join()
        self.assertNotEqual(later.session.session_id, restarted.session.session_id)
        self.assertEqual(await self.repository.sessions.count_documents({}), 4)

    async def test_simultaneous_automated_turns_use_persisted_history(self):
        await self.configure("BC", duration=60)
        joined = await self.service.join()
        sid = joined.session.session_id
        coordinator = self.service._automated[ObjectId(sid)]
        await asyncio.gather(*coordinator.cancel_pending(), return_exceptions=True)
        sent = await asyncio.gather(*(
            self.service.send_automated_chat(sid, "B", 1, random.Random(0)) for _ in range(3)
        ))
        self.assertEqual(sent, [True, True, False])
        messages = await self.repository.chat_history(ObjectId(sid))
        self.assertEqual(len({message.text for message in messages}), 2)
        self.assertEqual(len({message.template_id for message in messages}), 2)

    async def complete_demo(self, ai_slots):
        await self.configure(ai_slots, demo_mode=True)
        waiting = await self.service.snapshot()
        self.assertEqual(waiting.model_dump(), {"demo_mode": True})
        joined_at = datetime.now(timezone.utc)
        joined = await self.service.join()
        visitor = next(player for player in "ABC" if player not in ai_slots)
        session_id = ObjectId(joined.session.session_id)
        self.assertEqual(joined.player, visitor)
        self.assertEqual(joined.session.phase, "waiting")
        self.assertGreater((joined.session.phase_deadline_at - joined_at).total_seconds(), 2.9)
        self.assertLess((joined.session.phase_deadline_at - joined_at).total_seconds(), 3.5)
        self.assertEqual((await self.service.reconnect(joined.token)).session, joined.session)
        self.assertEqual(await self.repository.chat_history(session_id), [])
        stored = await self.repository.session_by_id(session_id)
        self.assertTrue(stored.config.demo_mode)
        participants = await self.repository.participants.find({"session_id": session_id}).to_list()
        self.assertEqual(
            {row["player"]: row["participant_type"] for row in participants},
            {player: (
                "ai" if player in ai_slots else "human" if player == visitor else "simulated_human"
            ) for player in "ABC"},
        )
        self.assertEqual([row["player"] for row in participants if "token_hash" in row], [visitor])
        await self.wait_for_phase("round_1_discussion", joined.session.session_id)
        await self.service.send_chat(
            joined.session.session_id, visitor, 1, "I believe a good Decision Maker should listen to everyone and remain fair."
        )
        for round_number in (1, 2):
            await self.wait_for_phase(f"round_{round_number}_voting", joined.session.session_id)
            await self.service.submit_vote(joined.session.session_id, visitor, round_number, "B")
        await self.finish_if_tied(joined.session.session_id, [visitor])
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
        self.assertFalse(self.service._automated)
        humans = [await self.service.join() for _ in range(3 - len(ai_slots))]
        connections = [await self.service.connect(human.token) for human in humans]
        self.assertFalse(await self.repository.chat_history(ObjectId(state.session_id)))

        for round_number in (1, 2):
            round_state = await self.wait_for_phase(f"round_{round_number}_voting", state.session_id)
            self.assertIsNone(round_state.phase_deadline_at)
            automated = await self.wait_for_ballots(state.session_id, round_number, len(ai_slots))
            self.assertEqual(set(automated), set(ai_slots))
            for connection in connections[:-1]:
                await self.service.submit_vote(
                    state.session_id, connection.player, round_number, "B", connection=connection
                )
            blocked = await self.service.reconnect(humans[-1].token)
            self.assertEqual(blocked.session.phase, f"round_{round_number}_voting")
            self.assertEqual(blocked.voted_rounds, list(range(1, round_number)))
            self.assertIsNone(blocked.session.result)
            self.assertIsNone(await self.repository.final_result(ObjectId(state.session_id)))
            self.assertFalse(await self.service.advance_phase(round_state))
            partial = await self.wait_for_ballots(state.session_id, round_number, 2)
            self.assertEqual(set(partial), set("ABC") - {humans[-1].player})
            if len(humans) > 1:
                voter = await self.service.reconnect(humans[0].token)
                self.assertEqual(voter.voted_rounds, list(range(1, round_number + 1)))
            last = connections[-1]
            await self.service.submit_vote(state.session_id, last.player, round_number, "B", connection=last)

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
        self.assertFalse(self.service._automated)

    async def finish_if_tied(self, session_id, humans):
        state = await self.wait_for_phase(("results", "tie_break_voting"), session_id)
        if state.phase == "tie_break_voting":
            for player in humans:
                await self.service.submit_vote(session_id, player, 3, state.tie_break_candidates[0])
            await self.wait_for_phase("results", session_id)

    async def test_phase_changes_and_shutdown_cancel_delayed_actions(self):
        await self.configure("BC", duration=60)
        joined = await self.service.join()
        session_id = ObjectId(joined.session.session_id)
        discussion_tasks = set(self.service._automated[session_id]._tasks)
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
        voting_tasks = set(self.service._automated[session_id]._tasks)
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
        successor_tasks = set(self.service._automated[ObjectId(successor.session_id)]._tasks)
        self.assertEqual(next_player.session.session_id, successor.session_id)
        self.assertEqual(len(successor_tasks), 2)
        await self.service.close()
        self.assertTrue(all(task.cancelled() for task in successor_tasks))
        self.assertFalse(await self.repository.chat_history(ObjectId(successor.session_id)))

    async def test_automated_players_cast_restricted_tie_break_votes(self):
        await self.configure("BC", duration=1)
        joined = await self.service.join()
        sid = joined.session.session_id
        human = await self.service.connect(joined.token)

        def choices(player, round_number, recent, rng, candidates):
            ballots = {1: {"B": "B", "C": "C"}, 2: {"B": "C", "C": "B"}}
            if round_number in ballots:
                return ballots[round_number][player]
            return choose_vote(player, round_number, recent, rng, candidates)

        with patch("app.ai.choose_vote", side_effect=choices):
            for round_number in (1, 2):
                await self.wait_for_phase(f"round_{round_number}_voting")
                self.assertEqual(set(await self.wait_for_ballots(sid, round_number, 2)), {"B", "C"})
                await self.service.submit_vote(sid, "A", round_number, "A", connection=human)
        runoff = await self.wait_for_phase("tie_break_voting", sid)
        self.assertEqual(runoff.tie_break_candidates, ["B", "C"])
        additional = await self.wait_for_ballots(sid, 3, 2)
        self.assertEqual(set(additional), {"B", "C"})
        self.assertTrue(all(candidate in ("B", "C") for candidate in additional.values()))
        waiting = await self.service.reconnect(joined.token)
        self.assertEqual(waiting.session.phase, "tie_break_voting")
        self.assertEqual(waiting.voted_rounds, [1, 2])
        self.assertIsNone(waiting.session.result)
        self.assertFalse(await self.service.advance_phase(runoff))
        await self.service.submit_vote(sid, "A", 3, "B", connection=human)
        await self.wait_for_phase("results")
        votes = await self.repository.submitted_votes(ObjectId(sid))
        additional = [vote for vote in votes if vote.round == 3]
        self.assertEqual({vote.voter for vote in additional}, set("ABC"))
        self.assertTrue(all(vote.candidate in ("B", "C") for vote in additional))
