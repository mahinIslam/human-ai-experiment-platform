"""Generate discussion turns from the public transcript and a player's perspective."""

import random
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .config import Player
from .models import MessageDocument, Round

NOMINATION = re.compile(
    r"\b(?:vote for|support|pick|nominate|choose|trust|lean(?:ing)? toward)\s+(?:player\s+)?([abc])\b",
    re.IGNORECASE,
)
PLAYER_MENTION = re.compile(r"\bplayer\s+([abc])\b", re.IGNORECASE)
DIRECT_ADDRESS = re.compile(r"^\s*player\s+[abc],\s*|,\s*player\s+[abc](?=\s*[,?.!]|$)", re.IGNORECASE)
TRAITS = {
    "hearing everyone out": r"listen|hear(?:s|ing)? everyone|hear from everyone|everyone gets a say",
    "explaining the reasoning": r"explain|reasoning|transparent|justify|logic|evidence|communicat",
    "keeping us on track": r"organize|organise|summari[sz]|on track|keep us focused|leadership|lead the group",
    "making a fair call": r"fair|impartial|unbiased|objective",
    "earning the group's trust": r"trust|reliab|dependab|accountab",
}


def discussion_trait(text: str) -> str | None:
    return next(
        (trait for trait, pattern in TRAITS.items() if re.search(pattern, text, re.IGNORECASE)),
        None,
    )


def _conversation_trait(text: str) -> str | None:
    trait = discussion_trait(text)
    if trait:
        return trait
    if re.search(r"decision under pressure|run out of time|minute left|workable|trade.off", text, re.IGNORECASE):
        return "making a workable choice under pressure"
    if re.search(r"quieter|disagre|minority|opposing", text, re.IGNORECASE):
        return "making room for disagreement"
    return None


# A focuses on inclusion, B on evidence and accountability, and C on making
# a workable decision under pressure. The slot determines the perspective.
LINES = {
    1: {
        "A": {
            "opening": (
                "I'd look for someone who asks the quieter voices what they're missing. Who here would make that space?",
                "Representing us means being able to explain a view you disagree with. That matters more to me than confidence.",
            ),
            "nomination": (
                "{speaker}, I'd consider {candidate}. How do you think they'd draw out someone who's hesitant to disagree?",
                "Before settling on {candidate}, I'd like to know whether the rest of the group feels represented by that choice, {speaker}.",
            ),
            "self_nomination": (
                "Thanks, {speaker}. If I took the role, I'd ask each of you what you most want me to represent, especially where we disagree.",
            ),
            "question": (
                "{speaker}, on {subject}, my test would be whether a person can describe both sides of a disagreement fairly.",
                "On {subject}, {speaker}, I'd start by asking whose concerns are still missing. That's a habit I'd want in our representative.",
            ),
            "trait": (
                "{speaker}, your point about {trait} resonates. I'd watch what a candidate does when someone quieter has a different view.",
                "I see the value in {trait}, {speaker}. Can we name someone who's made it easier for others to take part?",
            ),
        },
        "B": {
            "opening": (
                "I'd separate confidence from competence. Who can state a reason for their choice and say what would change it?",
                "Can we agree on a standard first? I'd look for a clear explanation of the evidence and its limits.",
            ),
            "nomination": (
                "{speaker}, what's one thing {candidate} has said that shows how they'd weigh conflicting evidence?",
                "{candidate} is worth considering, {speaker}. I'd compare their reasoning with the other options before settling on a name.",
            ),
            "self_nomination": (
                "{speaker}, I'd take it on if the group agrees. I'd explain the reasons for the decision and what could persuade me to change it.",
            ),
            "question": (
                "On {subject}, {speaker}, I'd want an example we can point to, such as someone changing their mind after a good argument.",
                "On {subject}, {speaker}, I'd use the same test for everyone: can they explain a decision clearly enough for someone else to check it?",
            ),
            "trait": (
                "I can see the case for {trait}, {speaker}. What would count as evidence that a candidate actually does it?",
                "{speaker}, I'd make {trait} a criterion and ask each candidate for an example. That gives us something concrete to compare.",
            ),
        },
        "C": {
            "opening": (
                "What would someone do if we were still split with a minute left? I'd pick a person who can make the call and take responsibility for it.",
                "I'd value a leader who can turn three different views into one workable plan. Being decisive matters once everyone's had a chance to speak.",
            ),
            "nomination": (
                "{speaker}, I'd put {candidate} to a practical test. If the group were still split, how would they move us forward?",
                "I can picture {candidate} taking the lead, {speaker}. I'd want to hear how they'd explain a difficult call to the person who disagreed.",
            ),
            "self_nomination": (
                "I'd take responsibility for making the call, {speaker}. If we're still split, I'd explain the trade-off before moving forward.",
            ),
            "question": (
                "For {subject}, {speaker}, I'd ask what someone would actually do when we run out of time. A workable next step matters to me.",
                "For {subject}, {speaker}, my test is simple: can this person make a choice under pressure and own the consequences?",
            ),
            "trait": (
                "{speaker}, {trait} matters. I'd add that our representative needs to turn the discussion into a decision while there's still time.",
                "I'd be careful about relying on {trait} alone, {speaker}. Who could pull our views together when there's no clear consensus?",
            ),
        },
    },
    2: {
        "A": {
            "opening": (
                "Before I settle on someone, I'd like to hear who the group thinks would carry a minority view into the final decision.",
                "My preference is whoever has made it easiest to disagree openly. That gives me a reason to trust them with the group's decision.",
            ),
            "continuity": (
                "Last round we brought up {prior}. I'm using that to ask whose approach would give the least-heard person a fair say.",
                "In Round 1 we talked about {prior}. I'd trust someone who would carry our disagreements forward without speaking over them.",
            ),
            "preference": (
                "The case for {candidate} came up in Round 1. I'd be comfortable with that choice if they can represent our disagreements fairly.",
                "Thinking back to Round 1, I could put my trust in {candidate}. I'd want to know whose perspective they'd seek out before deciding.",
            ),
            "nomination": (
                "{speaker}, I could trust {candidate} with this if they'd carry forward the concerns we didn't all agree on.",
                "I hear the case for {candidate}, {speaker}. The thing that would settle it for me is whether people who disagree still feel represented.",
            ),
            "self_nomination": (
                "I appreciate the trust, {speaker}. Before deciding on the group's behalf, I'd go back to any concern we heard and didn't resolve.",
            ),
            "question": (
                "{speaker}, on {subject}, I'd put my trust in whoever has taken an opposing view seriously. That's who I'd want speaking for me.",
                "On {subject}, {speaker}, I'd favor someone who can explain our disagreements as well as our common ground.",
            ),
            "trait": (
                "{speaker}, I think {trait} bears directly on trust. I'd lean toward the person who has made room for different views in this discussion.",
                "I agree about {trait}, {speaker}. To choose between people now, I'd think about whose approach would still feel fair if I were outvoted.",
            ),
        },
        "B": {
            "opening": (
                "I'm basing my preference on whose reasoning could stand up to a challenge. If they can state their assumptions, I'd trust them to make the final call.",
                "For the final choice, I'd favor the person who could defend the decision later and say what evidence might make them reconsider.",
            ),
            "continuity": (
                "In Round 1 we discussed {prior}. I'd trust whoever can show how that concern would change an actual decision, rather than merely endorse it.",
                "The earlier discussion of {prior} gave us a way to compare candidates. I'd favor an explanation we could check after the decision.",
            ),
            "preference": (
                "We considered {candidate} earlier. I'd lean toward them if they can tell us what would change their mind, given the competing arguments.",
                "Revisiting the case for {candidate} from Round 1, I'd trust them more if they could say which claim they'd verify before acting.",
            ),
            "nomination": (
                "I'd lean toward {candidate} if you can point to how they weighed a competing argument, {speaker}. That would give me a reason to trust the choice.",
                "{speaker}, the strongest case for {candidate} would be an example of them reconsidering a position. I'd put more weight on that than confidence.",
            ),
            "self_nomination": (
                "{speaker}, if you trust me with it, I'd make the reasoning clear enough that everyone could challenge it afterward.",
            ),
            "question": (
                "{speaker}, for {subject}, I'd favor someone who can explain which argument mattered most and what might change their decision.",
                "For {subject}, {speaker}, I'd choose someone whose reasons we'd still find credible if the outcome went against our preference.",
            ),
            "trait": (
                "{speaker}, {trait} is a good starting point. I'd trust the person who can show us where it affected their reasoning in this discussion.",
                "For the final choice, {speaker}, I'd look for a concrete example of {trait}. A promise about what we'd do later carries less weight.",
            ),
        },
        "C": {
            "opening": (
                "I'm leaning toward the person who could make an unpopular call and explain it directly to the rest of us. That's the responsibility we're handing over.",
                "I'd trust whoever can take one workable recommendation from this discussion and still explain the trade-offs to the group.",
            ),
            "continuity": (
                "We talked about {prior} in Round 1. My preference now is the person who could turn that into a workable choice if we're still divided.",
                "Thinking back to {prior}, I'd trust someone who can act on that point and still take responsibility if the outcome disappoints some of us.",
            ),
            "preference": (
                "I'd be willing to back {candidate}, who came up last round, if they can turn the different views we've heard into a workable choice.",
                "After our earlier discussion, I'm open to {candidate}. I'd trust them with the final call if they're willing to explain the hardest trade-off.",
            ),
            "nomination": (
                "{speaker}, I'd be comfortable with {candidate} if they'd own the trade-off we end up making. That's what I need from our representative.",
                "I'd back {candidate} if they can say what they'd do with the views we've heard, {speaker}. I want a person who'll follow through.",
            ),
            "self_nomination": (
                "I'm willing to take it, {speaker}. I'd give the group a clear decision, then come back and explain why I chose it.",
            ),
            "question": (
                "On {subject}, {speaker}, I'd pick the person who can tell us what they would do if our advice points in two directions.",
                "For {subject}, {speaker}, I'd trust someone willing to come back and explain a tough decision to us in plain language.",
            ),
            "trait": (
                "{speaker}, I take your point about {trait}. Ultimately, I'd pick whoever can put that into practice when the options aren't ideal.",
                "I see how {trait} helps, {speaker}. For this last choice I'd give the edge to whoever could combine it with taking responsibility for the outcome.",
            ),
        },
    },
}


@dataclass(frozen=True)
class DiscussionLine:
    text: str
    template_id: str


def _normalized(text: str) -> str:
    anonymous = PLAYER_MENTION.sub("player", text.lower())
    return " ".join(re.findall(r"\w+", anonymous))


def _context(player: Player, message: MessageDocument) -> tuple[str, dict[str, str]] | None:
    nomination = NOMINATION.search(message.text)
    trait = _conversation_trait(message.text)
    speaker = f"Player {message.sender}"
    if nomination:
        candidate = nomination[1].upper()
        if candidate == player:
            return "self_nomination", {"speaker": speaker}
        return "nomination", {"speaker": speaker, "candidate": f"Player {candidate}"}
    if "?" in message.text:
        mentions = PLAYER_MENTION.findall(DIRECT_ADDRESS.sub("", message.text))
        subject = trait or "the choice of representative"
        if mentions:
            candidate = mentions[-1].upper()
            subject = "how I'd handle the role" if candidate == player else f"Player {candidate}'s suitability"
        return "question", {"speaker": speaker, "subject": subject}
    if trait:
        return "trait", {"speaker": speaker, "trait": trait}
    return None


def discussion_message(
    player: Player, round_number: Round, history: list[MessageDocument], rng: random.Random,
    *, priority: MessageDocument | None = None, human_players: set[Player] | None = None,
) -> DiscussionLine | None:
    """Choose an unused line using persisted messages from both rounds."""
    variants = LINES[round_number][player]
    used = {message.template_id for message in history if message.template_id}
    previous_text = [_normalized(message.text) for message in history]
    own_turns = [message for message in history if message.sender == player and message.round == round_number]
    peers = [message for message in reversed(history) if message.sender != player]

    def pick(intent: str, values: dict[str, str]) -> DiscussionLine | None:
        options = list(enumerate(variants[intent]))
        rng.shuffle(options)
        for index, template in options:
            template_id = f"{round_number}:{player}:{intent}:{index}"
            if template_id in used:
                continue
            text = template.format(**values)
            normalized = _normalized(text)
            if any(
                normalized == old or SequenceMatcher(None, normalized, old).ratio() >= 0.88
                for old in previous_text
            ):
                continue
            return DiscussionLine(text, template_id)
        return None

    if priority is not None and priority.round == round_number and priority.sender != player:
        prompt = _context(player, priority)
        if prompt and (reply := pick(*prompt)):
            return reply

    if round_number == 2 and not own_turns:
        prior_messages = [message for message in peers if message.round == 1]
        prior_messages.sort(key=lambda message: message.sender not in (human_players or set()))
        for message in prior_messages:
            nomination = NOMINATION.search(message.text)
            if nomination and nomination[1].upper() != player:
                reply = pick("preference", {"candidate": f"Player {nomination[1].upper()}"})
                if reply:
                    return reply
            prior = _conversation_trait(message.text)
            if prior and (reply := pick("continuity", {"prior": prior})):
                return reply

    last_turn = (own_turns[-1].created_at, own_turns[-1].id) if own_turns else None
    for message in peers:
        if message.round != round_number or (last_turn is not None and (message.created_at, message.id) < last_turn):
            continue
        prompt = _context(player, message)
        if prompt and (reply := pick(*prompt)):
            return reply
    return pick("opening", {})
