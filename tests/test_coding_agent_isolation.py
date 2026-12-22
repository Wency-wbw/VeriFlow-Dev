"""Isolation regressions: process containment, bounded capture, confined writes.

Each test here began as a counterexample from an independent security audit
(``INDEPENDENT_SECURITY_AUDIT.md``), not as a restatement of the implementation's
own intent:

* a timed-out command's **grandchildren** survived the kill, because only the
  direct child was signalled — and a grandchild that called ``setsid`` was
  unreachable by ``killpg`` altogether;
* a command that exited normally while a descendant held its stdout was reported
  as a **timeout**, and its own output was dropped, because the readers only
  publish at EOF;
* a child that flooded its stdout was captured without a retained bound, so the
  harness's own memory was the only thing reacting to the flood;
* ``materialise`` joined the task id onto its root **unchecked**, so an id or a
  file key of ``../x`` could write — or ``rmtree`` — outside the materialisation
  root before git recreated it.

The write-side tests pin the refusal rather than the mechanism: a symlinked
target or parent that resolves out of the workspace must raise, and the file
outside must be byte-identical afterwards.
"""

import os
import sys
import time
from pathlib import Path

import pytest

from optimind.coding_agent.editing import Workspace, WorkspaceError
from optimind.coding_agent.repository import RepositoryError
from optimind.coding_agent.sandbox import SandboxPolicy, rlimit_as_status, run
from optimind.coding_agent.tasks import T1_SINGLE_FILE, materialise

POSIX_GROUPS = sys.platform != "win32"


@pytest.fixture
def bare_repo(tmp_path: Path) -> Path:
    """A directory the sandbox may use as a workspace; contents do not matter."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "calc.py").write_text("total = 1\n", encoding="utf-8")
    return root


def _grandchild_pids(text: str) -> list[int]:
    pids: list[int] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "GRANDCHILD":
            pids.append(int(parts[1]))
    return pids


def _wait_gone(pid: int, *, timeout: float = 5.0) -> bool:
    """True once the pid is gone.

    Polled rather than checked once: a killed process is reaped by its new
    parent (``init``/``launchd``) a moment after the signal, and a zombie still
    answers ``kill(pid, 0)``. The point of the test is that the process does not
    *survive*, so a short grace is the honest way to ask.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:  # pragma: no cover - not our process to signal
            return False
        time.sleep(0.05)
    return False


# --- process containment -------------------------------------------------------


@pytest.mark.skipif(not POSIX_GROUPS, reason="process groups are POSIX-only")
def test_a_timed_out_command_takes_its_grandchildren_with_it(bare_repo: Path):
    """Killing the direct child is not containment: its own children outlive it.

    Two grandchildren, deliberately different in kind — one stays in the
    command's process group, one leaves it with ``setsid`` (the parenting sweep
    in ``_descendants`` is the only thing that can name the second one, and it
    has to read the tree *before* the kill, because afterwards it is reparented
    and unfindable).
    """
    script = (
        "import subprocess, sys, time\n"
        "plain = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print('GRANDCHILD', plain.pid, flush=True)\n"
        "escaped = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True\n"
        ")\n"
        "print('GRANDCHILD', escaped.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=SandboxPolicy(timeout_seconds=1.5),
    )
    assert result.timed_out is True
    assert result.exit_code is None  # the harness killed it; it did not exit
    grandchildren = _grandchild_pids(result.stdout)
    assert len(grandchildren) == 2, result.stdout
    assert all(_wait_gone(pid) for pid in grandchildren)


@pytest.mark.skipif(not POSIX_GROUPS, reason="process groups are POSIX-only")
def test_a_command_whose_descendant_holds_stdout_is_not_a_timeout(bare_repo: Path):
    """The command exited; something it left behind kept the pipe open.

    Reporting a timeout here would be a false verdict on a command that
    succeeded — and returning early instead would drop its own output, since the
    readers publish only at EOF. The expected result is both: an exit code of 0,
    the command's output present, and no wait for the timeout.
    """
    script = (
        "import subprocess, sys\n"
        "background = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print('GRANDCHILD', background.pid, flush=True)\n"
        "print('CHILD-DONE', flush=True)\n"
    )
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=SandboxPolicy(timeout_seconds=5.0),
    )
    assert result.timed_out is False
    assert result.exit_code == 0
    assert "CHILD-DONE" in result.stdout
    # The 5 s ceiling must not have been what ended the call.
    assert result.seconds < 3.0
    held = _grandchild_pids(result.stdout)
    assert len(held) == 1
    assert _wait_gone(held[0])


@pytest.mark.skipif(not POSIX_GROUPS, reason="process groups are POSIX-only")
def test_a_same_group_descendant_does_not_survive_a_normal_exit(bare_repo: Path):
    """A descendant that redirects its own output holds no pipe — and used to live.

    The second-round audit's finding: the group was only killed when a reader was
    still blocked on a held pipe. A background child with stdin/stdout/stderr
    redirected to ``/dev/null`` therefore outlived ``run()`` and could keep
    writing into the workspace after the verdict had been computed. The command
    is over; nothing it spawned may outlive it.
    """
    script = (
        "import subprocess, sys\n"
        "with open('/dev/null', 'w') as sink:\n"
        "    background = subprocess.Popen(\n"
        "        [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "        stdout=sink, stderr=sink, stdin=subprocess.DEVNULL,\n"
        "    )\n"
        "print('GRANDCHILD', background.pid, flush=True)\n"
        "print('CHILD-DONE', flush=True)\n"
    )
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=SandboxPolicy(timeout_seconds=10.0),
    )
    assert result.timed_out is False
    assert result.exit_code == 0
    assert "CHILD-DONE" in result.stdout
    held = _grandchild_pids(result.stdout)
    assert len(held) == 1, result.stdout
    assert _wait_gone(held[0]), "a same-group descendant survived the command"


@pytest.mark.skipif(not POSIX_GROUPS, reason="process groups are POSIX-only")
def test_an_escaped_descendant_holding_the_pipe_marks_the_capture_incomplete(bare_repo: Path):
    """A ``setsid`` escapee that keeps the write end open loses bytes.

    The harness cannot collect what that process never closes, so the result is
    marked ``truncated`` with a note on stderr — never reported as a short but
    complete capture. Exit status and the command's own output are still kept.
    """
    script = (
        "import subprocess, sys\n"
        "escaped = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "    start_new_session=True,\n"
        ")\n"
        "print('GRANDCHILD', escaped.pid, flush=True)\n"
        "print('CHILD-DONE', flush=True)\n"
    )
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=SandboxPolicy(timeout_seconds=10.0),
    )
    assert result.timed_out is False
    assert result.exit_code == 0
    assert "CHILD-DONE" in result.stdout
    assert result.truncated is True
    assert "逃出进程组" in result.stderr
    escaped_pids = _grandchild_pids(result.stdout)
    assert len(escaped_pids) == 1
    # Best-effort only: the sweep names the escapee only while its parent chain
    # is still readable, so this is where the limitation bites. Clean up so the
    # test does not leave a sleeper behind.
    if not _wait_gone(escaped_pids[0], timeout=1.0):
        try:
            os.kill(escaped_pids[0], 9)
        except ProcessLookupError:
            pass


def test_the_memory_ceiling_is_enforced_where_the_platform_supports_it(bare_repo: Path):
    """``RLIMIT_AS``: a test that tries to allocate a gigabyte is refused.

    The audit finding was that memory was uncapped — the only thing stopping an
    allocation bomb was the host's own OOM behaviour. The cap is per process, so
    the check is that *this* allocation raises ``MemoryError`` rather than
    succeeding. Not every platform enforces a finite address-space limit (Darwin
    answers EINVAL), and then the honest thing is for the snapshot to say so.
    """
    status = rlimit_as_status()
    policy = SandboxPolicy(timeout_seconds=30.0, memory_bytes=512 * 1024**2)
    assert policy.snapshot()["memory_enforcement"] == status
    if status != "RLIMIT_AS":
        assert "not enforced" in status or "unsupported" in status
        return  # pragma: no cover - platform has no enforceable RLIMIT_AS
    script = (
        "import resource\n"
        "assert resource.getrlimit(resource.RLIMIT_AS) == (512 * 1024**2, 512 * 1024**2)\n"
        "try:\n"
        "    blob = bytearray(1024 ** 3)\n"
        "except MemoryError:\n"
        "    print('ALLOCATION-REFUSED', flush=True)\n"
        "    raise SystemExit(3)\n"
        "print('ALLOCATION-SUCCEEDED', len(blob), flush=True)\n"
    )
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=policy,
    )
    assert result.timed_out is False, result.stderr
    assert result.exit_code == 3, (result.exit_code, result.stdout, result.stderr)
    assert "ALLOCATION-REFUSED" in result.stdout


# --- bounded capture -----------------------------------------------------------


def test_a_flooded_stdout_is_bounded_while_still_being_drained(bare_repo: Path):
    """A child that fills its pipe blocks forever if the parent stops reading,
    and the parent's memory is what "keep reading" would otherwise cost. Both
    halves are asserted: the child finishes (it was drained), and what the
    harness kept is bounded by the policy."""
    script = (
        "import sys\n"
        "chunk = ''.join(f'flood-{index:07d} ' for index in range(800))\n"
        "for _ in range(700):\n"
        "    sys.stdout.write(chunk)\n"
        "sys.stdout.write('\\nFLOOD-END\\n')\n"
        "sys.stdout.flush()\n"
    )
    ceiling = 4096
    result = run(
        [sys.executable, "-c", script],
        cwd=bare_repo,
        workspace_root=bare_repo,
        policy=SandboxPolicy(timeout_seconds=20.0, max_output_bytes=ceiling),
    )
    assert result.exit_code == 0  # drained, not blocked
    assert result.timed_out is False
    assert result.truncated is True
    assert "已截断" in result.stdout
    assert "FLOOD-END" in result.stdout  # the tail is what carries verdicts
    assert len(result.stdout) <= ceiling + 64
    assert result.seconds < 5.0


# --- confined writes -----------------------------------------------------------


def test_write_text_refuses_a_target_symlinked_out_of_the_workspace(
    bare_repo: Path, tmp_path: Path
):
    outside = tmp_path / "host_secret.txt"
    outside.write_text("host data\n", encoding="utf-8")
    with Workspace(bare_repo) as workspace:
        target = workspace.root / "src" / "calc.py"
        target.unlink()
        target.symlink_to(outside)
        with pytest.raises((WorkspaceError, RepositoryError)):
            workspace.write_text("src/calc.py", "pwned\n")
    assert outside.read_text(encoding="utf-8") == "host data\n"


def test_write_text_refuses_a_parent_symlinked_out_of_the_workspace(
    bare_repo: Path, tmp_path: Path
):
    outside = tmp_path / "host_dir"
    outside.mkdir()
    with Workspace(bare_repo) as workspace:
        (workspace.root / "linkdir").symlink_to(outside, target_is_directory=True)
        with pytest.raises((WorkspaceError, RepositoryError)):
            workspace.write_text("linkdir/evil.py", "pwned\n")
    assert sorted(path.name for path in outside.iterdir()) == []


def test_write_text_refuses_an_absolute_path_or_a_leading_dotdot(bare_repo: Path, tmp_path: Path):
    outside = tmp_path / "outside.py"
    with Workspace(bare_repo) as workspace:
        for relative in (str(outside), "../outside.py", "src/../../outside.py"):
            with pytest.raises(RepositoryError):
                workspace.write_text(relative, "pwned\n")
    assert not outside.exists()


# --- materialise containment --------------------------------------------------


def test_materialise_refuses_a_task_id_that_is_not_a_single_path_segment(tmp_path: Path):
    """The dangerous half is the deletion, not the write: the id was joined onto
    the root and then ``rmtree``'d, so ``../victim`` used to delete a directory
    outside the root before git recreated it."""
    relative = tmp_path / "root"
    relative.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("do not delete\n", encoding="utf-8")
    for task_id in ("../victim", "a/b", "..", ".", "", "   ", "\\x"):
        definition = T1_SINGLE_FILE.model_copy(update={"task_id": task_id})
        with pytest.raises(ValueError):
            materialise(definition, relative)
    assert (victim / "keep.txt").read_text(encoding="utf-8") == "do not delete\n"


def test_materialise_refuses_a_file_key_that_escapes_the_task_repository(tmp_path: Path):
    """A ``files`` key is a write destination; an absolute one, or one that
    climbs out with ``..``, must be refused before anything is written — and
    before the existing copy is removed."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.py"
    bad_keys = ["/tmp/optimind_materialise_escape.py", "../outside.py", "src/../../outside.py", ""]
    for key in bad_keys:
        files = dict(T1_SINGLE_FILE.files)
        files[key] = "# planted\n"
        definition = T1_SINGLE_FILE.model_copy(update={"files": files})
        with pytest.raises(ValueError):
            materialise(definition, root)
    assert not outside.exists()


def test_materialise_still_writes_the_well_formed_task_it_was_given(tmp_path: Path):
    """The containment checks must not have made the ordinary path unusable."""
    repo, head = materialise(T1_SINGLE_FILE, tmp_path / "root")
    assert repo.is_dir()
    assert head
    for relative in T1_SINGLE_FILE.files:
        assert (repo / relative).is_file(), relative
