from datetime import datetime

from bson import ObjectId

from .config import Player
from .models import ResultDocument, VoteDocument

PLAYERS: tuple[Player, ...] = ("A", "B", "C")


def _leaders(candidates: list[Player], scores: dict[Player, int]) -> list[Player]:
    maximum = max(scores[player] for player in candidates)
    return [player for player in candidates if scores[player] == maximum]


def calculate_result(
    session_id: ObjectId, votes: list[VoteDocument], now: datetime
) -> ResultDocument:
    main = {number: dict.fromkeys(PLAYERS, 0) for number in (1, 2)}
    peer = dict.fromkeys(PLAYERS, 0)
    runoff = dict.fromkeys(PLAYERS, 0)
    runoff_ballots = 0
    for vote in votes:
        if vote.candidate is None:
            continue
        if vote.round == 3:
            runoff[vote.candidate] += 1
            runoff_ballots += 1
        else:
            main[vote.round][vote.candidate] += 1
            if vote.candidate != vote.voter:
                peer[vote.candidate] += 1

    combined = {player: main[1][player] + main[2][player] for player in PLAYERS}
    candidates = _leaders(list(PLAYERS), combined)
    method = "combined"
    peer_totals, runoff_totals = None, None
    if len(candidates) > 1:
        candidates = _leaders(candidates, main[2])
        method = "second_round"
    if len(candidates) > 1:
        candidates = _leaders(candidates, peer)
        peer_totals = peer
        method = "peer_support"
    if len(candidates) > 1:
        if runoff_ballots == 3:
            candidates = _leaders(candidates, runoff)
            runoff_totals = runoff
            method = "tie_break" if len(candidates) == 1 else "unresolved"
        else:
            method = "tie_break_required"

    winner = candidates[0] if len(candidates) == 1 else None
    explanations = {
        "combined": f"Player {winner} received the highest combined number of votes across both rounds.",
        "second_round": f"The combined totals were tied. Player {winner} received more votes in the second round than the other tied candidates.",
        "peer_support": f"The tie persisted after comparing second-round totals. Player {winner} received stronger independent support, excluding self-votes.",
        "tie_break": f"Player {winner} received the most votes in the additional tie-break ballot.",
        "unresolved": "No unique Decision Maker could be determined because the candidates remained tied after all decision criteria and tie-break voting.",
        "tie_break_required": "The candidates remained tied after comparing combined totals, second-round votes, and independent peer support.",
    }
    return ResultDocument.model_validate({
        "_id": session_id,
        "round_totals": [{"round": number, "counts": scores} for number, scores in main.items()],
        "combined_totals": combined,
        "decision_maker": winner,
        "method": method,
        "rationale": explanations[method],
        "peer_support": peer_totals,
        "tie_break_totals": runoff_totals,
        "tied_players": candidates if winner is None else [],
        "calculated_at": now,
    })
