"""Real-repository tasks (§1): provenance, the task set, and what stays hidden.

Three things have to hold for a third-party task to be worth anything in a
report, and each is asserted here rather than assumed:

* the *provenance* is checkable — a pinned commit, a tree digest anyone can
  recompute with git alone, a licence, and a measured baseline of the repository's
  own suite. A digest that cannot be re-derived is a claim, not a record;
* the *task set* is complete and honest — every task names a registered pin,
  declares whose acceptance decides it, and carries the author's expectations;
* the *grader* is not in the model's context — a failed hidden acceptance
  criterion reports that it failed, never the command or its output.

The network is not used anywhere in this file: the cache is exercised only when
it is already present on this host, and the "no cache" path is asserted to fail
with an actionable error instead of silently cloning.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from optimind.coding_agent.real_repos import (
    PYTEST_TEMPLATE,
    REGISTRY,
    RepoCacheError,
    archive_digest,
    fetch,
    inspect,
    manifest,
    materialise_into,
    pin_for,
    repo_dir,
    tracked_files,
)
from optimind.coding_agent.real_tasks import REAL_TASK_SET, real_task_by_id
from optimind.coding_agent.runner import feedback_from
from optimind.coding_agent.tasks import acceptance_of, task_spec
from optimind.coding_agent.types import AcceptanceCriterion, VerificationOutcome
from optimind.coding_agent.verification import (
    CheckKind,
    CheckOutcome,
    VerificationReport,
)

# --- provenance -----------------------------------------------------------------


def test_every_pin_records_a_third_party_recomputable_revision():
    for key, pin in REGISTRY.items():
        assert pin.key == key
        assert pin.url.startswith("https://")
        assert len(pin.commit) == 40 and set(pin.commit) <= set("0123456789abcdef")
        assert pin.tree_digest.startswith("sha256:") and len(pin.tree_digest) == 71
        assert pin.license_id and pin.license_note
        assert pin.tracked_files > 0
        assert pin.test_command and pin.test_baseline
        assert pin.test_baseline_failures >= 0 and pin.test_baseline_skipped >= 0
        assert pin.test_seconds > 0
        # A pin without a measured environment note is a number without a context.
        assert pin.test_env_note


def test_the_manifest_block_names_the_command_that_reproduces_the_digest():
    block = manifest(["click"])[0]
    assert block["commit"] == REGISTRY["click"].commit
    assert block["tree_digest_command"] == "git archive --format=tar HEAD | shasum -a 256"
    assert block["cache"]["present"] in (True, False)  # a state, not an assumption


def test_an_unknown_pin_lists_the_registered_keys():
    with pytest.raises(ValueError, match="未知仓库") as error:
        pin_for("nope")
    assert "click" in str(error.value) and "boltons" in str(error.value)


def test_archive_digest_is_recomputable_and_stable(tmp_path: Path):
    """The provenance primitive, on a repository this test owns (no network)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "file.txt").write_text("content\n", encoding="utf-8")
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run([*git, "add", "file.txt"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.email=bench@example.invalid",
            "-c",
            "user.name=bench",
            "commit",
            "--quiet",
            "-m",
            "one",
        ],
        check=True,
    )
    first = archive_digest(repo)
    assert first == archive_digest(repo)
    assert tracked_files(repo) == 1
    # A different tree, a different digest: the value really is about the content.
    (repo / "file.txt").write_text("content\nmore\n", encoding="utf-8")
    subprocess.run([*git, "add", "file.txt"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.email=bench@example.invalid",
            "-c",
            "user.name=bench",
            "commit",
            "--quiet",
            "-m",
            "two",
        ],
        check=True,
    )
    assert archive_digest(repo) != first


def test_a_missing_cache_is_an_error_that_says_how_to_fix_it(tmp_path: Path):
    with pytest.raises(RepoCacheError) as error:
        materialise_into(REGISTRY["boltons"], tmp_path / "dest", cache=tmp_path / "empty")
    message = str(error.value)
    assert "不在缓存中" in message
    # The instruction is in the error, because a benchmark run on an offline
    # machine is a normal situation, not a bug report.
    assert "real_repos fetch --repo boltons" in message
    assert not (tmp_path / "dest").exists()


def test_a_cache_holding_a_different_revision_is_refused_not_re_cloned(tmp_path: Path):
    """``fetch`` on a mismatched cache must not quietly replace the evidence."""
    cache = tmp_path / "cache"
    target = repo_dir(REGISTRY["boltons"], cache)
    target.mkdir(parents=True)
    (target / "file.txt").write_text("not boltons\n", encoding="utf-8")
    git = ["git", "-C", str(target)]
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run([*git, "add", "file.txt"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.email=bench@example.invalid",
            "-c",
            "user.name=bench",
            "commit",
            "--quiet",
            "-m",
            "wrong",
        ],
        check=True,
    )
    with pytest.raises(RepoCacheError) as error:
        fetch(REGISTRY["boltons"], cache=cache)
    assert "不符" in str(error.value)


def test_the_checked_out_cache_matches_every_recorded_claim():
    """Host-local: skipped when this machine never fetched the pin."""
    for key, pin in REGISTRY.items():
        state = inspect(pin)
        if not state.present:
            pytest.skip(f"{key} 未在本机缓存中抓取，跳过缓存一致性检查")
        assert state.ok, state.problems


def test_materialisation_reproduces_the_pinned_commit_offline(tmp_path: Path):
    """Host-local: the clone carries the pinned commit and says where it came from."""
    pin = REGISTRY["itsdangerous"]
    if not inspect(pin).present:
        pytest.skip("itsdangerous 未在本机缓存中抓取，跳过物化检查")
    path, head = materialise_into(pin, tmp_path / "dest")
    assert head == pin.commit
    assert path.exists()
    origin = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert origin == pin.url
    # No new commit: the workspace starts at the upstream revision itself.
    status = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status.strip() == ""


# --- the task set ---------------------------------------------------------------


def test_the_real_task_set_is_complete_and_registered():
    assert len(REAL_TASK_SET) >= 6
    ids = [definition.task_id for definition in REAL_TASK_SET]
    assert len(ids) == len(set(ids))
    for definition in REAL_TASK_SET:
        assert definition.real_repo in REGISTRY, definition.task_id
        assert not definition.files, "真实仓库任务的 files 必须为空（仓库来自缓存）"
        # Whose acceptance decides the outcome, and that it is not quoted back.
        assert definition.redact_acceptance_detail, definition.task_id
        assert definition.acceptance, definition.task_id
        assert definition.regression_command == PYTEST_TEMPLATE
        assert definition.target_paths, definition.task_id
        assert definition.protected_paths
        assert definition.expected_outcome is not None
        assert definition.expected_stop_codes
        assert definition.reference_patches, definition.task_id
        assert definition.kind and definition.title and definition.requirement


def test_every_real_task_quotes_its_pin_in_the_source_note():
    for definition in REAL_TASK_SET:
        pin = REGISTRY[definition.real_repo]
        assert pin.version in definition.source_note, definition.task_id
        assert pin.url in task_spec(definition, Path("/tmp/x"), "deadbeef").notes


def test_every_real_task_targets_paths_that_exist_in_the_pin():
    """A declared target path that is not in the repository is a typo, not a scope."""
    for definition in REAL_TASK_SET:
        pin = REGISTRY[definition.real_repo]
        if not inspect(pin).present:
            pytest.skip(f"{pin.key} 未在本机缓存中抓取，跳过目标路径检查")
        root = repo_dir(pin)
        for path in definition.target_paths:
            assert (root / path).is_file(), f"{definition.task_id}: {path} 不存在于 {pin.key}"


def test_the_task_set_draws_the_acceptance_from_the_author_with_redaction():
    for definition in REAL_TASK_SET:
        criteria = acceptance_of(definition)
        assert criteria
        for criterion in criteria:
            assert criterion.authored_by == "task"
            assert criterion.disclosure == "redacted"
            # The criterion is a program, and it is the author's, not the model's.
            assert criterion.check[0] == sys.executable
            assert "{python}" not in criterion.check[-1]


def test_an_unknown_real_task_id_is_refused():
    with pytest.raises(ValueError, match="未知真实仓库任务"):
        real_task_by_id("R99-nope")


# --- what the model is allowed to see -------------------------------------------


def test_a_failed_hidden_criterion_reports_failure_without_the_command_or_output():
    secret_command = "print('THE-AUTHOR-ASSERTION-THAT-MUST-NOT-LEAK')"
    report = VerificationReport(
        outcome=VerificationOutcome.ACCEPTANCE_FAILED,
        checks=[
            CheckOutcome(
                kind=CheckKind.ACCEPTANCE,
                name="A1",
                outcome=VerificationOutcome.ACCEPTANCE_FAILED,
                detail="命令返回 1；输出：deadbeef",
                argv=[sys.executable, "-c", secret_command],
                exit_code=1,
                output_digest="deadbeef",
                disclosure="redacted",
            )
        ],
        evidence=[],
        changed_paths=["src/x.py"],
        protected_paths=[],
        scope_paths=["src/x.py"],
    )
    lines = feedback_from(report)
    text = "\n".join(lines)
    assert "acceptance_failed" in text
    assert "disclosure=redacted" in text
    assert secret_command not in text
    assert "deadbeef" not in text
    assert sys.executable not in text


def test_a_verbatim_check_still_quotes_its_command():
    """The redaction is opt-in per criterion: model-authored checks stay verbatim."""
    report = VerificationReport(
        outcome=VerificationOutcome.REGRESSION_FAILED,
        checks=[
            CheckOutcome(
                kind=CheckKind.REGRESSION,
                name="original_suite",
                outcome=VerificationOutcome.REGRESSION_FAILED,
                detail="退出码 1",
                argv=[sys.executable, "-m", "pytest", "-q"],
                exit_code=1,
            )
        ],
        evidence=[],
        changed_paths=[],
        protected_paths=[],
        scope_paths=[],
    )
    text = "\n".join(feedback_from(report))
    assert "-m pytest -q" in text


def test_a_model_authored_criterion_is_never_redacted():
    """Redaction is for the author's criteria: the model's own checks stay verbatim."""
    authored_by_model = AcceptanceCriterion(
        criterion_id="P1",
        description="模型自拟的验证条件",
        check=[sys.executable, "-c", "print('model check')"],
        authored_by="model",
    )
    assert authored_by_model.disclosure == "verbatim"
