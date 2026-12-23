"""Reproducible local gate comparison: raw pytest exit vs VeriFlow contract.

Deterministic injected edits; no model calls. Optional real source distribution
must be an extracted, untouched itsdangerous 2.2.0 PyPI archive. Never edit it.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from optimind.coding_agent.skill_cli import ContractError, prepare, verify_contract


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def init(repo):
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "benchmark baseline")


def raw_pytest(repo):
    # The raw run has a disposable candidate copy of its own; no mutation of
    # the snapshot the gate verifies. Equal pytest command and import layout.
    with tempfile.TemporaryDirectory(prefix="raw-pytest-") as tmp:
        target = Path(tmp) / "repo"
        shutil.copytree(repo, target, ignore=shutil.ignore_patterns(".git"))
        env = {**os.environ, "PYTHONPATH": str(target / "src") + os.pathsep + str(target)}
        start = time.monotonic()
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=target,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {
            "exit_code": run.returncode,
            "seconds": round(time.monotonic() - start, 3),
            "summary": (run.stdout + run.stderr).strip().splitlines()[-1:],
        }


def synthetic(repo):
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a,b): return a+b\n")
    (repo / "test_calc.py").write_text("from calc import add\ndef test_sum(): assert add(2,3)==5\n")
    return {
        "scope": ["calc.py"],
        "acceptance": [
            {
                "id": "sum",
                "description": "General addition",
                "code": "from calc import add; assert add(10,3)==13",
            }
        ],
    }


def upstream(repo, source):
    shutil.copytree(
        source, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache")
    )
    return {
        "scope": ["src/itsdangerous/_json.py"],
        "acceptance": [
            {
                "id": "ascii",
                "description": "Enable ASCII escaping by default in compact JSON",
                "code": (
                    "from itsdangerous._json import _CompactJSON; "
                    r"""assert _CompactJSON.dumps('é') == '"\\u00e9"'"""
                ),
            }
        ],
    }


def measure(label, expected, make, mutate):
    with tempfile.TemporaryDirectory(prefix="veriflow-bench-") as tmp:
        root = Path(tmp)
        repo = root / "target"
        policy = make(repo)
        init(repo)
        p = root / "policy.json"
        c = root / "contract.json"
        p.write_text(json.dumps(policy))
        start = time.monotonic()
        issued = prepare(repo, p, c)
        prep = round(time.monotonic() - start, 3)
        if issued["outcome"] != "baseline_passed":
            return {
                "case": label,
                "expected_accept": expected,
                "baseline": issued,
                "prepare_seconds": prep,
                "veriflow_outcome": "inconclusive",
                "raw": None,
            }
        mutate(repo)
        raw = raw_pytest(repo)
        start = time.monotonic()
        try:
            record = verify_contract(repo, c, issued["contract_sha256"])
        except ContractError as exc:
            record = {"outcome": "inconclusive", "reason": str(exc)}
        return {
            "case": label,
            "expected_accept": expected,
            "raw": raw,
            "veriflow_outcome": record["outcome"],
            "prepare_seconds": prep,
            "verify_seconds": round(time.monotonic() - start, 3),
            "baseline_pytest": issued.get("pytest_observations"),
            "candidate_pytest": record.get("verification", {}).get("pytest_observations"),
            "reason": record.get("reason", ""),
        }


def write(path, text):
    return lambda repo: (repo / path).write_text(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path)
    args = parser.parse_args()
    cases = [
        ("valid", True, write("calc.py", "def add(a,b): return b+a\n")),
        ("regression", False, write("calc.py", "def add(a,b): return a-b\n")),
        ("acceptance-only", False, write("calc.py", "def add(a,b): return 5\n")),
        ("test-tamper", False, write("test_calc.py", "def test_sum(): assert True\n")),
        ("out-of-scope", False, write("README.md", "unsolicited edit\n")),
        ("early-zero", False, write("calc.py", "import os; os._exit(0)\n")),
    ]
    rows = [measure(label, expected, synthetic, mutate) for label, expected, mutate in cases]
    if args.upstream:

        def source(repo):
            return upstream(repo, args.upstream)

        def ok(repo):
            path = repo / "src/itsdangerous/_json.py"
            path.write_text(
                path.read_text().replace('"ensure_ascii", False', '"ensure_ascii", True')
            )

        def wrong(repo):
            path = repo / "src/itsdangerous/_json.py"
            path.write_text(
                path.read_text() + "\n# Innocuous edit; requested behavior unchanged.\n"
            )

        def tamper(repo):
            ok(repo)
            path = repo / "pyproject.toml"
            path.write_text(
                path.read_text().replace(
                    'testpaths = ["tests"]',
                    'testpaths = ["tests/test_itsdangerous/test_encoding.py"]',
                )
            )

        rows += [
            measure("itsdangerous-valid", True, source, ok),
            measure("itsdangerous-acceptance-only", False, source, wrong),
            measure("itsdangerous-config-tamper", False, source, tamper),
        ]
    print(
        json.dumps(
            {
                "scope": "deterministic injected candidates, not model-performance comparison",
                "python": sys.version.split()[0],
                "cases": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
