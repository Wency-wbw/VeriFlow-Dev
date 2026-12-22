"""Strict scheduling inputs. Structural errors are distinct from infeasibility."""

from collections import deque
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Explicit bounds avoid accidental overflow in the CP-SAT integer backend.
MAX_SLOT = 1_000_000_000
Slot = Annotated[int, Field(ge=0, le=MAX_SLOT)]
PositiveSlots = Annotated[int, Field(gt=0, le=MAX_SLOT)]
SlotMinutes = Annotated[int, Field(ge=30, le=30)]
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


def _unique(values: list[str], label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"Duplicate {label}")


class TimeWindow(StrictModel):
    """Continuous half-open availability [start_slot, end_slot)."""

    start_slot: Slot
    end_slot: Slot

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start_slot >= self.end_slot:
            raise ValueError("Window requires start_slot < end_slot")
        return self


class Machine(StrictModel):
    machine_id: Identifier
    name: Identifier
    available_windows: list[TimeWindow]
    supported_task_types: list[Identifier] = Field(min_length=1)

    @model_validator(mode="after")
    def normalize_windows(self) -> Self:
        _unique(self.supported_task_types, "supported task types")
        merged: list[TimeWindow] = []
        for window in sorted(self.available_windows, key=lambda w: w.start_slot):
            if merged and window.start_slot < merged[-1].end_slot:
                raise ValueError(f"Overlapping availability windows for {self.machine_id}")
            if merged and window.start_slot == merged[-1].end_slot:
                merged[-1] = TimeWindow(start_slot=merged[-1].start_slot, end_slot=window.end_slot)
            else:
                merged.append(window)
        object.__setattr__(self, "available_windows", merged)
        return self


class Task(StrictModel):
    task_id: Identifier
    name: Identifier
    task_type: Identifier
    duration_slots: PositiveSlots
    eligible_machine_ids: list[Identifier] = Field(min_length=1)
    predecessors: list[Identifier] = Field(default_factory=list)
    release_slot: Slot = 0
    deadline_slot: Slot | None = None
    # Reserved metadata: no priority weighting in the Phase 1 objective.
    priority: Annotated[int, Field(ge=0)] = 1

    @model_validator(mode="after")
    def consistent(self) -> Self:
        _unique(self.eligible_machine_ids, "eligible machine IDs")
        _unique(self.predecessors, "predecessor IDs")
        if self.deadline_slot is not None and self.release_slot > self.deadline_slot:
            raise ValueError("release_slot must not be later than deadline_slot")
        return self


class ProtocolDependency(StrictModel):
    """Bilateral process wait window on a direct precedence pair.

    Requires ``min_lag_slots <= start(successor) - end(predecessor) <= max_lag_slots``.
    ``max_lag_slots=None`` keeps only the minimum-wait side. Values come from the
    experiment protocol or an authorized user input recorded in ``source_reference``;
    they are never invented by the agent and never relaxed automatically.
    """

    predecessor_id: Identifier
    successor_id: Identifier
    min_lag_slots: Slot = 0
    max_lag_slots: Slot | None = None
    source_reference: str | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.predecessor_id == self.successor_id:
            raise ValueError("Protocol dependency requires distinct tasks")
        if self.max_lag_slots is not None and self.max_lag_slots < self.min_lag_slots:
            raise ValueError("max_lag_slots must not be smaller than min_lag_slots")
        return self


class SchedulingInstance(StrictModel):
    instance_id: Identifier
    horizon_slots: PositiveSlots
    slot_minutes: SlotMinutes = 30
    machines: list[Machine] = Field(min_length=1)
    tasks: list[Task]
    protocol_dependencies: list[ProtocolDependency] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_references_and_dag(self) -> Self:
        _unique([m.machine_id for m in self.machines], "machine IDs")
        _unique([t.task_id for t in self.tasks], "task IDs")
        machines = {m.machine_id: m for m in self.machines}
        tasks = {t.task_id: t for t in self.tasks}
        for machine in self.machines:
            if any(w.end_slot > self.horizon_slots for w in machine.available_windows):
                raise ValueError(f"Availability exceeds horizon: {machine.machine_id}")
        successors: dict[str, list[str]] = {task_id: [] for task_id in tasks}
        indegree = {t.task_id: len(t.predecessors) for t in self.tasks}
        for task in self.tasks:
            unknown = set(task.eligible_machine_ids) - machines.keys()
            if unknown:
                raise ValueError(
                    f"Task {task.task_id} references unknown machines: {sorted(unknown)}"
                )
            if not any(
                task.task_type in machines[mid].supported_task_types
                for mid in task.eligible_machine_ids
            ):
                raise ValueError(f"Task {task.task_id} has no compatible eligible machine")
            for predecessor in task.predecessors:
                if predecessor not in tasks:
                    raise ValueError(f"Task {task.task_id} references unknown task: {predecessor}")
                successors[predecessor].append(task.task_id)
        # Iterative Kahn traversal avoids Python recursion limits for longer workflows.
        ready = deque(task_id for task_id, count in indegree.items() if count == 0)
        visited = 0
        while ready:
            task_id = ready.popleft()
            visited += 1
            for successor in successors[task_id]:
                indegree[successor] -= 1
                if indegree[successor] == 0:
                    ready.append(successor)
        if visited != len(tasks):
            raise ValueError("Cyclic task dependencies")
        edges = set()
        for task in self.tasks:
            for predecessor in task.predecessors:
                edges.add((predecessor, task.task_id))
        pairs = set()
        for protocol in self.protocol_dependencies:
            pair = (protocol.predecessor_id, protocol.successor_id)
            if pair in pairs:
                raise ValueError(f"Duplicate protocol dependency: {pair}")
            pairs.add(pair)
            if pair not in edges:
                raise ValueError(f"Protocol dependency {pair} must match a direct precedence edge")
        return self
