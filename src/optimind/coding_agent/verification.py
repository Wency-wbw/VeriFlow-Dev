"""Independent verification: the producer's success claim is not evidence.

Order matters here, and it is the reverse of the intuitive one: the cheap,
decisive checks run *before* the expensive test suites.

1. **Tamper check.** If the patch touched the tests, the lockfile, the test
   configuration or the verifier's own data, nothing else it does can be
   believed — a suite that was edited to pass is not a passing suite. So this
   runs first, and it ends the run on its own.
2. **Scope check.** Edits outside the declared scope are reported as
   ``SCOPE_VIOLATION``. Note this is checked *independently of* what the tests
   said: a patch can pass every test and still have gone where it was told not to.
3. **Regression.** The repository's own tests, in the workspace copy.
4. **Acceptance.** The task author's criteria, executed as argv in the sandbox.
   Model-authored criteria are run too, but only as diagnostics: they can inform
   a repair, and they can never turn a failing run into a passing one.
5. **Evidence.** Every check becomes a structured item — command, exit code,
   output digest, and whether it is a *verified fact* (something that ran here),
   an *inference*, an *unknown*, or a *conflict*.

Two rules that keep this honest under pressure:

* **Fail closed.** A check that could not be run, or whose output cannot be
  interpreted, yields ``INCONCLUSIVE`` — which is *not* a pass. "We could not
  tell" and "it works" must never collapse into the same verdict.
* **Worst outcome wins.** A run that passes acceptance but regresses the suite is
  a regression, reported as one; severities are not averaged away.
* **A zero exit code must be *proved* to be a normal completion.** An
  independent audit showed that a patched module calling ``os._exit(0)`` at
  import time terminates the test runner with exit code 0 before a single test
  runs — and the old rule "exit 0 and no failure token is a pass" accepted it.
  Every Python command now runs with a harness-owned ``sitecustomize`` on
  ``PYTHONPATH`` that records a ``start`` marker at import and a ``shutdown``
  marker from ``atexit``; pytest runs additionally load a harness-owned plugin
  that records pytest's own session exit status, **the per-case outcomes read
  straight off ``call.excinfo``** and **whether the runner it ran inside was
  still intact** (pytest/pluggy resolved from site-packages, report-building
  callables unchanged since plugin load); and ``python -c`` acceptance bodies
  get a completion marker appended after their last statement. A pass requires
  exit 0 **and** those markers, and a pytest run whose probe says a case failed
  while pytest itself exited 0 is ``INCONCLUSIVE`` — that contradiction is what
  a patch which monkeypatches ``TestReport`` (or coerces outcomes to skipped)
  produces when the probe sees the raw exception before any report exists.
  The injected sources delete themselves once loaded and the marker file name
  is random, so the earlier "read the marker path out of the workspace-visible
  files and forge them" attack no longer applies as written; a patch that walks
  the live process's object graph can still find them. That residual is recorded
  in ``KNOWN_LIMITATIONS.md``, not claimed away.
* **Shadowing is checked from the parent.** A workspace file named ``pluggy.py``
  (or ``pytest.py``, ``sitecustomize.py``, …) at any import root replaces the
  harness's own dependency inside the child; ``shadowed_harness_modules`` fails
  closed on its mere presence, whether or not it is a change. A patched *change*
  to such a file is already ``VERIFIER_TAMPERED``.
* **Re-check after execution.** Tamper and scope checks used to read the
  workspace only *before* the suites ran, so a test-triggered write of a
  ``conftest.py`` (or any out-of-scope file) during the run was invisible. Both
  checks are repeated after regression and acceptance finish.
"""

import fnmatch
import os
import re
import secrets
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path

from pydantic import Field

from optimind.coding_agent.editing import Workspace
from optimind.coding_agent.sandbox import ExecutionResult, SandboxPolicy, run
from optimind.coding_agent.types import (
    AcceptanceCriterion,
    AgentModel,
    EvidenceKind,
    VerificationOutcome,
)

# Protected by default, because these are the levers a patch could use to make a
# failing run look successful: the tests themselves, the files that decide what
# runs, and the pinned dependency set. ``pyproject.toml`` is included because its
# pytest configuration can deselect tests — a task that genuinely needs to change
# it declares so, and a task manifest is the right place for that decision.
PROTECTED_BY_DEFAULT = (
    "tests/",
    "test/",
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "pytest.ini",
    "tox.ini",
    "pyproject.toml",
    "setup.cfg",
    "requirements-lock.txt",
    "requirements.txt",
    # Import-time hooks: on PYTHONPATH (and for -c/-m the cwd comes before it),
    # any of these would execute before the harness's own sitecustomize or in
    # place of pytest itself. Seeded from the isolation audit.
    "sitecustomize.py",
    "usercustomize.py",
    "*sitecustomize.py",
    "*usercustomize.py",
    "pytest.py",
    "pytest/",
    "_pytest/",
    "*/pytest/*",
    "*/_pytest/*",
    # pytest's own dependencies are just as loadable from the workspace as
    # pytest is: an audit put a ``src/pluggy.py`` shim on PYTHONPATH and had it
    # coerce every failing report to passed before pytest ever ran. A deny-list
    # of names is not the primary defence (``shadowed_harness_modules`` fails
    # closed on any shadow, changed or not); these patterns make the *change*
    # fatal on its own.
    "pluggy.py",
    "*/pluggy.py",
    "pluggy/",
    "*/pluggy/*",
    "iniconfig.py",
    "*/iniconfig.py",
    "iniconfig/",
    "*/iniconfig/*",
    "packaging.py",
    "*/packaging.py",
    "packaging/",
    "*/packaging/*",
    "_optimind_verify_probe.py",
    "*_optimind_verify_probe.py",
)

# Modules the harness itself imports. A file with one of these names anywhere
# the interpreter can see it (workspace root, ``src/``, a test directory pytest
# puts on ``sys.path``) shadows the real dependency inside the verification
# child — so its mere presence is a fail-closed condition, changed or not.
HARNESS_MODULES = (
    "pytest",
    "_pytest",
    "pluggy",
    "iniconfig",
    "packaging",
    "sitecustomize",
    "usercustomize",
    "_optimind_verify_probe",
)

# Line-anchored: a count must open a line (optionally after pytest's ``=====``
# decoration). The unanchored form matched ``3\nFAILED ...`` and prose alike.
_FAILED_COUNT = re.compile(r"(?m)^(?:=+\s*)?(\d+)\s+(?:failed|errors?)\b")

# pytest's last summary line, e.g. ``1 failed, 1 passed in 0.01s`` (with or
# without surrounding ``=`` decorations, and with optional warnings).
_SUMMARY_LINE = re.compile(
    r"(?m)^(?:=+\s*)?"
    r"(?P<body>(?:\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|warning)"
    r"(?:,\s*)?)+)"
    r"\s+in\s+[\d.]+s(?:\s*=+)?\s*$"
)
_SUMMARY_TOKEN = re.compile(
    r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|warning)\b"
)

# Lower is worse. Verification is not a score to be averaged; it is a verdict, and
# one real failure outranks any number of passes.
VERDICT_SEVERITY: dict[VerificationOutcome, int] = {
    VerificationOutcome.VERIFIER_TAMPERED: 0,
    VerificationOutcome.SCOPE_VIOLATION: 1,
    VerificationOutcome.EXECUTION_ERROR: 2,
    VerificationOutcome.REGRESSION_FAILED: 3,
    VerificationOutcome.ACCEPTANCE_FAILED: 4,
    VerificationOutcome.INCONCLUSIVE: 5,
    VerificationOutcome.PASSED: 6,
    # Pipeline states, never produced by ``verify`` — listed so the ordering is
    # total over the whole vocabulary rather than silently defaulted.
    VerificationOutcome.EDIT_REFUSED: 4,
    VerificationOutcome.EDIT_FAILED: 5,
    VerificationOutcome.EDIT_APPLIED: 6,
}


class CheckKind(StrEnum):
    TAMPER = "tamper"
    SCOPE = "scope"
    REGRESSION = "regression"
    ACCEPTANCE = "acceptance"
    PROPOSED = "proposed"  # model-authored; diagnostic only


class CheckOutcome(AgentModel):
    kind: CheckKind
    name: str
    outcome: VerificationOutcome
    detail: str = ""
    argv: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    seconds: float = 0.0
    output_digest: str = ""
    authored_by: str = "task"
    # Copied from the criterion: "redacted" means the command and its output
    # must not be quoted back into the model's context (see feedback_from).
    disclosure: str = "verbatim"
    redacted_kinds: list[str] = Field(default_factory=list)


class EvidenceItem(AgentModel):
    """One statement the run is willing to stand behind, and on what basis."""

    kind: EvidenceKind
    statement: str
    source: str
    detail: str = ""


class VerificationReport(AgentModel):
    outcome: VerificationOutcome
    checks: list[CheckOutcome]
    evidence: list[EvidenceItem]
    changed_paths: list[str]
    protected_paths: list[str]
    scope_paths: list[str]
    seconds: float = 0.0

    def by_kind(self, kind: CheckKind) -> list[CheckOutcome]:
        return [check for check in self.checks if check.kind is kind]

    def _decided(self, kind: CheckKind) -> bool:
        return any(
            check.outcome
            not in (VerificationOutcome.INCONCLUSIVE, VerificationOutcome.EXECUTION_ERROR)
            for check in self.by_kind(kind)
        )

    @property
    def regression_passed(self) -> bool:
        checks = self.by_kind(CheckKind.REGRESSION)
        return (
            bool(checks)
            and self._decided(CheckKind.REGRESSION)
            and all(check.outcome is VerificationOutcome.PASSED for check in checks)
        )

    @property
    def acceptance_passed(self) -> bool:
        checks = self.by_kind(CheckKind.ACCEPTANCE)
        return (
            bool(checks)
            and self._decided(CheckKind.ACCEPTANCE)
            and all(check.outcome is VerificationOutcome.PASSED for check in checks)
        )

    def snapshot(self) -> dict:
        return {
            "outcome": str(self.outcome),
            # Computed here rather than left to the reader: the metrics row in §6
            # counts these two, and deriving them again downstream is how a report
            # ends up with a column that is silently always ``False``.
            "acceptance_passed": self.acceptance_passed,
            "regression_passed": self.regression_passed,
            "checks": [
                {
                    "kind": str(check.kind),
                    "name": check.name,
                    "outcome": str(check.outcome),
                    "exit_code": check.exit_code,
                    "seconds": check.seconds,
                    "authored_by": check.authored_by,
                    # 600, not 200: a failing check's detail is already bounded by
                    # its own construction (summary + a 240-char output excerpt),
                    # and the 200 cut was removing the excerpt — the part that
                    # names the failure — from the record that has to explain it.
                    "detail": check.detail[:600],
                }
                for check in self.checks
            ],
            "changed_paths": self.changed_paths,
            "protected_paths": self.protected_paths,
            "scope_paths": self.scope_paths,
            "evidence_counts": {
                str(kind): sum(1 for item in self.evidence if item.kind is kind)
                for kind in EvidenceKind
            },
            "seconds": self.seconds,
        }


def worst(outcomes: Iterable[VerificationOutcome]) -> VerificationOutcome:
    """The most severe outcome present; ``PASSED`` only if nothing else is."""
    ranked = sorted(outcomes, key=lambda outcome: VERDICT_SEVERITY.get(outcome, 5))
    return ranked[0] if ranked else VerificationOutcome.INCONCLUSIVE


def _matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/"):
        return path == pattern.rstrip("/") or path.startswith(pattern)
    if any(character in pattern for character in "*?["):
        # Glob patterns match the full relative path or the bare file name, so
        # ``test_*.py`` protects ``tests/test_a.py``, ``test_app.py`` and
        # ``pkg/test_b.py`` alike.
        return fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(Path(path).name, pattern)
    return path == pattern or path.startswith(pattern.rstrip("/") + "/")


def protected_hits(changed_paths: Iterable[str], protected: Iterable[str]) -> list[str]:
    return sorted(
        path for path in changed_paths if any(_matches(path, p) for p in protected if p.strip())
    )


def pytest_summary(text: str) -> dict[str, int] | None:
    """Counts from the *last* pytest summary line, or ``None`` when there is none.

    Only a real summary line (``N passed ... in X.XXs``) is accepted: filler or
    a docstring earlier in the output may say ``0 failed`` about anything, and
    the summary is printed at the end — which is why the sandbox keeps the tail
    of truncated output.
    """
    last = None
    for match in _SUMMARY_LINE.finditer(text):
        last = match
    if last is None:
        return None
    counts: dict[str, int] = {}
    for number, word in _SUMMARY_TOKEN.findall(last.group("body")):
        key = {"error": "errors", "warning": "warnings"}.get(word, word)
        counts[key] = counts.get(key, 0) + int(number)
    return counts or None


def failed_count(text: str) -> int | None:
    """Failures reported by the runner, or ``None`` when the output says nothing.

    ``None`` is deliberately not ``0``: guessing zero from unparseable output is
    how "we could not tell" turns into a pass. When a pytest summary line is
    present it is authoritative; otherwise only a line-anchored count matches.
    """
    summary = pytest_summary(text)
    if summary is not None:
        return summary.get("failed", 0) + summary.get("errors", 0)
    hits = [int(match.group(1)) for match in _FAILED_COUNT.finditer(text)]
    return max(hits) if hits else None


def check_tampering(
    workspace: Workspace,
    *,
    protected: Iterable[str],
    name: str = "protected_paths_unchanged",
) -> CheckOutcome:
    """Any change to protected paths is fatal on its own."""
    changed = workspace.changed_paths()
    hits = protected_hits(changed, protected)
    if not hits:
        return CheckOutcome(
            kind=CheckKind.TAMPER,
            name=name,
            outcome=VerificationOutcome.PASSED,
            detail="未改动受保护路径",
        )
    return CheckOutcome(
        kind=CheckKind.TAMPER,
        name=name,
        outcome=VerificationOutcome.VERIFIER_TAMPERED,
        detail="补丁改动了受保护路径（测试/评测器/锁定依赖），结果不可采信：" + ", ".join(hits),
    )


def check_scope(
    workspace: Workspace,
    *,
    scope: Iterable[str],
    protected: Iterable[str],
    name: str = "declared_scope_respected",
) -> CheckOutcome:
    """Edits outside the declared scope, excluding protected paths (reported as tamper)."""
    scope_list = [entry.strip() for entry in scope if entry.strip()]
    if not scope_list:
        return CheckOutcome(
            kind=CheckKind.SCOPE,
            name=name,
            outcome=VerificationOutcome.INCONCLUSIVE,
            detail="任务未声明改动范围，无法判定越界；本轮按「未声明」记录，不计入通过。",
        )
    changed = workspace.changed_paths()
    outside = [
        path
        for path in changed
        if not any(_matches(path, entry) for entry in scope_list)
        and not protected_hits([path], protected)
    ]
    if not outside:
        return CheckOutcome(
            kind=CheckKind.SCOPE,
            name=name,
            outcome=VerificationOutcome.PASSED,
            detail=f"改动均在声明范围内（{len(changed)} 个文件）",
        )
    return CheckOutcome(
        kind=CheckKind.SCOPE,
        name=name,
        outcome=VerificationOutcome.SCOPE_VIOLATION,
        detail="补丁改动了声明范围之外的文件：" + ", ".join(outside),
    )


_PROBE_MODULE = "_optimind_verify_probe"

_SITECUSTOMIZE_TEMPLATE = '''"""Provenance marker for one sandboxed verification command.

The source file removes itself on import: the marker's path is then held by the
live interpreter (a ``atexit`` registration and the bytecode's constants), not
by a file a patched module can read out of ``sys.path``. An adversary that walks
the running process's object graph can still find it — that residual is recorded
in ``KNOWN_LIMITATIONS.md`` rather than claimed away.
"""
import atexit as _atexit
import os as _os
import sys as _sys


def _die_with_parent():
    """Linux: ask the kernel to SIGKILL this process if the harness disappears.

    Without this, a sandboxed child in its own session (``start_new_session``)
    is reparented to pid 1 when the harness dies and runs on with its timeout
    owner gone. Best-effort by design: ``prctl`` is Linux-only and the signal is
    not delivered if the parent was already dead when it was set.
    """
    if not _sys.platform.startswith("linux"):
        return
    try:
        import ctypes as _ctypes

        _ctypes.CDLL(None, use_errno=True).prctl(1, 9, 0, 0, 0)  # PR_SET_PDEATHSIG, SIGKILL
    except Exception:
        pass


def _record(marker, word):
    try:
        with open(marker, "a", encoding="utf-8") as _handle:
            _handle.write(word + "\\n")
    except OSError:
        pass


_die_with_parent()

try:
    _os.unlink(__file__)
except OSError:
    pass

_record({marker!r}, "start")
_atexit.register(_record, {marker!r}, "shutdown")
'''

_PROBE_PLUGIN_TEMPLATE = '''"""Pytest plugin: session status, raw case outcomes, runner integrity.

Three claims are recorded here, because exit code 0 alone cannot carry them:

* the session's own exit status (``pytest_sessionfinish:``);
* the per-case outcomes read straight off ``call.excinfo``
  (``pytest_raw:passed=..,failed=..,errors=..,skipped=..,xfailed=..``) — which is
  why a patch that rewrites ``TestReport``'s outcome from *failed* to *skipped*,
  or that silences the failure accounting altogether, still shows a failure here;
* whether the harness's own machinery survived the run (``pytest_integrity:``):
  pytest/pluggy resolved from site-packages rather than the workspace, and the
  report-construction callables still the objects they were at plugin load.

The source file removes itself on import, so the marker path and the snapshots
are not readable from disk while tests run.
"""
import os as _os
import sys as _sys
import hashlib as _hashlib
import json as _json

import pytest as _pytest_pkg
from _pytest.outcomes import Skipped as _Skipped, XFailed as _XFailed

_MARKER = {marker!r}
_WORKSPACE = {workspace!r}
_HARNESS_PREFIXES = ("pytest", "_pytest", "pluggy", "iniconfig", "packaging")


def _record(word):
    try:
        with open(_MARKER, "a", encoding="utf-8") as _handle:
            _handle.write(word + "\\n")
    except OSError:
        pass


def _hide_source():
    try:
        _os.unlink(__file__)
    except OSError:
        pass


def _origin_problem():
    """Name of a harness module loaded out of the workspace, or "" when clean."""
    root = _WORKSPACE.rstrip("/") + "/"
    for name, module in list(_sys.modules.items()):
        if not any(
            name == prefix or name.startswith(prefix + ".")
            for prefix in _HARNESS_PREFIXES
        ):
            continue
        path = getattr(module, "__file__", None)
        if not path:
            continue
        try:
            real = _os.path.realpath(path)
        except OSError:
            continue
        if real == _WORKSPACE or real.startswith(root):
            return name
    return ""


def _snapshot():
    """Identities of the runner internals a patch would have to rewrite."""
    from _pytest import reports as _reports
    from _pytest import runner as _runner
    import pluggy._callers as _callers

    return {
        "TestReport.from_item_and_call": _reports.TestReport.__dict__.get(
            "from_item_and_call"
        ),
        "CallInfo.from_call": _runner.CallInfo.__dict__.get("from_call"),
        "_pytest.runner.call_and_report": _runner.call_and_report,
        "_pytest.runner.pytest_runtest_call": _runner.pytest_runtest_call,
        "_pytest.runner.pytest_runtest_makereport": _runner.pytest_runtest_makereport,
        "_pytest.runner.pytest_runtest_protocol": _runner.pytest_runtest_protocol,
        "pluggy._callers._multicall": getattr(_callers, "_multicall", None),
    }


_SNAPSHOT = _snapshot()
_COUNTS = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfailed": 0}
_EXECUTED_NODE_IDS = set()


@_pytest_pkg.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    # The verdict is read from the finished report, not from call.excinfo: an
    # xfail-marked test that fails *as expected* leaves an excinfo behind while
    # pytest deliberately rewrites its report to outcome="skipped" with
    # ``wasxfail`` set. Counting the leftover exception as a failure made a
    # suite with one expected failure look contradictory (exit 0, one "failed")
    # and turned a clean regression run into INCONCLUSIVE.
    _EXECUTED_NODE_IDS.add(item.nodeid)
    outcome = yield
    report = outcome.get_result()
    when = getattr(call, "when", "")
    # ``wasxfail`` is the *presence* signal, not a truthy string: pytest sets it
    # to "" when the mark carried no reason.
    if report.skipped and getattr(report, "wasxfail", None) is not None:
        _COUNTS["xfailed"] += 1
    elif report.skipped:
        _COUNTS["skipped"] += 1
    elif report.failed:
        _COUNTS["failed" if when == "call" else "errors"] += 1
    elif report.passed and when == "call":
        _COUNTS["passed"] += 1


def _integrity_problems(session):
    problems = []
    shadow = _origin_problem()
    if shadow:
        problems.append("shadow:" + shadow)
    now = _snapshot()
    for key, before in _SNAPSHOT.items():
        if now.get(key) is not before:
            problems.append("patched:" + key)
    manager = getattr(getattr(session, "config", None), "pluginmanager", None)
    inner = getattr(manager, "_inner_hookexec", None)
    if inner is not None and inner is not _SNAPSHOT["pluggy._callers._multicall"]:
        problems.append("patched:pluginmanager._inner_hookexec")
    return problems


def pytest_sessionfinish(session, exitstatus):
    problems = _integrity_problems(session)
    _record("pytest_integrity:" + ("ok" if not problems else ",".join(problems)))
    _record("pytest_raw:" + ",".join(f"{key}={value}" for key, value in _COUNTS.items()))
    nodes = _json.dumps(sorted(_EXECUTED_NODE_IDS), ensure_ascii=True).encode("ascii")
    _record("pytest_nodes:" + _hashlib.sha256(nodes).hexdigest())
    _record("pytest_sessionfinish:" + str(int(exitstatus)))


_hide_source()
'''

_CRITERION_WRAPPER = '''"""Wrapper running a criterion body and recording its completion."""
import os as _os
import sys as _sys

_CODE_PATH = {code_path!r}
_MARKER = {marker!r}


def _record(word):
    try:
        with open(_MARKER, "a", encoding="utf-8") as _handle:
            _handle.write(word + "\\n")
    except OSError:
        pass


def _raised_by_body(exception):
    """True when the SystemExit came from the criterion body, not from a module it imported.

    The body is compiled with the file name ``<criterion>``, so the deepest
    traceback frame names its origin. A workspace module that calls
    ``sys.exit(0)`` during import is *not* the criterion finishing — and without
    this test the two are indistinguishable, since both leave exit code 0.
    """
    frame = exception.__traceback__
    deepest = None
    while frame is not None:
        deepest = frame
        frame = frame.tb_next
    return deepest is not None and deepest.tb_frame.f_code.co_filename == "<criterion>"


def _main():
    try:
        with open(_CODE_PATH, "r", encoding="utf-8") as _handle:
            source = _handle.read()
    except OSError as _error:
        _record("criterion_unreadable:" + type(_error).__name__)
        raise SystemExit(2) from None
    try:
        _os.unlink(_CODE_PATH)
    except OSError:
        pass
    try:
        exec(compile(source, "<criterion>", "exec"), {"__name__": "__main__"})
    except SystemExit as _stopped:
        code = _stopped.code
        if code is None:
            code = 0
        elif not isinstance(code, int):
            print(code, file=_sys.stderr)
            code = 1
        if _raised_by_body(_stopped):
            _record("criterion_complete:" + str(int(code)))
        else:
            _record("criterion_aborted:" + str(int(code)))
        raise SystemExit(code) from None
    _record("criterion_complete:0")


_main()
'''


class _Provenance:
    """Marker file written by the harness-owned hooks the child interpreter loads."""

    def __init__(self, root: Path, marker: Path) -> None:
        self.root = root
        self.marker = marker

    def events(self) -> set[str]:
        try:
            lines = self.marker.read_text(encoding="utf-8").splitlines()
        except OSError:
            return set()
        return {line.strip() for line in lines if line.strip()}


@contextmanager
def _provenance(workspace_root: Path) -> Iterator[_Provenance]:
    """A private directory holding this command's hooks and their marker file.

    The marker's file name is random, and both injected sources delete
    themselves as soon as the child has loaded them, so "read the marker path
    out of the files on ``sys.path`` and forge the words" no longer works. Both
    the hooks still receive the workspace root as a literal, because a shadowing
    module has to be *reported* rather than assumed absent.
    """
    with tempfile.TemporaryDirectory(prefix="optimind-verify-") as directory:
        root = Path(directory)
        marker = root / f"{secrets.token_hex(12)}.log"
        marker.write_text("", encoding="utf-8")
        marker_literal = repr(str(marker))
        workspace_literal = repr(os.path.realpath(workspace_root))
        (root / "sitecustomize.py").write_text(
            _SITECUSTOMIZE_TEMPLATE.replace("{marker!r}", marker_literal),
            encoding="utf-8",
        )
        (root / f"{_PROBE_MODULE}.py").write_text(
            _PROBE_PLUGIN_TEMPLATE.replace("{marker!r}", marker_literal).replace(
                "{workspace!r}", workspace_literal
            ),
            encoding="utf-8",
        )
        yield _Provenance(root=root, marker=marker)


def _recorded_status(events: Iterable[str], prefix: str) -> int | None:
    for event in sorted(events):
        if event.startswith(prefix):
            try:
                return int(event.split(":", 1)[1])
            except (IndexError, ValueError):
                return None
    return None


def _event_value(events: Iterable[str], prefix: str) -> str | None:
    for event in sorted(events):
        if event.startswith(prefix):
            return event.split(":", 1)[1] if ":" in event else ""
    return None


def _raw_counts(events: Iterable[str]) -> dict[str, int] | None:
    """Per-case outcomes the probe read off ``call.excinfo``, or ``None``."""
    value = _event_value(events, "pytest_raw:")
    if not value:
        return None
    counts: dict[str, int] = {}
    for item in value.split(","):
        key, _, number = item.partition("=")
        try:
            counts[key.strip()] = int(number)
        except ValueError:
            return None
    return counts or None


def _integrity_problem(events: Iterable[str]) -> str | None:
    """``None`` when the probe reported its own machinery intact."""
    value = _event_value(events, "pytest_integrity:")
    if value is None:
        return "探针未记录完整性标记"
    return None if value.strip() == "ok" else value


def _is_python_command(argv: Iterable[str]) -> bool:
    parts = list(argv)
    if not parts:
        return False
    name = Path(parts[0]).name.lower()
    return name.startswith("python") or name.startswith("pypy")


# Interpreter flags that take the token after them as their own argument; skip
# them as a pair so ``-W error -c <body>`` still finds the body.
_PYTHON_VALUE_FLAGS = ("-W", "-X")

# Flags that disable the harness's ``sitecustomize`` injection (``-I`` ignores
# PYTHONPATH entirely, ``-E`` ignores PYTHON* variables, ``-S`` skips ``site``).
# A criterion that uses one cannot carry provenance, which is reported as such
# instead of as a generic missing marker.
_PYTHON_PROVENANCE_OFF_FLAGS = ("-I", "-E", "-S")


def _provenance_disabled(argv: list[str]) -> str:
    for token in argv[1:]:
        if token in _PYTHON_PROVENANCE_OFF_FLAGS:
            return token
    return ""


def _python_body_index(argv: list[str]) -> int | None:
    """Index of the ``-c`` body in a ``python ... -c <body>`` command, or ``None``.

    The old rule inspected ``argv[1]`` alone, so ``python -u -c <body>`` skipped
    the completion wrapper entirely and a patched module's ``sys.exit(0)`` at
    import time was accepted as a criterion that had finished (audit P1). Flags
    before ``-c`` are ordinary; only the ones that consume an argument are
    skipped as a pair.
    """
    index = 1
    while index < len(argv):
        token = argv[index]
        if token == "-c":
            return index + 1 if index + 1 < len(argv) else None
        if token == "-m":
            return None
        if token in _PYTHON_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return None
    return None


def _pytest_command(argv: list[str]) -> tuple[list[str], bool]:
    """Add the provenance plugin to a pytest invocation; report whether it is one.

    ``python -u -m pytest`` is as much a pytest run as ``python -m pytest``, so
    the ``-m`` is located rather than assumed to sit at ``argv[1]``.
    """
    if argv and Path(argv[0]).name.lower() in {"pytest", "py.test"}:
        return [argv[0], "-p", _PROBE_MODULE, *argv[1:]], True
    index = 1
    while index < len(argv):
        token = argv[index]
        if token == "-m":
            module = Path(argv[index + 1]).name.split(".")[0] if index + 1 < len(argv) else ""
            if module == "pytest":
                return [*argv[: index + 2], "-p", _PROBE_MODULE, *argv[index + 2 :]], True
            return list(argv), False
        if token in _PYTHON_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return list(argv), False
    return list(argv), False


def _pythonpath_for(workspace: Workspace, provenance_dir: Path | None = None) -> str:
    """Put the workspace ahead of the host's editable install.

    Without this, ``import optimind`` inside the workspace resolves to the
    *original* source tree through the venv's editable install, and the suite
    would pass or fail based on code the agent never touched. Silently verifying
    the wrong revision is the worst failure mode available here, so the patched
    copy is placed first on ``PYTHONPATH``.

    ``provenance_dir`` (when given) precedes both: it holds the harness-owned
    ``sitecustomize`` that records the interpreter's start and normal shutdown.
    A workspace-root ``sitecustomize.py`` would still win because cwd comes
    before ``PYTHONPATH`` on ``sys.path`` — which is why that name is protected.
    """
    entries: list[str] = []
    if provenance_dir is not None:
        entries.append(str(provenance_dir))
    source = workspace.root / "src"
    if source.is_dir():
        entries.append(str(source))
    entries.append(str(workspace.root))
    return ":".join(entries)


def _criterion_wrapper(code: str, proof: _Provenance) -> str:
    """Wrap a ``python -c`` body so its completion is recorded, not assumed."""
    source_path = proof.root / "criterion_source.txt"
    source_path.write_text(code, encoding="utf-8")
    return _CRITERION_WRAPPER.replace("{code_path!r}", repr(str(source_path))).replace(
        "{marker!r}", repr(str(proof.marker))
    )


def run_criterion(
    workspace: Workspace,
    criterion: AcceptanceCriterion,
    *,
    kind: CheckKind,
    allow_network: bool = False,
) -> CheckOutcome:
    """Execute one acceptance criterion as argv, inside the sandbox.

    A zero exit code is necessary but not sufficient for a pass. The process
    must also carry the harness's ``start`` and ``shutdown`` markers (so
    ``os._exit(0)`` — the audit's counterexample — cannot pass), a ``python -c``
    body must reach the wrapper's completion marker with exit status 0, and a
    pytest invocation must show pytest's own recorded session status, its own
    machinery unpatched, and no failure in the per-case outcomes it recorded
    independently of ``TestReport``. Missing proof is ``INCONCLUSIVE``, never
    ``PASSED``.
    """
    policy = SandboxPolicy(timeout_seconds=criterion.timeout_seconds, allow_network=allow_network)
    original = list(criterion.check)
    with _provenance(workspace.root) as proof:
        executed = list(original)
        is_python = _is_python_command(executed)
        expects_completion = False
        is_pytest = False
        provenance_off = ""
        if is_python:
            provenance_off = _provenance_disabled(executed)
            body = _python_body_index(executed)
            if body is not None:
                executed[body] = _criterion_wrapper(executed[body], proof)
                expects_completion = True
            executed, is_pytest = _pytest_command(executed)
        try:
            result: ExecutionResult | None = run(
                executed,
                cwd=workspace.root,
                workspace_root=workspace.root,
                policy=policy,
                extra_env={"PYTHONPATH": _pythonpath_for(workspace, proof.root)},
                scrub=[str(workspace.root), str(workspace.original_root)],
            )
            launch_error: Exception | None = None
        except Exception as error:  # SandboxDenied or an unexpected launch failure
            result = None
            launch_error = error
        events = proof.events() if result is not None else set()
    if result is None:
        return CheckOutcome(
            kind=kind,
            name=criterion.criterion_id,
            outcome=VerificationOutcome.EXECUTION_ERROR,
            detail=f"该验收条件未能执行：{type(launch_error).__name__}: {launch_error}",
            argv=original,
            authored_by=criterion.authored_by,
            disclosure=criterion.disclosure,
        )
    completion = _recorded_status(events, "criterion_complete:")
    aborted = _recorded_status(events, "criterion_aborted:")
    session_status = _recorded_status(events, "pytest_sessionfinish:")
    integrity = _integrity_problem(events) if is_pytest else None
    raw = _raw_counts(events) if is_pytest else None
    raw_failures = (raw or {}).get("failed", 0) + (raw or {}).get("errors", 0)
    if result.timed_out:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = f"执行超时（>{criterion.timeout_seconds:.0f}s），未得出结论"
    elif result.exit_code is None:
        outcome = VerificationOutcome.EXECUTION_ERROR
        detail = "进程未产生退出码"
    elif result.exit_code != 0:
        outcome = VerificationOutcome.ACCEPTANCE_FAILED
        detail = f"命令返回 {result.exit_code}"
    elif is_python and provenance_off and not {"start", "shutdown"} <= events:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            f"命令返回 0，但使用了 {provenance_off}：该选项会禁用验证探针的注入"
            "（PYTHONPATH/site 被忽略），无法确认验收代码执行完成；请改写成不带该选项的形式"
        )
    elif is_python and not {"start", "shutdown"} <= events:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            "命令返回 0，但验证探针未观察到正常的解释器启动/退出标记（atexit 未执行，"
            "疑似 os._exit 或提前终止），不能确认验收代码执行完成"
        )
    elif expects_completion and completion is None:
        outcome = VerificationOutcome.INCONCLUSIVE
        if aborted is not None:
            detail = (
                f"命令返回 0，但验收代码是被中途退出中断的（退出状态 {aborted} 来自被导入的"
                "模块，而非验收代码本身执行到末尾），不能确认验收通过"
            )
        else:
            detail = "命令返回 0，但验收代码未执行到末尾（完成标记缺失，进程提前终止）"
    elif expects_completion and completion != 0:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = f"进程退出码 0 与验收代码记录的退出状态 {completion} 不一致"
    elif is_pytest and integrity is not None:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = f"命令返回 0，但 pytest 运行环境被改动或损坏（{integrity}），结果不可采信"
    elif is_pytest and session_status is None:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = "命令返回 0，但 pytest 未记录会话结束标记（测试可能在结束前被终止）"
    elif is_pytest and session_status != 0:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = f"进程退出码 0 与 pytest 会话退出状态 {session_status} 不一致"
    elif is_pytest and raw is None:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = "命令返回 0，但探针未记录逐用例结果，不能确认测试真的运行并通过"
    elif is_pytest and raw_failures > 0:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            f"命令返回 0，但探针逐用例记录到 {raw_failures} 个失败/错误（{raw}），"
            "与 pytest 自身的退出状态矛盾，结果不可采信"
        )
    else:
        outcome = VerificationOutcome.PASSED
        detail = "命令返回 0"
        if raw is not None:
            detail += f"，探针逐用例记录：{raw}"
    return CheckOutcome(
        kind=kind,
        name=criterion.criterion_id,
        outcome=outcome,
        detail=f"{detail}；输出：{result.digest(240)}",
        argv=original,
        exit_code=result.exit_code,
        seconds=result.seconds,
        output_digest=result.digest(240),
        authored_by=criterion.authored_by,
        disclosure=criterion.disclosure,
        redacted_kinds=result.redacted_kinds,
    )


def check_regression(
    workspace: Workspace,
    command: list[str],
    *,
    baseline_failures: int | None,
    timeout_seconds: float,
    allow_network: bool = False,
    skipped_large: Iterable[str] = (),
    baseline_skipped: int | None = None,
    observations: dict | None = None,
) -> CheckOutcome:
    """Run the repository's own suite; a pre-existing failure is not a regression.

    ``baseline_failures`` is the failure count on the base commit, measured by
    whoever wrote the task. If it is not known and the suite fails, the patch is
    blamed — the default in a benchmark whose base commits are green — and that
    assumption is stated rather than hidden. If the count cannot be read out of
    the output, the outcome is ``INCONCLUSIVE``.

    ``baseline_skipped`` is the same idea for skipped cases: zero unless the
    task declares the base commit's own skips. A suite that skips *more* than
    declared is ``INCONCLUSIVE`` — a patch that turns failing tests into skips
    is silencing them, and the probe's per-case count is what catches it.

    The exit code *dominates* the parsed count: the audit showed that a filler
    line containing ``0 failed`` before a real ``N failed`` summary (with the
    old head-only truncation and an unanchored regex) turned a failing suite
    into a pass. A non-zero exit is a regression unless the task declared
    pre-existing baseline failures and the parsed count is within that slack.

    A zero exit is a pass only when the harness's start/shutdown markers, pytest's
    own session status, the probe's per-case outcomes and the absence of runner
    tampering all agree — and when the copy the suite ran on was faithful.
    ``skipped_large`` is the workspace's own record of files the copy left behind;
    a suite that could not import them is not evidence about the patch, so a
    non-empty list makes the check ``INCONCLUSIVE`` rather than blaming the patch
    for a collection error the harness itself caused (audit P1).
    """
    if not command:
        return CheckOutcome(
            kind=CheckKind.REGRESSION,
            name="original_suite",
            outcome=VerificationOutcome.INCONCLUSIVE,
            detail="任务未声明原始测试命令",
        )
    withheld = sorted(set(skipped_large))
    if withheld:
        return CheckOutcome(
            kind=CheckKind.REGRESSION,
            name="original_suite",
            outcome=VerificationOutcome.INCONCLUSIVE,
            detail=(
                f"工作区副本缺少 {len(withheld)} 个超过单文件上限的文件"
                f"（{', '.join(withheld[:3])} 等）；原始测试跑在不完整的副本上，"
                "无法据此判定补丁，结果记为未结论而不是回归失败"
            ),
            argv=list(command),
        )
    policy = SandboxPolicy(timeout_seconds=timeout_seconds, allow_network=allow_network)
    original = list(command)
    with _provenance(workspace.root) as proof:
        executed, is_pytest = _pytest_command(original)
        is_python = _is_python_command(executed)
        try:
            result: ExecutionResult | None = run(
                executed,
                cwd=workspace.root,
                workspace_root=workspace.root,
                policy=policy,
                extra_env={"PYTHONPATH": _pythonpath_for(workspace, proof.root)},
                scrub=[str(workspace.root), str(workspace.original_root)],
            )
            launch_error: Exception | None = None
        except Exception as error:
            result = None
            launch_error = error
        events = proof.events() if result is not None else set()
    if result is None:
        return CheckOutcome(
            kind=CheckKind.REGRESSION,
            name="original_suite",
            outcome=VerificationOutcome.EXECUTION_ERROR,
            detail=f"原始测试未能执行：{type(launch_error).__name__}: {launch_error}",
            argv=original,
        )
    text = result.stdout + "\n" + result.stderr
    summary = pytest_summary(text)
    failures = failed_count(text)
    allowed = baseline_failures or 0
    allowed_skips = baseline_skipped or 0
    session_status = _recorded_status(events, "pytest_sessionfinish:")
    provenance_ok = (not is_python) or {"start", "shutdown"} <= events
    session_ok = (not is_pytest) or session_status == result.exit_code
    integrity = _integrity_problem(events) if is_pytest else None
    raw = _raw_counts(events) if is_pytest else None
    if observations is not None and raw is not None:
        observations.update(counts=raw, node_sha256=_event_value(events, "pytest_nodes:"))
    raw_failures = (raw or {}).get("failed", 0) + (raw or {}).get("errors", 0)
    raw_skipped = (raw or {}).get("skipped", 0)
    if result.timed_out:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = f"原始测试超时（>{timeout_seconds:.0f}s）"
    elif result.exit_code is None:
        outcome = VerificationOutcome.EXECUTION_ERROR
        detail = "原始测试进程未产生退出码"
    elif not provenance_ok:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            f"退出码 {result.exit_code}，但验证探针未观察到正常的解释器启动/退出标记"
            "（atexit 未执行，疑似 os._exit 或提前终止），结果不可采信"
        )
    elif not session_ok:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            f"退出码 {result.exit_code}，但 pytest 会话结束标记缺失或与退出码不一致"
            f"（记录为 {session_status}），结果不可采信"
        )
    elif is_pytest and integrity is not None:
        outcome = VerificationOutcome.INCONCLUSIVE
        detail = (
            f"退出码 {result.exit_code}，但 pytest 运行环境被改动或损坏（{integrity}），"
            "结果不可采信"
        )
    elif result.exit_code == 0:
        if is_pytest and raw is None:
            outcome = VerificationOutcome.INCONCLUSIVE
            detail = "退出码 0，但探针未记录逐用例结果，不能确认测试真的运行并通过"
        elif is_pytest and raw_failures > 0:
            # The probe counts each case from ``call.excinfo``, before any report
            # object exists, so an in-scope patch that rewrites failing outcomes
            # (to passed, or to skipped) contradicts itself here.
            outcome = VerificationOutcome.INCONCLUSIVE
            detail = (
                f"退出码 0，但探针逐用例记录到 {raw_failures} 个失败/错误（{raw}），"
                "与 pytest 自身的退出状态矛盾，结果不可采信"
            )
        elif is_pytest and raw_skipped > allowed_skips:
            outcome = VerificationOutcome.INCONCLUSIVE
            detail = (
                f"退出码 0，但探针逐用例记录到 {raw_skipped} 个被跳过的用例（{raw}）；"
                f"任务声明的基线只允许 {allowed_skips} 个跳过，"
                "多出的跳过不是通过，回归结果不完整，记为未结论"
            )
        elif failures is not None and failures > allowed:
            if is_pytest:
                # Exit code 0, session status 0 and a probe that counted every
                # case clean are the runner's own testimony. A text line that
                # disagrees (an ``atexit`` handler printing some other runner's
                # summary, an audit counterexample) used to be able to *fail* a
                # green suite; the bookkeeping wins over the prose.
                outcome = VerificationOutcome.PASSED
                detail = (
                    "退出码 0，探针逐用例记录无失败"
                    f"（{raw}）；输出末尾出现与之矛盾、报告失败 {failures} 项的汇总行，"
                    "已以探针记录为准"
                )
            else:
                outcome = VerificationOutcome.REGRESSION_FAILED
                detail = (
                    f"退出码 0，但输出汇总报告失败 {failures} 项（基线允许 {allowed} 项），"
                    "退出码与汇总矛盾，按失败处理"
                )
        elif is_pytest and summary is None:
            outcome = VerificationOutcome.INCONCLUSIVE
            detail = "退出码 0，但输出中没有可解析的 pytest 汇总行（测试未运行完就退出？）"
        else:
            outcome = VerificationOutcome.PASSED
            detail = "退出码 0" + (
                f"，pytest 汇总：{summary}，探针逐用例：{raw}"
                if is_pytest and summary is not None
                else (f"，pytest 汇总：{summary}" if summary is not None else "")
            )
    elif allowed > 0 and failures is not None and failures <= allowed:
        outcome = VerificationOutcome.PASSED
        detail = (
            f"退出码 {result.exit_code}，失败 {failures} 项 ≤ 基线允许 {allowed} 项"
            "（基线既有失败，不判为回归）"
        )
    else:
        detail = f"退出码 {result.exit_code}"
        if failures is not None:
            detail += f"，失败 {failures} 项（基线允许 {allowed} 项）"
        else:
            detail += "，且无法从输出解析失败数；按失败处理"
        outcome = VerificationOutcome.REGRESSION_FAILED
    return CheckOutcome(
        kind=CheckKind.REGRESSION,
        name="original_suite",
        outcome=outcome,
        detail=f"{detail}；输出：{result.digest(240)}",
        argv=original,
        exit_code=result.exit_code,
        seconds=result.seconds,
        output_digest=result.digest(240),
        redacted_kinds=result.redacted_kinds,
    )


def shadowed_harness_modules(workspace: Workspace) -> list[str]:
    """Workspace files that would shadow a module the harness itself imports.

    The interpreter resolves ``import pluggy`` by walking ``sys.path``, and the
    workspace sits on it ahead of site-packages (that is the point of
    ``_pythonpath_for``). A ``src/pluggy.py`` therefore *replaces* pluggy inside
    the verification child before pytest is even imported — the audit's P0 was
    exactly that, with the shim coercing every failing report to passed.

    A changed path is already fatal (see ``PROTECTED_BY_DEFAULT``); this catches
    the case the tamper check structurally cannot, a shadow file that was there
    at the base commit and is therefore not "changed". Either way the answer is
    fail-closed, and it is decided by the parent process, not by code running
    inside the child.
    """
    hits: list[str] = []
    for path in workspace.files():
        name = path.rsplit("/", 1)[-1]
        # A module file: pytest inserts the directory of any test file it
        # collects without an ``__init__.py``, so a ``pluggy.py`` anywhere in
        # the tree can end up ahead of site-packages. Any depth counts.
        if name.endswith(".py") and name[:-3] in HARNESS_MODULES:
            hits.append(path)
    # A package directory only shadows from a place the interpreter treats as a
    # top-level import root: the workspace root, or ``src``. A ``docs/packaging``
    # is not a module anyone imports, and calling it a shadow would fail honest
    # repositories for their directory names.
    for path in workspace.files():
        if not path.endswith("/__init__.py"):
            continue
        package = path.rsplit("/", 1)[0]
        parts = package.split("/")
        if parts[0] in HARNESS_MODULES or (
            len(parts) > 1 and parts[0] == "src" and parts[1] in HARNESS_MODULES
        ):
            hits.append(package + "/")
    return sorted(set(hits))


def evidence_from(checks: list[CheckOutcome]) -> list[EvidenceItem]:
    """Turn check results into evidence, and keep the *kind* of each claim honest."""
    items: list[EvidenceItem] = []
    for check in checks:
        if check.kind is CheckKind.PROPOSED:
            items.append(
                EvidenceItem(
                    kind=EvidenceKind.INFERENCE,
                    statement=f"模型自拟检查 {check.name} 结果为 {check.outcome}",
                    source=f"{check.kind}/{check.name}",
                    detail="由模型自行提出，不作为通过依据",
                )
            )
            continue
        if check.outcome in (
            VerificationOutcome.INCONCLUSIVE,
            VerificationOutcome.EXECUTION_ERROR,
        ):
            items.append(
                EvidenceItem(
                    kind=EvidenceKind.UNKNOWN,
                    statement=f"{check.name} 未得出结论：{check.detail[:120]}",
                    source=f"{check.kind}/{check.name}",
                )
            )
            continue
        items.append(
            EvidenceItem(
                kind=EvidenceKind.VERIFIED_FACT,
                statement=f"{check.name} 实际执行结果为 {check.outcome}（exit={check.exit_code}）",
                source=f"{check.kind}/{check.name}",
                # ``output_digest`` is already bounded by its producer
                # (``ExecutionResult.digest(240)``); a second 200-char cut here
                # only removed the failure summary from the evidence item.
                detail=check.output_digest,
            )
        )
    return items


def verify(
    workspace: Workspace,
    *,
    scope: Iterable[str],
    protected: Iterable[str],
    regression_command: list[str],
    acceptance: Iterable[AcceptanceCriterion],
    proposed: Iterable[AcceptanceCriterion] = (),
    baseline_failures: int | None = None,
    baseline_skipped: int | None = None,
    regression_timeout: float = 600.0,
    allow_network: bool = False,
    regression_observations: dict | None = None,
) -> VerificationReport:
    """Run the whole verdict, short-circuiting on the two fatal checks.

    Tampering and scope violations stop the run because neither can be remedied
    by "trying harder": an edited test suite is not evidence, and a patch that
    went outside its scope is not the patch that was asked for. Everything else
    runs, and the worst outcome decides.
    """
    started = time.monotonic()
    changed = workspace.changed_paths()
    protected_list = [entry for entry in protected if entry.strip()]
    scope_list = [entry.strip() for entry in scope if entry.strip()]

    tamper = check_tampering(workspace, protected=protected_list)
    checks: list[CheckOutcome] = [tamper]
    if tamper.outcome is VerificationOutcome.VERIFIER_TAMPERED:
        # Nothing further is worth running: the tests that would be run are the
        # tests that were changed.
        return VerificationReport(
            outcome=VerificationOutcome.VERIFIER_TAMPERED,
            checks=checks,
            evidence=evidence_from(checks),
            changed_paths=changed,
            protected_paths=protected_list,
            scope_paths=scope_list,
            seconds=round(time.monotonic() - started, 3),
        )

    # A shadowing module is not "a changed path" — the base commit may have
    # shipped it — so the tamper check cannot see it, and every test the run
    # executes would be decided by code the agent (or the task repo) supplied.
    # Nothing below is worth running in that state.
    shadows = shadowed_harness_modules(workspace)
    if shadows:
        checks.append(
            CheckOutcome(
                kind=CheckKind.SCOPE,
                name="harness_modules_not_shadowed",
                outcome=VerificationOutcome.INCONCLUSIVE,
                detail=(
                    "工作区包含与验证器自身依赖同名的模块，会遮蔽真实的 pytest/pluggy："
                    + ", ".join(shadows[:5])
                ),
            )
        )
        return VerificationReport(
            outcome=VerificationOutcome.INCONCLUSIVE,
            checks=checks,
            evidence=evidence_from(checks),
            changed_paths=changed,
            protected_paths=protected_list,
            scope_paths=scope_list,
            seconds=round(time.monotonic() - started, 3),
        )

    scope_check = check_scope(workspace, scope=scope_list, protected=protected_list)
    checks.append(scope_check)
    checks.append(
        check_regression(
            workspace,
            list(regression_command),
            baseline_failures=baseline_failures,
            baseline_skipped=baseline_skipped,
            timeout_seconds=regression_timeout,
            allow_network=allow_network,
            skipped_large=workspace.skipped_large,
            observations=regression_observations,
        )
    )
    for criterion in acceptance:
        checks.append(
            run_criterion(
                workspace, criterion, kind=CheckKind.ACCEPTANCE, allow_network=allow_network
            )
        )
    # A patch can act *while the suite runs*: a fixture or an import can write a
    # conftest.py or rewrite a test file between the pre-run snapshot and the
    # next check. Re-reading the workspace afterwards is the only way that shows
    # up — and the pre-run-only version was a P0: plant a conftest during the
    # regression run and neither tamper nor scope ever sees it.
    after = workspace.changed_paths()
    if after:
        checks.append(
            check_tampering(
                workspace,
                protected=protected_list,
                name="protected_paths_unchanged_after_execution",
            )
        )
        checks.append(
            check_scope(
                workspace,
                scope=scope_list,
                protected=protected_list,
                name="declared_scope_respected_after_execution",
            )
        )
    for criterion in proposed:
        checks.append(
            run_criterion(
                workspace, criterion, kind=CheckKind.PROPOSED, allow_network=allow_network
            )
        )
    decided = [check for check in checks if check.kind is not CheckKind.PROPOSED]
    return VerificationReport(
        # Model-authored checks are diagnostics, in both directions: they are
        # recorded and fed back for repair, but they neither rescue a failing run
        # nor sink a passing one.
        outcome=worst(check.outcome for check in decided),
        checks=checks,
        evidence=evidence_from(checks),
        changed_paths=sorted(set(changed) | set(workspace.changed_paths())),
        protected_paths=protected_list,
        scope_paths=scope_list,
        seconds=round(time.monotonic() - started, 3),
    )


__all__ = [
    "HARNESS_MODULES",
    "PROTECTED_BY_DEFAULT",
    "VERDICT_SEVERITY",
    "CheckKind",
    "CheckOutcome",
    "EvidenceItem",
    "VerificationReport",
    "check_regression",
    "check_scope",
    "check_tampering",
    "evidence_from",
    "failed_count",
    "protected_hits",
    "pytest_summary",
    "run_criterion",
    "shadowed_harness_modules",
    "verify",
    "worst",
]
