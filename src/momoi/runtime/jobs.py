from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal


JobKind = Literal["goal", "reflection", "memory_verification", "memory_operation", "episode_memory_maintenance", "heartbeat", "current_state_maintenance"]


@dataclass(frozen=True)
class AutonomousJob:
    kind: JobKind
    id: str = ""
    priority: int = field(init=False)
    wait_rounds: int = field(default=0, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "priority",
            {"current_state_maintenance": -1, "goal": 0, "webhook": 1, "memory_operation": 1, "reflection": 1, "episode_memory_maintenance": 2, "memory_verification": 2, "heartbeat": 3}[
                self.kind
            ],
        )

    @classmethod
    def current_state(cls, source_turn_id: str) -> "AutonomousJob":
        return cls("current_state_maintenance", source_turn_id)

    @classmethod
    def goal(cls, goal_id: str) -> "AutonomousJob":
        return cls("goal", goal_id)

    @classmethod
    def reflection(cls, local_date: str) -> "AutonomousJob":
        return cls("reflection", local_date)


    @classmethod
    def memory_operation(cls, batch_id: str) -> "AutonomousJob":
        return cls("memory_operation", batch_id)

    @classmethod
    def episode_memory_maintenance(cls) -> "AutonomousJob":
        return cls("episode_memory_maintenance")

    @classmethod
    def heartbeat(cls) -> "AutonomousJob":
        return cls("heartbeat")

    @property
    def effective_priority(self) -> int:
        return self.priority - self.wait_rounds

    def waited(self) -> "AutonomousJob":
        return replace(self, wait_rounds=self.wait_rounds + 1)
