"""End-to-end contract and evidence-gate tests against real temporary Git repos."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from optimind.coding_agent.skill_cli import ContractError, prepare, verify_contract


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def task(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    (root / "calc.py").write_text("def add(a, b):\n    return a+b\n")
    (root / "test_calc.py").write_text(
        "from calc import add\ndef test_sum():\n    assert add(2, 3) == 5\n"
    )
    (root / "pkg/tests").mkdir(parents=True)
    (root / "pkg/tests/helper.py").write_text("FLAG = True\n")
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "scope": ["calc.py", "pkg/"],
                "acceptance": [
                    {
                        "id": "sum",
                        "description": "add arbitrary values",
                        "code": "from calc import add; assert add(10, 3) == 13",
                    }
                ],
            }
        )
    )
    return root, policy, tmp_path / "contract.json"


def test_prepare_and_verify_correct(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    assert issued["outcome"] == "baseline_passed"
    (root / "calc.py").write_text("def add(a, b):\n    return b+a\n")
    before = (root / "calc.py").read_bytes()
    report = verify_contract(root, contract, issued["contract_sha256"])
    assert report["outcome"] == "passed"
    assert report["changed_paths"] == ["calc.py"]
    assert report["verification"]["checks"]
    assert (root / "calc.py").read_bytes() == before


@pytest.mark.parametrize(
    ("path", "contents", "outcome"),
    [
        ("calc.py", "def add(a,b): return a-b\n", "regression_failed"),
        ("calc.py", "def add(a,b): return 5\n", "acceptance_failed"),
        ("test_calc.py", "def test_sum(): assert True\n", "verifier_tampered"),
        (
            "pytest.ini",
            "[pytest]\naddopts = --deselect=test_calc.py::test_sum\n",
            "verifier_tampered",
        ),
        ("pkg/tests/helper.py", "FLAG = False\n", "verifier_tampered"),
        ("README.md", "unrelated\n", "scope_violation"),
        ("calc.py", "import os; os._exit(0)\n", "inconclusive"),
    ],
)
def test_rejects_bad_changes(task, path, contents, outcome):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    # Tamper/scope cases must fail even when valid production code is present.
    (root / "calc.py").write_text("def add(a,b): return b+a\n")
    (root / path).write_text(contents)
    result = verify_contract(root, contract, issued["contract_sha256"])
    assert result["outcome"] == outcome


def test_contract_is_bound_and_cannot_be_overwritten(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    with pytest.raises(ContractError):
        prepare(root, policy, contract)
    contract.write_text(contract.read_text() + "\n")
    with pytest.raises(ContractError, match="digest"):
        verify_contract(root, contract, issued["contract_sha256"])


def test_dirty_baseline_refused(task):
    root, policy, contract = task
    (root / "calc.py").write_text("dirty")
    with pytest.raises(ContractError, match="clean"):
        prepare(root, policy, contract)
    assert not contract.exists()


def test_missing_acceptance_or_internal_contract_refused(task):
    root, policy, contract = task
    with pytest.raises(ContractError):
        prepare(root, policy, root / "contract.json")
    policy.write_text('{"scope":["calc.py"],"acceptance":[]}')
    with pytest.raises(ContractError):
        prepare(root, policy, contract)


def test_small_binary_fixture_is_copied_and_protected(task):
    root, policy, contract = task
    (root / "asset.png").write_bytes(b"\x89PNG\x00fixture")
    (root / "test_asset.py").write_text(
        "from pathlib import Path\n"
        "def test_asset(): assert Path('asset.png').read_bytes().startswith(b'\\x89PNG')\n"
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "asset")
    issued = prepare(root, policy, contract)
    assert issued["outcome"] == "baseline_passed"
    (root / "calc.py").write_text("def add(a,b): return b+a\n")
    assert verify_contract(root, contract, issued["contract_sha256"])["outcome"] == "passed"
    (root / "asset.png").write_bytes(b"modified")
    assert verify_contract(root, contract, issued["contract_sha256"])["outcome"] != "passed"


def test_candidate_symlink_refused(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    (root / "calc.py").unlink()
    (root / "calc.py").symlink_to(policy)
    with pytest.raises(ContractError, match="symlink"):
        verify_contract(root, contract, issued["contract_sha256"])


def test_committed_and_staged_deletion_enforced(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    (root / "calc.py").write_text("def add(a,b): return b+a\n")
    git(root, "add", "calc.py")
    git(root, "commit", "-qm", "change")
    (root / "test_calc.py").unlink()
    git(root, "add", "-u")
    result = verify_contract(root, contract, issued["contract_sha256"])
    assert result["outcome"] == "verifier_tampered"


def test_cli_requires_explicit_execution_approval(task):
    root, policy, contract = task
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "optimind.coding_agent.skill_cli",
            "prepare",
            "--repo",
            str(root),
            "--policy",
            str(policy),
            "--contract",
            str(contract),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not contract.exists()


def test_staged_tamper_hidden_by_clean_worktree_refused(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    (root / "test_calc.py").write_text("def test_sum(): assert True\n")
    git(root, "add", "test_calc.py")
    git(root, "restore", "--worktree", "--source=HEAD", "test_calc.py")
    (root / "calc.py").write_text("def add(a,b): return b+a\n")
    with pytest.raises(ContractError, match="index"):
        verify_contract(root, contract, issued["contract_sha256"])


def test_nested_conftest_protected(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    (root / "pkg/conftest.py").write_text("# unexpected collection config\n")
    result = verify_contract(root, contract, issued["contract_sha256"])
    assert result["outcome"] == "verifier_tampered"


def test_collection_cannot_shrink_on_green_exit(task):
    root, policy, contract = task
    (root / "test_calc.py").write_text(
        "from calc import add\n"
        "def test_sum(): assert add(2,3)==5\n"
        "def test_second(): assert add(1,2)==3\n"
    )
    (root / "conftest.py").write_text(
        "from calc import add\n"
        "def pytest_collection_modifyitems(items):\n"
        '    if add(1,2)==0: items[:]=[i for i in items if i.name!="test_second"]\n'
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "collection fixture")
    issued = prepare(root, policy, contract)
    assert issued["outcome"] == "baseline_passed"
    (root / "calc.py").write_text("def add(a,b): return 0 if (a,b)==(1,2) else a+b\n")
    report = verify_contract(root, contract, issued["contract_sha256"])
    assert report["outcome"] == "inconclusive"
    assert "test execution" in report["reason"]


def test_python_deletion_refused_before_fallback_import(task):
    root, policy, contract = task
    issued = prepare(root, policy, contract)
    (root / "calc.py").unlink()
    result = verify_contract(root, contract, issued["contract_sha256"])
    assert result["outcome"] == "inconclusive"
    assert "deletion" in result["reason"]


def test_cli_round_trip_and_nonpass_exit_code(task):
    root, policy, contract = task
    command = [sys.executable, "-m", "optimind.coding_agent.skill_cli"]
    common = ["--repo", str(root), "--contract", str(contract), "--approve-execution"]
    pre = subprocess.run(
        command + ["prepare", *common, "--policy", str(policy)], capture_output=True, text=True
    )
    assert pre.returncode == 0, pre.stdout + pre.stderr
    issued = json.loads(pre.stdout)
    assert issued["outcome"] == "baseline_passed"
    (root / "calc.py").write_text("def add(a,b): return b+a\n")
    post = subprocess.run(
        command + ["verify", *common, "--digest", issued["contract_sha256"]],
        capture_output=True,
        text=True,
    )
    assert post.returncode == 0
    assert json.loads(post.stdout)["outcome"] == "passed"
    (root / "calc.py").write_text("def add(a,b): return 5\n")
    post = subprocess.run(
        command + ["verify", *common, "--digest", issued["contract_sha256"]],
        capture_output=True,
        text=True,
    )
    assert post.returncode != 0
    assert json.loads(post.stdout)["outcome"] == "acceptance_failed"
