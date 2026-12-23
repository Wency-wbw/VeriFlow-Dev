"""Local evidence gate for a host coding agent; no model or cloud calls.

Only trusted Python/pytest repositories with complete, regular UTF-8 snapshots
and unchanged small media files are supported. Target code runs as the current
user: this
is not an OS security boundary. Keep the approved contract digest separately.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import importlib.metadata
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path, PurePosixPath

from optimind.coding_agent.editing import Workspace
from optimind.coding_agent.repository import (
    MAX_FILE_BYTES,
    SKIP_DIR_PREFIXES,
    SKIP_DIRS,
    SKIP_FILE_SUFFIXES,
)
from optimind.coding_agent.types import AcceptanceCriterion
from optimind.coding_agent.verification import (
    PROTECTED_BY_DEFAULT,
    check_regression,
    protected_hits,
    shadowed_harness_modules,
    verify,
)

SCHEMA = "veriflow.skill.contract.v1"
MAX_FILES = 5000
MAX_BYTES = 32 * 1024 * 1024
MAX_POLICY = 64 * 1024
TIMEOUT = 120
MEDIA = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf"})
# Guard nested test helpers and common runner/config inputs as well as v1.0.1 defaults.
PROTECTED = (
    *PROTECTED_BY_DEFAULT,
    "*/tests/*",
    "*/test/*",
    "*/conftest.py",
    "*/pytest.ini",
    "*/tox.ini",
    "*/pyproject.toml",
    "*/setup.cfg",
    "*/setup.py",
    "*/requirements*.txt",
    "*/uv.lock",
    "*/poetry.lock",
    "*/Pipfile*",
    "*/noxfile.py",
    "*/Makefile",
    "*/.env*",
    "hashlib.py",
    "json.py",
    "*/hashlib.py",
    "*/json.py",
    ".github/",
    "*/.github/*",
    ".gitignore",
    "*/.gitignore",
    ".gitattributes",
    "*/.gitattributes",
    "setup.py",
    "uv.lock",
    "poetry.lock",
    "Pipfile*",
    "requirements*.txt",
    ".env*",
    "noxfile.py",
    "Makefile",
)
LIMITS = (
    "Git-visible regular non-executable text and unchanged small media; ignored files excluded.",
    "No OS filesystem/network jail; run only trusted code or use external container isolation.",
    "Local unsigned evidence; same-user code can alter files or probes; keep digest externally.",
    "Verdict covers only declared tests/acceptance and snapshot, not universal correctness.",
    "Baseline and candidate require matching pytest counts and executed-node digest; no skips.",
    "No LLM or cloud API calls by this CLI; the host agent may still consume tokens.",
)


class ContractError(ValueError):
    """Input or execution precondition prevents a reliable verdict."""


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def _git(root: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], env=env, check=True, capture_output=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ContractError(f"Git read failed: {type(exc).__name__}") from exc
    return result.stdout


def _repo(path: Path) -> Path:
    if os.name != "posix":
        raise ContractError("unsupported platform; use Linux or macOS")
    path = path.resolve()
    top = Path(os.fsdecode(_git(path, "rev-parse", "--show-toplevel")).strip()).resolve()
    if path != top:
        raise ContractError("--repo must be the Git repository root")
    return path


def _outside(root: Path, path: Path) -> Path:
    if path.is_symlink():
        raise ContractError("contract/policy symlink refused")
    resolved = path.resolve()
    if resolved.is_relative_to(root):
        raise ContractError("contract and policy must be outside the target repo")
    return resolved


def _path(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if (
        not name
        or p.is_absolute()
        or "\\" in name
        or ".." in p.parts
        or p.as_posix() != name
        or any(ord(c) < 32 for c in name)
    ):
        raise ContractError("unsupported or noncanonical Git path")
    if any(d in SKIP_DIRS or d.startswith(SKIP_DIR_PREFIXES) for d in p.parts[:-1]) or (
        p.suffix.lower() in SKIP_FILE_SUFFIXES and p.suffix.lower() not in MEDIA
    ):
        raise ContractError(f"unsupported snapshot file: {name}")
    return p


def _text(raw: bytes, name: str) -> bytes:
    if len(raw) > MAX_FILE_BYTES:
        raise ContractError(f"unsupported large file: {name}")
    if PurePosixPath(name).suffix.lower() in MEDIA:
        return raw
    if b"\x00" in raw:
        raise ContractError(f"unsupported binary file: {name}")
    try:
        raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ContractError(f"unsupported non-UTF-8 file: {name}") from exc
    return raw


def _limit(files: dict[str, bytes]) -> None:
    if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_BYTES:
        raise ContractError("unsupported repository size; snapshot limit exceeded")


def _base(root: Path, commit: str) -> dict[str, bytes]:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ContractError("invalid base commit")
    rows = _git(root, "ls-tree", "-rz", "--full-tree", commit).split(b"\0")
    if len(rows) > MAX_FILES + 1:
        raise ContractError("unsupported repository size")
    files = {}
    total = 0
    for row in filter(None, rows):
        meta, name_raw = row.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        name = name_raw.decode("utf-8")
        _path(name)
        if mode != "100644" or kind != "blob":
            raise ContractError(f"unsupported Git file mode (symlink/submodule/executable): {name}")
        size = int(_git(root, "cat-file", "-s", oid))
        total += size
        if size > MAX_FILE_BYTES or total > MAX_BYTES:
            raise ContractError(f"unsupported snapshot size: {name}")
        files[name] = _text(_git(root, "cat-file", "blob", oid), name)
    return files


def _read_regular(root: Path, name: str) -> bytes | None:
    path = root
    parts = _path(name).parts
    for i, part in enumerate(parts):
        path /= part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(mode):
            raise ContractError(f"symlink refused: {name}")
        if i < len(parts) - 1:
            if not stat.S_ISDIR(mode):
                raise ContractError(f"unsupported path collision: {name}")
        elif not stat.S_ISREG(mode) or mode & 0o111:
            raise ContractError(f"unsupported file mode: {name}")
    with path.open("rb") as file:
        return _text(file.read(MAX_FILE_BYTES + 1), name)


def _candidate(root: Path, base: dict[str, bytes]) -> dict[str, bytes]:
    if _git(root, "ls-files", "--unmerged", "-z"):
        raise ContractError("unmerged index; resolve conflicts first")
    # Base paths also catch committed/staged deletions and changes hidden by status flags.
    paths = set(base) | {
        p.decode("utf-8")
        for p in _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split(
            b"\0"
        )
        if p
    }
    if len(paths) > MAX_FILES:
        raise ContractError("unsupported repository size")
    result = {}
    total = 0
    for name in sorted(paths):
        data = _read_regular(root, name)
        if data is not None:
            result[name] = data
            total += len(data)
            if total > MAX_BYTES:
                raise ContractError("unsupported repository size")
    # A staged-only change must not be hidden by cleaner worktree bytes. For
    # staged paths, require their index contents to agree with the tested copy.
    index = {}
    for row in filter(None, _git(root, "ls-files", "--stage", "-z").split(b"\0")):
        meta, name_raw = row.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        name = name_raw.decode("utf-8")
        if mode != "100644" or stage != "0":
            raise ContractError(f"unsupported index mode or conflict: {name}")
        index[name] = oid
    staged = _git(root, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
    for name_raw in filter(None, staged.split(b"\0")):
        name = name_raw.decode("utf-8")
        oid = index.get(name)
        actual = result.get(name)
        if (oid is None and actual is not None) or (
            oid is not None
            and (
                actual is None
                or int(_git(root, "cat-file", "-s", oid)) != len(actual)
                or _git(root, "cat-file", "blob", oid) != actual
            )
        ):
            raise ContractError(f"index/worktree mismatch: {name}")
    return result


def _digest(files: dict[str, bytes]) -> str:
    return _sha(_json({name: _sha(data) for name, data in files.items()}))


def _load(path: Path) -> tuple[dict, bytes]:
    try:
        if path.is_symlink() or not path.is_file():
            raise ContractError("missing or invalid policy/contract file")
        with path.open("rb") as stream:
            raw = stream.read(MAX_POLICY + 1)
        if len(raw) > MAX_POLICY:
            raise ContractError("policy/contract exceeds size limit")
        value = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractError("invalid policy/contract JSON") from exc
    if not isinstance(value, dict):
        raise ContractError("policy/contract must be a JSON object")
    return value, raw


def _policy(value: dict) -> dict:
    if set(value) != {"scope", "acceptance"}:
        raise ContractError("policy requires exactly scope and acceptance")
    scope = value["scope"]
    if not isinstance(scope, list) or not scope:
        raise ContractError("explicit nonempty scope required")
    for item in scope:
        if not isinstance(item, str) or not item or any(c in item for c in "*?["):
            raise ContractError("scope must contain exact files or relative directory prefixes")
        _path(item.rstrip("/"))
    acceptance = value["acceptance"]
    if not isinstance(acceptance, list) or not acceptance or len(acceptance) > 10:
        raise ContractError("1–10 user-approved acceptance criteria required")
    ids = set()
    for item in acceptance:
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "description", "code"}
            or any(not isinstance(v, str) or not v.strip() for v in item.values())
        ):
            raise ContractError(
                "acceptance requires nonempty id, description, Python assertion code"
            )
        if item["id"] in ids:
            raise ContractError("duplicate acceptance id")
        ids.add(item["id"])
        try:
            tree = ast.parse(item["code"], mode="exec")
            compile(tree, "<acceptance>", "exec")
            if not any(
                isinstance(n, ast.Assert) and not isinstance(n.test, ast.Constant)
                for n in ast.walk(tree)
            ):
                raise ContractError("acceptance must contain a nonconstant assertion")
        except SyntaxError as exc:
            raise ContractError("invalid acceptance Python code") from exc
    return value


def _write(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _restore_media(root: Path, files: dict[str, bytes]) -> None:
    # Workspace intentionally omits these files. Restore unchanged bounded assets
    # before executing; no media edit is accepted by this edition.
    _write(root, {p: data for p, data in files.items() if PurePosixPath(p).suffix.lower() in MEDIA})


def _environment() -> str:
    versions = sorted(
        (dist.metadata.get("Name", ""), dist.version) for dist in importlib.metadata.distributions()
    )
    return _sha(
        _json(
            {
                "python": sys.executable,
                "version": sys.version,
                "packages": versions,
                "protected": PROTECTED,
                "command": ["python", "-m", "pytest", "-q"],
            }
        )
    )


def _check_target_not_installed(base: dict[str, bytes]) -> None:
    if "pyproject.toml" not in base:
        return
    try:
        name = tomllib.loads(base["pyproject.toml"].decode()).get("project", {}).get("name")
    except (ValueError, TypeError) as exc:
        raise ContractError("invalid pyproject.toml") from exc
    if isinstance(name, str):
        try:
            importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            return
        raise ContractError("target distribution installed; use fresh dependency-only environment")


def _ensure_copy(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        if _read_regular(root, name) != data:
            raise ContractError(f"workspace copy is incomplete or changed: {name}")


def _regression() -> list[str]:
    return [sys.executable, "-m", "pytest", "-q"]


def _public_check(check) -> dict:
    # Local output may contain project information; no upload or external telemetry.
    data = check.model_dump(mode="json")
    # Avoid exposing the host interpreter path or acceptance source in reports.
    data.pop("argv", None)
    return data


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()


def prepare(repo: Path, policy_path: Path, contract_path: Path) -> dict:
    """Freeze one user-approved contract after checking the unmodified baseline."""
    root = _repo(repo)
    policy_path, contract_path = _outside(root, policy_path), _outside(root, contract_path)
    if contract_path.exists():
        raise ContractError("contract already exists; refusing overwrite")
    policy = _policy(_load(policy_path)[0])
    base_commit = _head(root)
    if _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise ContractError("prepare requires a clean Git baseline")
    base = _base(root, base_commit)
    if _candidate(root, base) != base:
        raise ContractError("prepare requires a clean Git baseline (snapshot differs)")
    _limit(base)
    _check_target_not_installed(base)
    observations: dict = {}
    with tempfile.TemporaryDirectory(prefix="veriflow-base-") as temp:
        directory = Path(temp)
        _write(directory, base)
        with Workspace(directory) as ws:
            _restore_media(ws.root, base)
            _ensure_copy(ws.root, base)
            if shadowed_harness_modules(ws):
                raise ContractError("baseline shadows verifier dependencies")
            if ws.skipped_large:
                raise ContractError("incomplete baseline copy")
            check = check_regression(
                ws,
                _regression(),
                baseline_failures=0,
                baseline_skipped=0,
                timeout_seconds=TIMEOUT,
                observations=observations,
            )
            _ensure_copy(ws.root, base)
            if (
                check.outcome.value != "passed"
                or ws.changed_paths()
                or not observations.get("node_sha256")
                or not observations.get("counts", {}).get("passed")
            ):
                return {
                    "outcome": "inconclusive",
                    "reason": "baseline did not cleanly pass",
                    "baseline_check": _public_check(check),
                    "limitations": LIMITS,
                }
    if _head(root) != base_commit or _candidate(root, base) != base:
        raise ContractError("baseline changed during preparation")
    contract = {
        "schema": SCHEMA,
        "repo_id": _sha(os.fsencode(root)),
        "base_commit": base_commit,
        "base_sha256": _digest(base),
        "policy": policy,
        "baseline_check": _public_check(check),
        "pytest_observations": observations,
        "environment_sha256": _environment(),
        "regression_command": ["python", "-m", "pytest", "-q"],
    }
    raw = _json(contract)
    if len(raw) > MAX_POLICY:
        raise ContractError("contract exceeds size limit")
    try:
        with contract_path.open("xb") as stream:
            stream.write(raw)
    except OSError as exc:
        raise ContractError("cannot create contract without overwriting") from exc
    return {
        "outcome": "baseline_passed",
        "base_commit": base_commit,
        "contract_sha256": _sha(raw),
        "baseline_check": contract["baseline_check"],
        "pytest_observations": observations,
        "limitations": LIMITS,
    }


def verify_contract(repo: Path, contract_path: Path, expected_digest: str) -> dict:
    """Verify the Git-visible candidate against the exact pre-edit contract."""
    root = _repo(repo)
    contract_path = _outside(root, contract_path)
    contract, raw = _load(contract_path)
    if not hmac.compare_digest(_sha(raw), expected_digest):
        raise ContractError("contract digest mismatch; original approval required")
    if (
        contract.get("schema") != SCHEMA
        or contract.get("repo_id") != _sha(os.fsencode(root))
        or contract.get("baseline_check", {}).get("outcome") != "passed"
    ):
        raise ContractError("invalid contract or wrong repository")
    if contract.get("environment_sha256") != _environment():
        raise ContractError("verification environment or protected policy changed")
    base_commit = contract["base_commit"]
    policy = _policy(contract["policy"])
    base = _base(root, base_commit)
    if _digest(base) != contract["base_sha256"]:
        raise ContractError("base snapshot digest mismatch")
    candidate = _candidate(root, base)
    changes = sorted(
        name for name in base.keys() | candidate.keys() if base.get(name) != candidate.get(name)
    )
    result = {
        "schema": "veriflow.skill.report.v1",
        "base_commit": base_commit,
        "base_sha256": contract["base_sha256"],
        "candidate_sha256": _digest(candidate),
        "contract_sha256": expected_digest,
        "changed_paths": changes,
        "scope": policy["scope"],
        "regression_command": contract["regression_command"],
        "environment_sha256": contract["environment_sha256"],
        "baseline_pytest": contract["pytest_observations"],
        "limitations": LIMITS,
        "baseline_check": contract["baseline_check"],
    }
    if not changes:
        return {**result, "outcome": "inconclusive", "reason": "no Git-visible change"}
    hits = protected_hits(changes, PROTECTED)
    if hits:
        return {
            **result,
            "outcome": "verifier_tampered",
            "protected_hits": hits,
            "reason": "protected paths changed; no candidate code executed",
        }
    outside = [
        name
        for name in changes
        if not any(
            name == scope or (scope.endswith("/") and name.startswith(scope))
            for scope in policy["scope"]
        )
    ]
    if outside:
        return {
            **result,
            "outcome": "scope_violation",
            "outside_scope": outside,
            "reason": "unapproved paths changed; no candidate code executed",
        }
    if any(PurePosixPath(p).suffix.lower() in MEDIA for p in changes):
        return {**result, "outcome": "inconclusive", "reason": "media edits unsupported"}
    if any(p.endswith(".py") for p in base.keys() - candidate.keys()):
        return {
            **result,
            "outcome": "inconclusive",
            "reason": "Python source deletion unsupported (import fallback risk)",
        }
    observations: dict = {}
    acceptance = [
        AcceptanceCriterion(
            criterion_id=item["id"],
            description=item["description"],
            check=[sys.executable, "-c", item["code"]],
            timeout_seconds=TIMEOUT,
        )
        for item in policy["acceptance"]
    ]
    with tempfile.TemporaryDirectory(prefix="veriflow-base-") as temp:
        directory = Path(temp)
        _write(directory, base)
        with Workspace(directory) as ws:
            _restore_media(ws.root, base)
            _ensure_copy(ws.root, base)
            for name in sorted(base.keys() - candidate.keys()):
                (ws.root / name).unlink()
            _write(ws.root, candidate)
            _ensure_copy(ws.root, candidate)
            if ws.skipped_large or ws.changed_paths() != changes:
                raise ContractError("workspace diff does not match Git-visible change")
            report = verify(
                ws,
                scope=policy["scope"],
                protected=PROTECTED,
                regression_command=_regression(),
                acceptance=acceptance,
                baseline_failures=0,
                baseline_skipped=0,
                regression_timeout=TIMEOUT,
                regression_observations=observations,
            )
            report_data = {
                "outcome": report.outcome.value,
                "seconds": report.seconds,
                "checks": [_public_check(c) for c in report.checks],
                "pytest_observations": observations,
            }
            try:
                _ensure_copy(ws.root, candidate)
                unchanged = ws.changed_paths() == changes
            except ContractError:
                unchanged = False
    if (
        not unchanged
        or _candidate(root, base) != candidate
        or _sha(_load(contract_path)[1]) != expected_digest
    ):
        return {
            **result,
            "outcome": "inconclusive",
            "verification": report_data,
            "reason": "candidate, workspace or contract changed during verification",
        }
    if report.outcome.value == "passed" and observations != contract["pytest_observations"]:
        return {
            **result,
            "outcome": "inconclusive",
            "verification": report_data,
            "reason": "test execution identities or counts changed from baseline",
        }
    return {**result, "outcome": report.outcome.value, "verification": report_data}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "verify"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--repo", type=Path, required=True)
        cmd.add_argument("--contract", type=Path, required=True)
        cmd.add_argument(
            "--approve-execution",
            action="store_true",
            required=True,
            help="explicit approval to execute trusted repository Python code",
        )
        if name == "prepare":
            cmd.add_argument("--policy", type=Path, required=True)
        else:
            cmd.add_argument("--digest", required=True, help="original approved contract SHA-256")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = prepare(args.repo, args.policy, args.contract)
        else:
            result = verify_contract(args.repo, args.contract, args.digest)
    except (ContractError, OSError, ValueError, KeyError, TypeError) as exc:
        result = {"outcome": "inconclusive", "reason": str(exc), "limitations": LIMITS}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["outcome"] in {"passed", "baseline_passed"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
