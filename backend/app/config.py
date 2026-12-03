from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, PositiveInt, field_validator

Player = Literal["A", "B", "C"]
ParticipantType = Literal["human", "ai"]
ParticipantRole = Literal["human", "ai", "simulated_human"]


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    discussion_seconds: PositiveInt = 60
    # Accepted when loading historical snapshots and older local YAML files.
    voting_seconds: PositiveInt | None = None
    demo_mode: bool = False
    slot_types: dict[Player, ParticipantType]

    def role_for(self, player: Player) -> ParticipantRole:
        configured = self.slot_types[player]
        if self.demo_mode and configured == "human":
            visitor = min(label for label, kind in self.slot_types.items() if kind == "human")
            return "human" if player == visitor else "simulated_human"
        return configured

    @field_validator("slot_types")
    @classmethod
    def validate_slots(cls, slots: dict[Player, ParticipantType]) -> dict[Player, ParticipantType]:
        if set(slots) != {"A", "B", "C"}:
            raise ValueError("slot_types must define A, B, and C")
        if "human" not in slots.values():
            raise ValueError("at least one slot must be human")
        return slots


def load_config(path: Path) -> ExperimentConfig:
    with path.open(encoding="utf-8") as config_file:
        return ExperimentConfig.model_validate(yaml.safe_load(config_file))
