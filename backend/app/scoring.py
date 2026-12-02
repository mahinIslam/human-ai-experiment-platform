import secrets
from datetime import datetime

from bson import ObjectId

from .models import ResultDocument, VoteDocument


def calculate_result(
    session_id: ObjectId, votes: list[VoteDocument], now: datetime
) -> ResultDocument:
    per_round = {round_number: dict.fromkeys("ABC", 0) for round_number in (1, 2)}
    for vote in votes:
        if vote.candidate is not None:
            per_round[vote.round][vote.candidate] += 1
    combined = {player: per_round[1][player] + per_round[2][player] for player in "ABC"}
    highest_total = max(combined.values())
    leaders = [player for player, total in combined.items() if total == highest_total]
    return ResultDocument.model_validate(
        {
            "_id": session_id,
            "round_totals": [
                {"round": round_number, "counts": counts}
                for round_number, counts in per_round.items()
            ],
            "combined_totals": combined,
            "decision_maker": secrets.choice(leaders) if len(leaders) > 1 else leaders[0],
            "tied_players": leaders if len(leaders) > 1 else [],
            "calculated_at": now,
        }
    )
