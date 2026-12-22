"""Process isolation for executing untrusted repository code.

The work order is explicit that safety must be *executed*, not asserted in a
prompt. This module therefore does not ask the model nicely; it removes the
capabilities it can remove:

**Enforced**
* **argv only, never a shell string** — nothing to interpolate, nothing to quote
  around, no second command smuggled in through a parameter.
* **Allow-listed environment.** Not a deny-list: the child gets exactly the
  variable names in ``SandboxPolicy.env_allowlist``, so ``*_API_KEY``,
  ``OPTIMIND_*`` and every other secret is absent by construction rather than by
  remembering to add each one. ``HOME`` is redirected into the sandbox, so the
  user's real dotfiles (and any credentials in them) are not reachable via the
  environment.
* **Working directory confined to the workspace** (checked, not assumed).
* **Hard timeout**, output byte caps, and POSIX ``RLIMIT_CPU`` / ``RLIMIT_FSIZE``
  / ``RLIMIT_AS`` so a fork bomb of work, a disk-filling test or an unbounded
  allocation dies instead of taking the host. ``RLIMIT_AS`` is only real where
  the platform accepts a finite address-space limit: Linux does; Darwin answers
  ``EINVAL`` to any change, so on macOS memory is **not** capped. Which one it
  was is recorded in ``SandboxPolicy.snapshot()["memory_enforcement"]`` rather
  than assumed.
* **The whole process group is killed**, not just the direct child: on timeout,
  and again *unconditionally after a normal exit* (``start_new_session`` +
  ``killpg`` on a pgid resolved while the child was alive, plus a best-effort
  sweep of descendants read out of ``ps`` before the group dies). The earlier
  version only killed the group when a reader was still blocked, so a same-group
  descendant that redirected its own output survived ``run()`` and kept writing
  into the workspace after the verdict was computed.
* **Bounded capture**: output is read through a cap that keeps the *first and
  last* bytes rather than buffering the whole stream in the parent. Head-only
  truncation keeps a test's filler and throws away its verdict, which prints at
  the end.
* **Redaction before persistence** — stdout/stderr go through
  ``agent.redaction.redact`` on the way out, so a secret that reaches a print
  statement does not reach the evidence file.

**Best-effort, and declared as such**
* **Network denial is NOT enforced at kernel level.** There is no namespace or
  firewall here. ``allow_network=False`` strips proxy-related variables and points
  ``HTTP(S)_PROXY``/``ALL_PROXY`` at a closed loopback port, which breaks clients
  that honour proxy settings — Python's ``urllib``/``requests``/``httpx`` do.
  A process that opens a raw socket and ignores proxy variables can still reach
  the network. This is recorded as a known limitation, not quietly implied away;
  see ``KNOWN_LIMITATIONS.md``.

* **There is NO filesystem confinement.** A sandboxed process runs as the same
  user as the harness, with no jail, so it can write any path it can name: the
  original checkout, another run's workspace, the evidence directory. What the
  *harness itself* writes is confined (``Workspace``); what the *executed code*
  writes is not. Path confinement applies to the harness's own API calls, not to
  the child. A later run that reuses the same checkout therefore inherits
  whatever an earlier run's code left behind.
* **A descendant that calls ``setsid()`` leaves the process group** and is only
  reaped on a best-effort basis (by PID, before the group is killed). If it also
  holds the command's output pipe, the capture is reported as incomplete
  (``truncated``, plus a note on stderr) instead of passing off a partial result
  as a whole one.
* **``RLIMIT_NPROC`` is per real UID**, not per run: the sandbox shares the
  user's process budget, so the limit is neither a fair share nor a private one.
* **Harness death is not itself a kill switch.** There is no
  ``PR_SET_PDEATHSIG`` in this module; a sandboxed child does not die merely
  because the parent did. (The injected verification ``sitecustomize`` sets it
  for Python commands, which covers the common case — that is a property of the
  verifier's injection, not of this policy.)

Honest scope: this is designed to contain *ordinary* test execution gone wrong —
a runaway loop, a destructive fixture, a test that prints a token. It is not a
hardened adversarial jail for code that actively tries to escape. Each item above
is recorded in ``KNOWN_LIMITATIONS.md``.
"""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from pydantic import Field

from optimind.agent.redaction import redact
from optimind.coding_agent.repository import RepositoryError, resolve_within_root
from optimind.coding_agent.types import AgentModel

# Names only. A deny-list would have to anticipate every vendor's secret variable
# name; an allow-list cannot miss one.
SAFE_ENV_NAMES = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "PYTHONHASHSEED",
    "PYTHONDONTWRITEBYTECODE",
    "TMPDIR",
)
# Pointed at a closed loopback port when network is disallowed.
BLACKHOLE_PROXY = "http://127.0.0.1:9"


class SandboxDenied(Exception):
    """The request itself violated policy; nothing was executed."""


class SandboxPolicy(AgentModel):
    timeout_seconds: float = Field(default=300.0, gt=0)
    max_output_bytes: int = Field(default=200_000, ge=1024)
    allow_network: bool = False
    cpu_seconds: int = Field(default=180, ge=1)
    max_file_bytes: int = Field(default=64 * 1024 * 1024, ge=1024)
    memory_bytes: int = Field(default=4 * 1024**3, ge=64 * 1024**2)
    env_allowlist: list[str] = Field(default_factory=lambda: list(SAFE_ENV_NAMES))
    extra_env: dict[str, str] = Field(default_factory=dict)

    def snapshot(self) -> dict:
        return {
            "timeout_seconds": self.timeout_seconds,
            "max_output_bytes": self.max_output_bytes,
            "allow_network": self.allow_network,
            "cpu_seconds": self.cpu_seconds,
            "max_file_bytes": self.max_file_bytes,
            "memory_bytes": self.memory_bytes,
            "memory_enforcement": rlimit_as_status(),
            "env_names": sorted(self.env_allowlist),
            "extra_env_names": sorted(self.extra_env),
            "network_enforcement": (
                "unrestricted"
                if self.allow_network
                else "proxy-blackhole-only (not kernel-enforced)"
            ),
            "filesystem_write_enforcement": "none (same-uid process, no jail)",
        }


class ExecutionResult(AgentModel):
    argv: list[str]
    exit_code: int | None  # None when the process never produced one (timeout/signal)
    stdout: str = ""
    stderr: str = ""
    seconds: float = Field(ge=0)
    timed_out: bool = False
    truncated: bool = False
    redacted_kinds: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def digest(self, limit: int = 400) -> str:
        """Head **and** tail, for the same reason the capture keeps both.

        A test runner's verdict is at the end of its output. Keeping only the
        first ``limit`` characters preserved the progress dots and dropped the
        summary line, so a failing check's recorded detail could not name the
        failure it was reporting (found by the §Day-2 Future AGI eval sample
        E8, and it is the same rule ``_truncate`` already applies to captures).
        """
        text = (self.stdout + self.stderr).strip().replace("\n", " ")
        if len(text) <= limit:
            return text
        # Two-thirds to the tail: pytest's short summary ("FAILED tests/...::test_x
        # ... 1 failed, N passed") sits at the very end and can exceed half of the
        # budget on its own; a 50/50 split clipped the "F" off "FAILED" on the E8
        # regression run.
        head_cap = limit // 3
        tail_cap = limit - head_cap
        return f"{text[:head_cap]} ...[输出中段省略]... {text[-tail_cap:]}…({len(text)} chars)"


def build_environment(policy: SandboxPolicy, *, sandbox_home: Path) -> dict[str, str]:
    """Exactly the allow-listed variables; ``HOME`` and ``TMPDIR`` are redirected."""
    env: dict[str, str] = {}
    for name in policy.env_allowlist:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    env["HOME"] = str(sandbox_home)
    env["TMPDIR"] = str(sandbox_home)
    env["PYTHONNOUSERSITE"] = "1"
    if not policy.allow_network:
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ):
            env[name] = BLACKHOLE_PROXY
        env["NO_PROXY"] = ""
        env["no_proxy"] = ""
    for name, value in policy.extra_env.items():
        env[name] = value
    return env


def _apply_rlimits(policy: SandboxPolicy) -> None:  # pragma: no cover - POSIX only
    """Child-side limits; runs between fork and exec, so it must not allocate.

    Every limit here is per-process except ``RLIMIT_NPROC``, which the kernel
    applies **per real UID**: the child shares the user's process budget, so a
    fork bomb inside the sandbox can exhaust the same cap the user's own shell
    runs under. That is recorded as a limitation rather than described as a
    per-run resource cap.
    """
    try:
        import resource
    except ImportError:
        return
    resource.setrlimit(resource.RLIMIT_CPU, (policy.cpu_seconds, policy.cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (policy.max_file_bytes, policy.max_file_bytes))
    if hasattr(resource, "RLIMIT_AS"):
        try:
            resource.setrlimit(resource.RLIMIT_AS, (policy.memory_bytes, policy.memory_bytes))
        except (ValueError, OSError):
            pass
    if hasattr(resource, "RLIMIT_NPROC"):
        limit = 512
        try:
            resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))
        except (ValueError, OSError):
            pass


_RLIMIT_AS_STATUS: str | None = None
#: What "a memory cap" means for this probe. A realistic value, because Darwin's
#: threshold is not one: it accepts RLIMIT_AS only in the hundreds of gigabytes
#: and answers EINVAL below that, so probing with ``RLIM_INFINITY - 1`` would
#: report a cap that no policy would ever get.
_MEMORY_PROBE_BYTES = 512 * 1024**2


def _probe_rlimit_as() -> str:  # pragma: no cover - platform dependent
    try:
        import resource
    except ImportError:
        return "unsupported (no resource module)"
    if not hasattr(resource, "RLIMIT_AS"):
        return "unsupported (no RLIMIT_AS)"
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if soft != resource.RLIM_INFINITY:
        return "RLIMIT_AS"  # a finite cap is already in force in this process
    trial = (
        min(_MEMORY_PROBE_BYTES, hard) if hard != resource.RLIM_INFINITY else _MEMORY_PROBE_BYTES
    )
    try:
        resource.setrlimit(resource.RLIMIT_AS, (trial, hard))
    except (ValueError, OSError):
        return "not enforced (platform rejects a finite RLIMIT_AS)"
    try:
        resource.setrlimit(resource.RLIMIT_AS, (soft, hard))
    except (ValueError, OSError):  # pragma: no cover - restore failed
        pass
    return "RLIMIT_AS"


def rlimit_as_status() -> str:
    """Whether the memory ceiling is real on this platform, and if not, why not.

    The child applies ``RLIMIT_AS`` in a ``try/except`` (an unsupported limit
    must not stop the command from running), which means a platform that rejects
    it — macOS answers ``EINVAL`` to any realistic address-space limit — gets no
    cap and no error. Reporting the probe result in the policy snapshot is what
    keeps "memory is capped" from being claimed where it is not.
    """
    global _RLIMIT_AS_STATUS
    if _RLIMIT_AS_STATUS is None:
        _RLIMIT_AS_STATUS = _probe_rlimit_as()
    return _RLIMIT_AS_STATUS


def _truncate(raw: bytes, limit: int) -> tuple[str, bool]:
    """Head **and** tail, because a test runner's verdict is at the end.

    Keeping only the first ``limit`` bytes preserves the noise and discards the
    summary line, which is how a truncated capture could previously read as
    "no failures reported".
    """
    if len(raw) <= limit:
        return raw.decode("utf-8", "replace"), False
    head_cap = limit // 2
    tail_cap = limit - head_cap
    head = raw[:head_cap].decode("utf-8", "replace")
    tail = raw[-tail_cap:].decode("utf-8", "replace")
    return f"{head}\n...[已截断：仅保留首尾各约 {head_cap} 字节]...\n{tail}", True


def _assemble_capture(head: bytes, tail: bytes, truncated: bool, limit: int) -> tuple[bytes, bool]:
    if not truncated:
        return head, False
    # The marker travels with the bytes, so "this is a cut, not the whole story"
    # is visible in the evidence rather than inferred from a byte count.
    head_cap = limit // 2
    marker = f"\n...[已截断：仅保留首尾各约 {head_cap} 字节]...\n".encode()
    return head + marker + tail, True


def _read_bounded(
    stream, limit: int, live: list | None = None
) -> tuple[bytes, bool]:
    """Drain a pipe while retaining at most ``limit`` bytes of it.

    Draining matters as much as retaining: a child that fills its pipe blocks
    forever if the parent stops reading. The parent's own memory is what the cap
    protects, so overflow bytes are counted and dropped rather than stored.

    ``live`` is updated after every chunk with what has been read *so far*. A
    reader stuck on a pipe still held by a process that escaped the group never
    reaches EOF, and without this the bytes it did read were thrown away with it
    — so a command's own output vanished exactly when the capture was already
    marked incomplete. Publishing progressively keeps what arrived.
    """
    head_cap = limit // 2
    tail_cap = limit - head_cap
    head = bytearray()
    tail = bytearray()
    truncated = False
    # ``read1`` returns whatever one raw read produced; ``read(n)`` would block
    # until n bytes have accumulated or EOF, so a command that printed a short
    # line and left a descendant holding the pipe would never publish that line.
    while True:
        chunk = stream.read1(65536)
        if not chunk:
            break
        if len(head) < head_cap:
            take = min(head_cap - len(head), len(chunk))
            head += chunk[:take]
            chunk = chunk[take:]
        if chunk:
            truncated = True
            tail += chunk
            if len(tail) > tail_cap:
                del tail[: len(tail) - tail_cap]
        if live is not None:
            live[0] = _assemble_capture(bytes(head), bytes(tail), truncated, limit)
    return _assemble_capture(bytes(head), bytes(tail), truncated, limit)


def _start_readers(proc: subprocess.Popen, limit: int) -> tuple[list, list, list]:
    """Read both pipes in daemon threads, so neither can block the other.

    The readers are started *before* waiting on the process, and the wait is on
    the process — not on the pipes. Waiting for EOF first would mean a child that
    never closes its output could outlive its timeout, which is the failure the
    timeout exists to prevent.
    """

    def read(stream, sink: list) -> None:
        try:
            sink[0] = _read_bounded(stream, limit, sink)
        except (OSError, ValueError):  # pragma: no cover - stream closed under us
            sink[0] = (b"", False)

    out: list = [(b"", False)]
    err: list = [(b"", False)]
    threads = [
        threading.Thread(target=read, args=(proc.stdout, out), daemon=True),
        threading.Thread(target=read, args=(proc.stderr, err), daemon=True),
    ]
    for thread in threads:
        thread.start()
    return threads, out, err


def _descendants(pid: int) -> list[int]:  # pragma: no cover - POSIX/ps only
    """Best-effort descendant PIDs, read *before* the parent is killed.

    A child that calls ``setsid()`` leaves the process group, so ``killpg`` never
    reaches it; after its parent dies it is reparented and unfindable. Reading
    the tree first is the only chance to name it. Failures are ignored: this is
    a sweep, not the primary containment.
    """
    try:
        listing = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in listing.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            child, parent = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(parent, []).append(child)
    found: list[int] = []
    queue = [pid]
    while queue:
        current = queue.pop()
        for child in children.get(current, []):
            found.append(child)
            queue.append(child)
    return found


def _process_group(proc: subprocess.Popen) -> int | None:  # pragma: no cover - POSIX only
    """The child's process group, resolved while it is still alive."""
    if sys.platform == "win32":
        return None
    try:
        return os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError):
        return proc.pid


def _kill_process_tree(proc: subprocess.Popen, *, pgid: int | None = None) -> list[int]:
    """Kill the child, its group, and any descendant named before the kill.

    ``pgid`` is the group id *resolved while the child was alive*. Asking the
    kernel for it after ``wait()`` has reaped the child would risk naming a
    recycled pid that has since become a group leader; resolving it early costs
    nothing and removes that question.

    The descendant sweep runs first, because a child that called ``setsid()``
    leaves the group and can only be named while its parent chain still exists.
    Returns the PIDs that were swept, so a caller can tell "the group is
    empty" from "something escaped".
    """
    targets = _descendants(proc.pid)
    if sys.platform != "win32":
        group = pgid if pgid is not None else proc.pid
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for pid in targets:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    try:
        proc.kill()
    except OSError:  # pragma: no cover - already gone
        pass
    return targets


WORKSPACE_PLACEHOLDER = "<workspace>"


def _scrub(text: str, prefixes: Sequence[str]) -> str:
    """Replace known non-secret paths with a stable placeholder, before redaction.

    Two reasons this happens *before*: the evidence stays readable (an absolute
    temp path is noise in every line of a traceback), and the redactor — which
    errs toward over-redacting, correctly — does not mistake a 30-character temp
    directory name for a credential and replace it with ``[已脱敏]``.
    """
    for prefix in prefixes:
        if prefix:
            text = text.replace(str(prefix), WORKSPACE_PLACEHOLDER)
    return text


def run(
    argv: Sequence[str],
    *,
    cwd: Path | str,
    workspace_root: Path | str,
    policy: SandboxPolicy | None = None,
    extra_env: dict[str, str] | None = None,
    scrub: Sequence[str] = (),
) -> ExecutionResult:
    """Execute ``argv`` inside the workspace under the policy.

    Raises ``SandboxDenied`` when the request violates policy (empty argv,
    escaping cwd, an extra_env name that is not allow-listed). Policy violations
    are errors, never downgraded to a warning and then run anyway.
    """
    policy = policy or SandboxPolicy()
    if extra_env:
        unknown = sorted(set(extra_env) - set(policy.env_allowlist))
        if unknown:
            raise SandboxDenied(f"extra_env 含未授权变量名，拒绝执行：{unknown}")
        policy = policy.model_copy(update={"extra_env": extra_env})
    if not argv or not all(isinstance(part, str) and part for part in argv):
        raise SandboxDenied("argv 必须是非空字符串列表；不允许 shell 字符串。")
    if sys.platform == "win32" and policy.allow_network is False:
        raise SandboxDenied("当前平台未实现网络策略，拒绝在无网络约束下执行。")

    try:
        working = resolve_within_root(workspace_root, cwd)
    except RepositoryError as escaped:
        # A cwd outside the workspace is a policy violation like any other, and
        # callers are promised ``SandboxDenied`` for those — not whichever
        # exception the path helper happens to raise with.
        raise SandboxDenied(f"工作目录越出工作区：{cwd}（{escaped}）") from None
    if not working.is_dir():
        raise SandboxDenied(f"工作目录不存在：{cwd}")

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="optimind-sandbox-home-") as home:
        env = build_environment(policy, sandbox_home=Path(home))
        popen_kwargs: dict = {
            "cwd": str(working),
            "env": env,
            "shell": False,  # the whole point: no shell interpretation
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if sys.platform != "win32":
            popen_kwargs["preexec_fn"] = lambda: _apply_rlimits(policy)
            # Its own session, so the whole tree can be killed as one group.
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(list(argv), **popen_kwargs)  # noqa: S603 - argv, no shell
        except OSError as error:
            stdout = ""
            stderr = f"[sandbox] 无法启动进程：{error}"
            return ExecutionResult(
                argv=list(argv),
                exit_code=None,
                stdout=stdout,
                stderr=stderr,
                seconds=round(time.monotonic() - started, 3),
                timed_out=False,
            )
        pgid = _process_group(proc)
        threads, out_box, err_box = _start_readers(proc, policy.max_output_bytes)
        try:
            proc.wait(timeout=policy.timeout_seconds)
            timed_out = False
            exit_code: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc, pgid=pgid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL ignored
                pass
            timed_out = True
            # Not the child's own exit status: the harness killed it.
            exit_code = None
        else:
            # The command has exited, but a descendant it left behind can still
            # hold the write end of its pipes. Waiting for EOF first would block
            # until the timeout (a command that exited in 0.1 s reported as timed
            # out), so give the readers a short grace to drain what is already
            # there — then end the process group **unconditionally**. The earlier
            # version only killed the group when a reader was still blocked,
            # which let a same-group descendant that redirected its own output
            # (no pipe held) survive ``run()`` and keep writing into the workspace
            # after the verdict. The command is over; nothing it spawned outlives
            # it unless it left the session (see ``KNOWN_LIMITATIONS.md``).
            deadline = time.monotonic() + 0.5
            for thread in threads:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if sys.platform != "win32":
                _kill_process_tree(proc, pgid=pgid)
        drain_deadline = time.monotonic() + 5.0
        for thread in threads:
            # After the process (or its whole group) is gone, the pipes reach EOF
            # and the readers finish. The bound is a safety net, not a wait — and
            # one deadline is shared, so two blocked readers cost 5 s, not 10.
            thread.join(timeout=max(0.0, drain_deadline - time.monotonic()))
        out_raw = out_box[0][0]
        err_raw = err_box[0][0]
        # A cap applied while reading is still a cut, even though the retained
        # bytes now fit inside the ceiling.
        capture_truncated = bool(out_box[0][1] or err_box[0][1])
        # A reader that is still blocked after the group was killed means some
        # process escaped the group holding the write end. Its bytes never
        # arrived; saying so is the difference between "the output was short" and
        # "the output is missing" — the earlier version reported the default
        # empty capture as if the command had simply printed nothing.
        capture_lost = False
        if any(thread.is_alive() for thread in threads):
            capture_lost = True
            err_raw += (
                "\n[sandbox] 有进程逃出进程组并持有输出管道，已尽力终止；"
                "该命令的输出可能不完整。".encode()
            )
        if timed_out:
            err_raw += "\n[sandbox] 执行超时，已终止整个进程组。".encode()

    stdout, out_truncated = _truncate(out_raw, policy.max_output_bytes)
    stderr, err_truncated = _truncate(err_raw, policy.max_output_bytes)
    stdout = _scrub(stdout, scrub)
    stderr = _scrub(stderr, scrub)
    # Redact before anything can persist; a leaked token in a test's stdout is
    # exactly the channel this closes.
    stdout, kinds_out = redact(stdout)
    stderr, kinds_err = redact(stderr)
    return ExecutionResult(
        argv=list(argv),
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        seconds=round(time.monotonic() - started, 3),
        timed_out=timed_out,
        # ``capture_lost`` is not truncation in the ordinary sense — the retained
        # bytes are complete as far as they go — but it is "this result is not
        # the whole story", which is what the flag is read as.
        truncated=out_truncated or err_truncated or capture_truncated or capture_lost,
        redacted_kinds=sorted(set(kinds_out) | set(kinds_err)),
    )


def run_within_repo(
    argv: Sequence[str],
    *,
    repo_root: Path | str,
    subdir: str = ".",
    policy: SandboxPolicy | None = None,
    scrub: Sequence[str] = (),
) -> ExecutionResult:
    """Convenience: run inside a repository, with ``PYTHONPATH`` scoped to it."""
    root = Path(repo_root)
    effective = policy or SandboxPolicy()
    pythonpath = str(resolve_within_root(root, subdir))
    extra_env = {"PYTHONPATH": pythonpath} if "PYTHONPATH" in effective.env_allowlist else None
    return run(
        argv,
        cwd=resolve_within_root(root, subdir),
        workspace_root=root,
        policy=policy,
        extra_env=extra_env,
        scrub=scrub,
    )


__all__ = [
    "BLACKHOLE_PROXY",
    "ExecutionResult",
    "RepositoryError",
    "SAFE_ENV_NAMES",
    "SandboxDenied",
    "SandboxPolicy",
    "WORKSPACE_PLACEHOLDER",
    "build_environment",
    "rlimit_as_status",
    "run",
    "run_within_repo",
]
