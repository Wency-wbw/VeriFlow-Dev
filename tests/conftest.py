"""Hand-checked fixtures; no solver-generated expected answers."""

import os
import tempfile

# Session-wide isolation (Phase 5.4.2 flake fix): the web API persists its
# workspace to outputs/veriflow_workspace.sqlite3 by default. A dev server or
# browser session can leave a recovered workspace there; without this, the
# first test that imports optimind.webapi.app silently STARTS from that
# recovered state - the source of the one-off "602 passed + 1 error" run.
# Each pytest session gets its own throwaway DB unless a test sets the env
# itself. This MUST run before any test imports optimind.webapi.app.
os.environ.setdefault(
    "OPTIMIND_WORKSPACE_DB",
    os.path.join(tempfile.mkdtemp(prefix="veriflow-test-"), "workspace.sqlite3"),
)

import pytest


@pytest.fixture
def instance_data():
    return {
        "instance_id": "hand-checked",
        "horizon_slots": 20,
        "metadata": {"synthetic": True},
        "machines": [
            {
                "machine_id": "m1",
                "name": "M1",
                "available_windows": [
                    {"start_slot": 0, "end_slot": 8},
                    {"start_slot": 10, "end_slot": 20},
                ],
                "supported_task_types": ["prep", "assay"],
            },
            {
                "machine_id": "m2",
                "name": "M2",
                "available_windows": [{"start_slot": 0, "end_slot": 20}],
                "supported_task_types": ["assay"],
            },
        ],
        "tasks": [
            {
                "task_id": "a",
                "name": "A",
                "task_type": "prep",
                "duration_slots": 3,
                "eligible_machine_ids": ["m1"],
                "predecessors": [],
                "release_slot": 0,
                "deadline_slot": None,
                "priority": 1,
            },
            {
                "task_id": "b",
                "name": "B",
                "task_type": "assay",
                "duration_slots": 2,
                "eligible_machine_ids": ["m1", "m2"],
                "predecessors": ["a"],
                "release_slot": 0,
                "deadline_slot": None,
                "priority": 1,
            },
        ],
    }
