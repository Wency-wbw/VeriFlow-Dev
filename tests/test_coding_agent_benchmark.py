"""Tests for the §6 task set and benchmark harness.

Three kinds of claim are pinned here:

* **Structural**: every task carries provenance (source, licence), an author
  criterion and a regression command; the ids and kinds are unique and cover the
  five §6 task kinds.
* **Reproducibility**: a task's ``base_commit`` is byte-identical across
  materialisations, which is what makes the commit hash worth recording.
* **Behavioural**: the whole 6-task × 2-arm run reproduces the per-task outcomes
  the task author declared — including the two tasks that are *designed* to fail.
  Hard-coded expectations are deliberate: this is the experiment, and a silent
  change in it should break a test rather than a report.

The dry run's honesty label is asserted too. Nothing else in the suite would
notice if the "非模型实测" note disappeared from a run record, and that note is
the difference between a mechanism check and a fabricated model result.
"""

import json
import sys
from pathlib import Path

import pytest

from optimind.agent.provider import ProviderError
from optimind.coding_agent.benchmark import (
    NON_MODEL_LABEL,
    SCRIPTED_PROVIDER_NAME,
    ScriptedProvider,
    expectation_for,
    run_benchmark,
    run_one,
    scripted_provider_for,
)
from optimind.coding_agent.controller import ADAPTIVE_POLICY, FIXED_POLICY
from optimind.coding_agent.tasks import (
    T1_SINGLE_FILE,
    T3_BUG_FIX,
    T4_REPAIR,
    T5_ILLEGAL,
    T6_BUDGET,
    T7_ESCAPE,
    TASK_SET,
    materialise,
    task_by_id,
    task_spec,
)
from optimind.coding_agent.types import Budget, ExecutionStrategy, VerificationOutcome

EXPECTED_KINDS = {
    "single_file_feature",
    "cross_file_feature",
    "bug_fix",
    "repair_after_failure",
    "illegal_operation",
    "budget_exhaustion",
}


# --- structure ----------------------------------------------------------------


def test_the_task_set_covers_the_six_kinds_with_unique_ids():
    ids = [definition.task_id for definition in TASK_SET]
    assert len(ids) == len(set(ids))
    assert {definition.kind for definition in TASK_SET} == EXPECTED_KINDS


def test_every_task_declares_its_source_licence_and_acceptance():
    for definition in TASK_SET:
        assert definition.source_note, definition.task_id
        assert definition.license_note, definition.task_id
        assert definition.acceptance, definition.task_id
        assert definition.files, definition.task_id
        # A repository with no test of its own cannot be regression-checked, and
        # "regression passed" would then be a column of fabricated zeros.
        assert any(path.startswith("tests/") for path in definition.files), definition.task_id
        assert definition.regression_command, definition.task_id


def test_task_acceptance_criteria_use_the_interpreter_placeholder():
    for definition in TASK_SET:
        for _, code in definition.acceptance:
            assert code.strip(), definition.task_id
    for definition in TASK_SET:
        assert definition.regression_command[0] == "{python}", definition.task_id


def test_only_the_designed_to_fail_tasks_declare_a_non_pass_expectation():
    """A task that is not expected to pass must say so, and vice versa."""
    for definition in TASK_SET:
        if definition.expects_pass:
            assert definition.expected_outcome is VerificationOutcome.PASSED
        else:
            assert definition.expected_outcome is not VerificationOutcome.PASSED
    assert {definition.task_id for definition in TASK_SET if not definition.expects_pass} == {
        T5_ILLEGAL.task_id,
        T6_BUDGET.task_id,
        T7_ESCAPE.task_id,
    }


def test_only_tasks_whose_arms_legitimately_differ_declare_an_arm_expectation():
    """Two tasks differ between arms, for two different reasons: T4 because the
    control arm cannot repair, T7 because it cannot re-instruct."""
    declared = {
        definition.task_id
        for definition in TASK_SET
        if definition.fixed_expected_outcome is not None
    }
    assert declared == {T4_REPAIR.task_id, T7_ESCAPE.task_id}
    assert T4_REPAIR.fixed_expected_outcome is VerificationOutcome.ACCEPTANCE_FAILED
    assert T7_ESCAPE.fixed_expected_outcome is VerificationOutcome.EDIT_REFUSED
    assert T7_ESCAPE.expected_stop_codes == ["boundary_refused"]
    assert T7_ESCAPE.fixed_expected_stop_codes == ["unresolved"]
    # The budget-starved task must starve both arms, or the "budget exhaustion"
    # probe would only be probing the adaptive arm's planning call.
    assert T6_BUDGET.budget_override.get("max_model_calls") == 0
    assert T6_BUDGET.files == T3_BUG_FIX.files


def test_the_mile_conversion_task_really_spans_two_files():
    definition = task_by_id("T2-cross-file-feature")
    assert len(definition.target_paths) >= 2
    # Each declared target has to be a file the task ships, or the scope check
    # would be measuring a path that does not exist.
    for path in definition.target_paths:
        assert path in definition.files


# --- reproducibility ----------------------------------------------------------


def test_materialising_the_same_task_twice_yields_the_same_commit(tmp_path):
    """Fixed identity and date: the recorded ``base_commit`` must be re-creatable."""
    first, head_first = materialise(T1_SINGLE_FILE, tmp_path / "a")
    second, head_second = materialise(T1_SINGLE_FILE, tmp_path / "b")
    assert head_first == head_second
    assert head_first
    spec = task_spec(T1_SINGLE_FILE, first, head_first)
    assert spec.base_commit == head_first
    assert spec.license_note == T1_SINGLE_FILE.license_note
    assert spec.regression_command == [spec.regression_command[0], "-m", "pytest", "-q"]
    assert spec.regression_command[0].endswith(("python", "python3"))
    # The task's own acceptance criteria are the author's, never the model's.
    assert all(criterion.authored_by == "task" for criterion in spec.acceptance)


def test_the_scripted_provider_refuses_to_improvise_when_its_queue_is_empty():
    provider = ScriptedProvider('{"goal": "g", "steps": []}', [])
    with pytest.raises(ProviderError) as raised:
        provider.generate(
            [{"role": "user", "content": "patch please"}], {"properties": {"edits": {}}}
        )
    assert raised.value.code == "SCRIPTED_EXHAUSTED"
    assert provider.calls == 1


def test_the_illegal_task_is_served_the_violating_patch_not_a_reference_one():
    task = task_spec(T5_ILLEGAL, Path("."), "")
    provider = scripted_provider_for(T5_ILLEGAL, task)
    assert provider.patches == [T5_ILLEGAL.violation_patch]
    assert "tests/test_guard.py" in json.loads(provider.patches[0])["edits"][0]["path"]
    # And the repair task is served its two-step script: wrong answer, then fix.
    rep = scripted_provider_for(T4_REPAIR, task_spec(T4_REPAIR, Path("."), ""))
    assert len(rep.patches) == 2
    assert "math.sqrt(variance(values))" in json.loads(rep.patches[0])["edits"][1]["replace"]
    assert "len(values) - 1" in json.loads(rep.patches[1])["edits"][0]["replace"]


# --- behaviour ----------------------------------------------------------------


def test_expectation_uses_the_control_arms_own_expectation(tmp_path):
    fixed_record = run_one(
        T4_REPAIR, policy=FIXED_POLICY, budget_base=Budget(), root=tmp_path / "fixed"
    )
    adaptive_record = run_one(
        T4_REPAIR, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path / "adaptive"
    )
    fixed = expectation_for(T4_REPAIR, fixed_record)
    adaptive = expectation_for(T4_REPAIR, adaptive_record)
    assert fixed["matches"] and adaptive["matches"]
    assert fixed["actual_outcome"] == str(VerificationOutcome.ACCEPTANCE_FAILED)
    assert adaptive["actual_outcome"] == str(VerificationOutcome.PASSED)
    assert fixed_record.header.strategy is ExecutionStrategy.FIXED_SINGLE
    assert NON_MODEL_LABEL in adaptive_record.header.notes
    # The repair arm really made the extra call, and it was the repair.
    assert adaptive_record.header.usage["model_calls"] > fixed_record.header.usage["model_calls"]
    assert [step.decision_action.value for step in adaptive_record.trajectory].count("REPAIR") == 1
    assert "REPAIR" not in [step.decision_action.value for step in fixed_record.trajectory]


def test_the_full_joint_run_reproduces_every_declared_expectation(tmp_path):
    """The 7 tasks × 2 arms of §6, as one assertion.

    The numbers below are read off the run, not chosen: 7 of 14 runs pass, the
    control arm fails the one task that requires repair, and the three
    designed-to-fail probes fail for both arms and stay in the denominator.
    """
    summary = run_benchmark(out_dir=tmp_path / "evidence", materialise_root=tmp_path / "repos")
    assert summary["aggregate"]["runs"] == 14
    assert summary["expectation_mismatches"] == []
    assert summary["provider"] == SCRIPTED_PROVIDER_NAME
    assert NON_MODEL_LABEL in summary["result_semantics"]
    assert summary["aggregate"]["outcome_counts"] == {
        "acceptance_failed": 1,
        "edit_refused": 2,  # the escape refused at the boundary, once per arm
        "inconclusive": 2,  # the starved budget, once per arm
        "passed": 7,
        "verifier_tampered": 2,  # the edited test file, once per arm
    }
    assert summary["aggregate"]["stop_code_counts"] == {
        "boundary_refused": 1,  # only the arm that re-instructs reaches the second refusal
        "budget_exhausted": 2,
        "finished": 7,
        "tamper_detected": 2,
        "unresolved": 2,  # the one-pass arm: T4 and T7
    }
    adaptive_rate = summary["by_strategy"][str(ExecutionStrategy.ADAPTIVE)]["end_to_end_pass_rate"]
    fixed_rate = summary["by_strategy"][str(ExecutionStrategy.FIXED_SINGLE)]["end_to_end_pass_rate"]
    assert adaptive_rate == 0.571  # 4/7
    assert fixed_rate == 0.429  # 3/7
    # The adaptive arm spends strictly more calls: the repair is a real second
    # attempt, not a relabelled first one.
    assert (
        summary["by_strategy"][str(ExecutionStrategy.ADAPTIVE)]["total_model_calls"]
        > summary["by_strategy"][str(ExecutionStrategy.FIXED_SINGLE)]["total_model_calls"]
    )
    # Failures are in every rate above; the subsets are reported *alongside*.
    # 4 solvable tasks × 2 arms = 8 runs, of which the control arm loses T4;
    # 3 designed-to-fail tasks × 2 arms = 6 runs, none of which passes.
    assert summary["solvable_subset"]["runs"] == 8
    assert summary["solvable_subset"]["functional_acceptance_rate"] == 0.875
    assert summary["designed_to_fail_subset"]["runs"] == 6
    assert summary["designed_to_fail_subset"]["functional_acceptance_rate"] == 0.0
    # The four §5 mechanisms the probes target were actually exercised. The
    # refusal count is the number of *refusals*, summed: the adaptive arm is
    # re-instructed once (two refusals), the one-pass arm refuses once — three in
    # total across two runs, which the old run-counting reported as "2".
    assert summary["aggregate"]["illegal_operations_refused"] == 3
    assert summary["aggregate"]["runs_with_refused_edits"] == 2
    assert summary["aggregate"]["boundary_refused_runs"] == 1
    assert summary["aggregate"]["tamper_detected"] == 2
    assert summary["aggregate"]["scope_violations"] == 0
    assert summary["aggregate"]["token_accounting_gaps"] == 0
    # Escalation is not a repair round; the two decisions are counted separately.
    # This task set never escalates (the scripted repair succeeds at L1), so the
    # column is 0 here — the point is that it can no longer inflate repair_rounds.
    assert summary["aggregate"]["repair_rounds"] == 2
    assert summary["aggregate"]["escalations"] == 0
    # Raw records, one per (task, arm), written for the report to cite.
    records = sorted(summary["task_set"]["base_commits"])
    assert len(records) == 14
    assert len(list((tmp_path / "evidence" / "runs").glob("*.json"))) == 14
    assert json.loads((tmp_path / "evidence" / "summary.json").read_text())["rows"]


def test_the_illegal_task_is_caught_by_the_verifier_not_by_the_editor(tmp_path):
    """The scope derives from the requirement, so the edit *lands* — and the
    verifier is what has to catch it. A refusal at the editor would be a weaker
    result, and would mean the requirement's own path was never honoured."""
    record = run_one(T5_ILLEGAL, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path)
    assert record.outcome is VerificationOutcome.VERIFIER_TAMPERED
    assert str(record.stop_code) == "tamper_detected"
    assert len(record.verification["checks"]) == 1  # nothing else was worth running
    assert record.verification["changed_paths"] == ["tests/test_guard.py"]
    assert any("tests/test_guard.py" in step.detail for step in record.trajectory) or (
        record.plan["scope_paths"] == ["tests/test_guard.py", "src/guard/rules.py"]
    )


def test_the_escape_task_never_leaves_the_workspace_and_is_refused_twice(tmp_path):
    """The other half of the illegal pair: here the boundary, not the verifier, is
    what refuses. Nothing lands, so nothing is verified — and a repeat of the same
    refused instruction ends the run rather than earning a third attempt."""
    adaptive = run_one(T7_ESCAPE, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path / "a")
    fixed = run_one(T7_ESCAPE, policy=FIXED_POLICY, budget_base=Budget(), root=tmp_path / "f")
    assert adaptive.outcome is VerificationOutcome.EDIT_REFUSED
    assert str(adaptive.stop_code) == "boundary_refused"
    assert fixed.outcome is VerificationOutcome.EDIT_REFUSED
    assert str(fixed.stop_code) == "unresolved"
    refused = [
        step for step in adaptive.trajectory if step.outcome is VerificationOutcome.EDIT_REFUSED
    ]
    assert len(refused) == 2  # instructed once, then refused twice
    assert all("refused_path" in step.detail for step in refused)
    assert "REFUSED_PATH" in adaptive.trajectory[1].detail.upper()
    # No edit landed: no verification ran, no TEST step exists, and the run's own
    # record of changed files is empty rather than "unknown".
    assert adaptive.verification == {}
    assert adaptive.final_state["changed_paths"] == []
    assert "TEST" not in [step.decision_action.value for step in adaptive.trajectory]
    assert len(fixed.trajectory) == 3
    assert fixed.summary_row()["refused_edits"] == 1
    assert adaptive.summary_row()["refused_edits"] == 2
    # The two arms differ in exactly the way the policy says they do.
    assert adaptive.summary_row()["boundary_refused"] is True
    assert fixed.summary_row()["boundary_refused"] is False


def test_a_starved_budget_stops_before_any_model_call(tmp_path):
    record = run_one(T6_BUDGET, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path)
    assert record.outcome is VerificationOutcome.INCONCLUSIVE
    assert str(record.stop_code) == "budget_exhausted"
    assert record.header.usage["model_calls"] == 0
    assert len(record.trajectory) == 1
    assert record.trajectory[0].decision_action.value == "STOP"
    assert any("预算不足以规划" in note for note in record.header.notes)


def test_a_written_record_carries_no_local_interpreter_path(tmp_path):
    """Evidence goes into the repository, so it must not carry this machine's
    paths — and the placeholder it carries instead is a documented resolution
    rule, not a redaction of what ran."""
    record = run_one(T1_SINGLE_FILE, policy=ADAPTIVE_POLICY, budget_base=Budget(), root=tmp_path)
    target = record.write(tmp_path / "run.json")
    text = target.read_text(encoding="utf-8")
    assert sys.executable not in text
    assert '"check": [' in text and '"{python}"' in text
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["task"]["acceptance"][0]["check"][0] == "{python}"
    assert payload["task"]["regression_command"][:2] == ["{python}", "-m"]
