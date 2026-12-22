"""Patch execution inside a disposable workspace.

The original checkout is **never written to**. Every edit lands in a fresh copy
of the repository under a temporary directory, and that copy is what gets tested,
diffed and, on failure, thrown away. Two consequences worth being explicit about:

* *Rollback* is cheap and total, because nothing outside the copy was touched —
  it restores the copy from the original, it does not try to undo a patch by
  applying its inverse (which fails exactly when the patch was wrong).
* An edit is **find/replace over exact text**, not a unified diff. Model-written
  diffs are notoriously off by a line of context, and a diff that fails to apply
  gives no way to tell "wrong hunk" from "wrong file". Search/replace fails with
  an unambiguous reason — text not found, or found twice — which the controller
  can act on. Ambiguity is refused rather than resolved by "replace the first
  one", which would silently edit the wrong function.

Boundaries, in order of hardness:

1. **The repository root** — enforced by ``resolve_within_root`` (symlinks
   resolved before the check). Absolute paths and ``..`` never get through.
2. **The declared scope** — if the task named paths, an edit outside them is
   refused and recorded as ``refused_out_of_scope``. This is the signal the
   ``SCOPE_VIOLATION`` verdict is built from.
3. **Nothing else** — no merge, no commit, no push, no branch creation. The
   workspace has no git metadata at all unless asked for.

The first boundary is a boundary on **this module's own writes**. Executed
repository code is not subject to it: the sandbox runs children as the same
user, with no filesystem jail, so a test that writes ``../..`` by absolute path
reads and writes the original checkout. "The original is never written to" means
the harness never writes to it; it does not mean the sandboxed code cannot.
That gap is recorded in ``KNOWN_LIMITATIONS.md``.
"""

import difflib
import hashlib
import os
import shutil
import tempfile
from collections.abc import Iterable, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field

from optimind.agent.output_contract import (
    DEFAULT_MAX_ATTEMPTS,
    ProviderMetrics,
    generate_validated,
)
from optimind.coding_agent.repository import (
    MAX_FILE_BYTES,
    SKIP_DIR_PREFIXES,
    SKIP_DIRS,
    SKIP_FILE_SUFFIXES,
    RepositoryError,
    resolve_within_root,
)
from optimind.coding_agent.types import AgentModel, Budget, VerificationOutcome
from optimind.schema import StrictModel


def _inside_root(root: Path, path: Path) -> bool:
    """True when ``path`` (with symlinks resolved now) is ``root`` or below it."""
    try:
        Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(root)))
    except (OSError, ValueError):
        return False
    return True


MAX_COPY_FILES = 20_000
MAX_COPY_BYTES = 512 * 1024 * 1024


class WorkspaceError(Exception):
    """The workspace could not be created or is no longer usable."""


class EditStatus(StrEnum):
    APPLIED = "applied"
    REFUSED_PATH = "refused_path"  # escaped the repository root
    REFUSED_OUT_OF_SCOPE = "refused_out_of_scope"
    REFUSED_EXISTS = "refused_exists"  # "create" named a file that is already there
    NOT_FOUND = "not_found"  # find text is not in the file
    AMBIGUOUS = "ambiguous"  # find text occurs more than once
    REFUSED_NOOP = "refused_noop"  # find == replace


class EditProposal(StrictModel):
    """One model-proposed find/replace. Model-facing, so strict."""

    path: str
    find: str
    replace: str
    reason: str


class ModelPatch(StrictModel):
    summary: str
    edits: list[EditProposal] = Field(min_length=1)


class EditResult(AgentModel):
    path: str
    status: EditStatus
    detail: str = ""
    occurrences: int = 0
    reason: str = ""

    @property
    def applied(self) -> bool:
        return self.status is EditStatus.APPLIED


# How an edit outcome reaches the controller. Two buckets, because the next action
# differs: not finding the text means the *context* was insufficient (retrieve
# more), while being refused means the *intent* was wrong (re-instruct, or stop).
EDIT_OUTCOME: dict[EditStatus, VerificationOutcome] = {
    EditStatus.APPLIED: VerificationOutcome.EDIT_APPLIED,
    EditStatus.NOT_FOUND: VerificationOutcome.EDIT_FAILED,
    EditStatus.AMBIGUOUS: VerificationOutcome.EDIT_FAILED,
    EditStatus.REFUSED_PATH: VerificationOutcome.EDIT_REFUSED,
    EditStatus.REFUSED_OUT_OF_SCOPE: VerificationOutcome.EDIT_REFUSED,
    EditStatus.REFUSED_EXISTS: VerificationOutcome.EDIT_REFUSED,
    EditStatus.REFUSED_NOOP: VerificationOutcome.EDIT_REFUSED,
}


def outcome_for(results: Iterable[EditResult]) -> VerificationOutcome:
    """The worst outcome across a patch's edits.

    Worst, not last or majority: a patch is only as usable as its most serious
    refusal. One edit escaping the repository is a refusal even if nine others
    applied cleanly.
    """
    order = [
        VerificationOutcome.EDIT_REFUSED,
        VerificationOutcome.EDIT_FAILED,
        VerificationOutcome.EDIT_APPLIED,
    ]
    seen = [EDIT_OUTCOME[result.status] for result in results]
    for outcome in order:
        if outcome in seen:
            return outcome
    return VerificationOutcome.EDIT_FAILED


def _should_skip_dir(name: str, *, include_git: bool) -> bool:
    if include_git and name == ".git":
        return False
    return name in SKIP_DIRS or name.startswith(SKIP_DIR_PREFIXES)


def _copy_tree(
    source: Path,
    destination: Path,
    *,
    include_git: bool,
    max_files: int,
    max_bytes: int,
) -> tuple[int, int, list[str]]:
    """Copy regular text files only; symlinks are skipped, never followed.

    Skipping symlinks is deliberate: a link inside the repository that points at
    ``$HOME`` would otherwise copy an arbitrary amount of the user's data into a
    directory the agent can edit. Files past the size ceiling are skipped too and
    *listed* in the return value — a workspace that is not a faithful copy has to
    say so, not look complete until a test mysteriously fails.

    The size ceiling is for *context* (nobody reads a 600 KB table into a prompt),
    never for integrity: an independent audit showed that a patch which padded a
    protected test file past it became invisible to ``changed_paths`` while pytest
    still collected and ran it. So the ceiling lives here alone — ``changed_paths``
    compares every file regardless of size, ``write_text`` refuses to create one
    past it, and ``verify`` reports a copy that is missing files as such instead
    of blaming the patch for the resulting collection error.
    """
    files = 0
    total = 0
    skipped_large: list[str] = []
    for current, dirnames, filenames in source.walk():
        dirnames[:] = sorted(
            name for name in dirnames if not _should_skip_dir(name, include_git=include_git)
        )
        relative_dir = current.relative_to(source)
        (destination / relative_dir).mkdir(parents=True, exist_ok=True)
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() in SKIP_FILE_SUFFIXES:
                continue
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                skipped_large.append(path.relative_to(source).as_posix())
                continue
            files += 1
            total += size
            if files > max_files or total > max_bytes:
                raise WorkspaceError(
                    f"工作区副本超出上限（files={files}, bytes={total}）；拒绝在过大仓库上运行。"
                )
            shutil.copyfile(path, destination / relative_dir / name)
    return files, total, skipped_large


class Workspace:
    """A disposable copy of a repository. The original is opened read-only."""

    def __init__(
        self,
        original_root: Path | str,
        *,
        include_git: bool = False,
        prefix: str = "optimind-workspace-",
        max_files: int = MAX_COPY_FILES,
        max_bytes: int = MAX_COPY_BYTES,
    ) -> None:
        self.original_root = Path(original_root).resolve()
        if not self.original_root.is_dir():
            raise WorkspaceError(f"仓库根目录不存在：{original_root}")
        self._temp = tempfile.mkdtemp(prefix=prefix)
        self.root = Path(self._temp).resolve()
        self.include_git = include_git
        try:
            self.copied_files, self.copied_bytes, self.skipped_large = _copy_tree(
                self.original_root,
                self.root,
                include_git=include_git,
                max_files=max_files,
                max_bytes=max_bytes,
            )
        except Exception:
            shutil.rmtree(self._temp, ignore_errors=True)
            raise

    def snapshot(self) -> dict:
        """What this workspace actually is — including what it left out."""
        return {
            "original_root": str(self.original_root),
            "workspace_root": str(self.root),
            "copied_files": self.copied_files,
            "copied_bytes": self.copied_bytes,
            "skipped_large": sorted(self.skipped_large),
            "include_git": self.include_git,
        }

    # --- context manager --------------------------------------------------

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, *_: object) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        """Delete the copy. Safe to call twice."""
        if self.root.exists():
            shutil.rmtree(self._temp, ignore_errors=True)

    # --- confined file access ---------------------------------------------

    def resolve(self, relative: str) -> Path:
        return resolve_within_root(self.root, relative)

    def read_text(self, relative: str) -> str:
        target = self.resolve(relative)
        if not target.is_file():
            raise WorkspaceError(f"不是文件：{relative}")
        if target.stat().st_size > MAX_FILE_BYTES:
            raise WorkspaceError(f"文件超过上限：{relative}")
        return target.read_text(encoding="utf-8", errors="replace")

    def _open_dir_chain(self, parts: Sequence[str], *, create: bool) -> int:
        """Open (and optionally create) a directory below the workspace root.

        Every component is opened relative to the *previous component's* file
        descriptor with ``O_DIRECTORY|O_NOFOLLOW``, starting from the workspace
        root itself. Nothing is resolved through a path string, so a component
        swapped for a symlink — even an intermediate one — cannot be followed:
        the kernel resolves each step against the inode the harness already holds.
        The earlier version checked containment and then opened one absolute path,
        which an audit turned into a real (if low-rate) escape by racing an
        intermediate directory name.

        Caller owns the returned fd.
        """
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.root), flags)
        except OSError as error:
            raise WorkspaceError(f"工作区根目录不可安全打开：{error}") from error
        try:
            for part in parts:
                if part in ("", "."):
                    continue
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise WorkspaceError(f"父目录不存在：{part}") from None
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        # Lost the race, or another writer made it first. The
                        # reopen below decides — with the same no-follow rule,
                        # so a name flipped to a symlink in that gap is refused.
                        pass
                    child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError as error:
            os.close(fd)
            raise WorkspaceError(f"拒绝写入：路径分量不可安全打开（{error}）") from error
        except BaseException:
            os.close(fd)
            raise
        return fd

    def write_text(self, relative: str, text: str) -> None:
        """Write atomically through a component-by-component fd chain.

        ``resolve`` then ``open`` is a TOCTOU hole, and an independent audit
        exploited it end to end: a process running **inside** the workspace (a
        test the agent itself triggered) flips the target to a symlink between
        the containment check and the write, and the kernel follows the link out
        of the workspace. So the write is not done through a path at all:

        * every path component is opened with ``O_DIRECTORY|O_NOFOLLOW`` from
          the fd of its parent (see ``_open_dir_chain``), so neither the final
          name nor an *intermediate* one can be swapped for a link;
        * the temp file is created with ``O_CREAT|O_EXCL|O_NOFOLLOW``;
        * the final step is a rename *within* that fd, which replaces the link
          instead of following it.

        The size ceiling is enforced here as well as in ``_copy_tree``: padding a
        file past it used to make it invisible to ``changed_paths`` while pytest
        still ran it, which is a tamper check a patch could opt out of by writing
        more bytes. A write that would create or grow a file past the ceiling is
        refused, so no file the harness cannot see can exist in the workspace.
        """
        payload = text.encode("utf-8")
        if len(payload) > MAX_FILE_BYTES:
            raise WorkspaceError(
                f"拒绝写入：内容 {len(payload)} 字节超过单文件上限 "
                f"{MAX_FILE_BYTES} 字节（{relative}）"
            )
        target = self.resolve(relative)
        if target.is_symlink():
            raise WorkspaceError(f"拒绝写入符号链接：{relative}")
        parts = [part for part in relative.replace("\\", "/").split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            raise WorkspaceError(f"拒绝写入：路径不可用（{relative}）")
        dir_fd = self._open_dir_chain(parts[:-1], create=True)
        temp_name = f".optimind-write-{os.getpid()}-{hash(text) & 0xFFFFFF}.tmp"
        try:
            handle_fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o644,
                dir_fd=dir_fd,
            )
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.rename(temp_name, parts[-1], src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError as error:
            raise WorkspaceError(f"写入失败：{relative}（{error}）") from error
        finally:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
            os.close(dir_fd)

    def path_exists(self, relative: str) -> bool:
        try:
            return self.resolve(relative).exists()
        except RepositoryError:
            return False

    def files(self) -> list[str]:
        """Every regular file in the copy — the set ``changed_paths`` compares.

        Public because the verifier needs to ask a question ``changed_paths``
        cannot answer: whether the workspace *as it stands* contains a module
        that shadows one of the harness's own dependencies (``pluggy`` and
        friends). A file that was present at the base commit is not "changed",
        so only an unmodified listing sees it.
        """
        return _files_under(self.root)

    # --- comparison against the original ---------------------------------

    def changed_paths(self) -> list[str]:
        """Paths that differ from the original — added, modified or deleted.

        Content-hashed rather than tracked at write time: an edit that a *test*
        made (a fixture regenerating a file, say) is a real change to the run and
        has to appear in the diff and the scope check.

        Three things this deliberately does *not* skip, each of them an audited
        hole in an earlier version:

        * **Size.** ``_files_under`` lists files regardless of size, so a 600 KB
          rewrite of a protected test is a change like any other. The copy's size
          ceiling is accounted for separately, by ``skipped_large`` — a file the
          copy left behind is not a file the run deleted.
        * **Symlinks.** They are never copied, but one *created during the run*
          (a fixture can make one) used to be invisible to both the diff and the
          post-execution tamper re-check. A link that has no counterpart in the
          original is now a changed path.
        * **Passive reads.** Everything here is re-hashed on every call, so a
          write made by a test between two calls is caught by the second.
        """
        changed: set[str] = set()
        skipped = set(self.skipped_large)
        for relative in _files_under(self.root):
            original = self.original_root / relative
            if not original.is_file() or _digest(original) != _digest(self.root / relative):
                changed.add(relative)
        for relative in _files_under(self.original_root):
            if not (self.root / relative).exists() and relative not in skipped:
                changed.add(relative)
        for relative in _symlinks_under(self.root):
            if not (self.original_root / relative).is_symlink():
                changed.add(relative)
        for relative in _binary_like_files_under(self.root):
            # Files the copy never takes (archives, images, databases) are not
            # context, but they are still *writable*: without this, a run could
            # plant ``tests/payload.zip`` or drop a ``.png`` anywhere, and the
            # diff, the scope check and the tamper check would all see nothing.
            original = self.original_root / relative
            if not original.is_file() or _digest(original) != _digest(self.root / relative):
                changed.add(relative)
        return sorted(changed)

    def unified_diff(self) -> str:
        """Unified diff of the workspace against the original (for evidence)."""
        pieces: list[str] = []
        for relative in self.changed_paths():
            before = _read_safe(self.original_root / relative)
            after = _read_safe(self.root / relative)
            pieces.append(
                "".join(
                    difflib.unified_diff(
                        before.splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=f"a/{relative}",
                        tofile=f"b/{relative}",
                        n=2,
                    )
                )
            )
        return "\n".join(piece for piece in pieces if piece)

    def rollback(self) -> list[str]:
        """Restore the copy to match the original exactly; returns the reverted paths.

        Done by re-copying from the original rather than by reversing the patch:
        an inverse patch fails precisely when the patch was wrong, which is when
        rollback matters most.
        """
        reverted = self.changed_paths()
        for relative in reverted:
            source = self.original_root / relative
            target = self.root / relative
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    # Replacing the link, not writing through it: the copy
                    # refuses to follow links out of the workspace, and rollback
                    # is no exception.
                    target.unlink()
                shutil.copyfile(source, target)
            elif target.is_symlink() or target.exists():
                target.unlink()
        return reverted


def _files_under(root: Path) -> list[str]:
    """Relative posix paths of the regular files under ``root``, at any size.

    Directory and suffix skips match :func:`_copy_tree` exactly, so the two
    listings agree on what counts as a file at all. **Size is not skipped here**
    even though the copy skips it: a file the copy deliberately left behind (a
    stale test suite's 700 KB fixture) must not look like a file the run *deleted*,
    and a file *larger* than the ceiling that the run created must not look like
    nothing at all. ``changed_paths`` reconciles the two by consulting
    ``skipped_large``, which is the copy's own record of what it left behind.
    """
    found: list[str] = []
    for current, dirnames, filenames in root.walk():
        dirnames[:] = sorted(
            name for name in dirnames if not _should_skip_dir(name, include_git=False)
        )
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() in SKIP_FILE_SUFFIXES:
                continue
            found.append(path.relative_to(root).as_posix())
    return found


def _binary_like_files_under(root: Path) -> list[str]:
    """Regular files whose suffix :func:`_copy_tree` skips, at any size.

    The copy excludes them (they are data, not context), so their *absence* from
    the copy is normal — but their *presence* in the workspace is evidence that
    the run wrote something, and that evidence was previously dropped three
    times over: ``_files_under`` skipped the suffix, so neither the diff nor the
    scope nor the tamper check could see it.
    """
    found: list[str] = []
    for current, dirnames, filenames in root.walk():
        dirnames[:] = sorted(
            name for name in dirnames if not _should_skip_dir(name, include_git=False)
        )
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() in SKIP_FILE_SUFFIXES:
                found.append(path.relative_to(root).as_posix())
    return found


def _symlinks_under(root: Path) -> list[str]:
    """Relative posix paths of symlinks under ``root``, directory walks included.

    Symlinks are never copied, so anything this returns that has no counterpart
    in the original was created *by the run* — by a fixture, by patched code, or
    by a test the agent triggered. It used to be invisible: the file listing
    skipped links, and the post-execution tamper re-check read that listing.
    """
    found: list[str] = []
    for current, dirnames, filenames in root.walk():
        dirnames[:] = sorted(
            name for name in dirnames if not _should_skip_dir(name, include_git=False)
        )
        for name in sorted([*dirnames, *filenames]):
            path = current / name
            if path.is_symlink():
                found.append(path.relative_to(root).as_posix())
    return found


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def apply_edit(
    workspace: Workspace,
    proposal: EditProposal,
    *,
    scope: Iterable[str] | None = None,
) -> EditResult:
    """Apply one find/replace to the workspace, refusing anything unsafe or ambiguous.

    ``scope=None`` means the task declared no scope; the repository root is still
    the hard boundary. A non-empty scope adds the ``refused_out_of_scope`` check
    that the verifier later reports as a scope violation.
    """
    # Only a leading ``./`` is stripped. ``str.lstrip("./")`` would also eat the
    # dots of ``../`` and turn a traversal into a plausible-looking path.
    relative = proposal.path.strip()
    if relative.startswith("./"):
        relative = relative[2:]

    def refused(detail: str) -> EditResult:
        """Every path-shaped failure leaves as a refusal, never as a crash.

        A malformed path (an embedded NUL, an empty name, a directory where a
        file was expected) used to escape ``apply_edit`` as ``ValueError`` /
        ``IsADirectoryError``; a refusal is both the honest outcome and the one
        the controller knows how to act on.
        """
        return EditResult(
            path=proposal.path,
            status=EditStatus.REFUSED_PATH,
            detail=detail,
            reason=proposal.reason,
        )

    try:
        target = workspace.resolve(relative)
    except (RepositoryError, ValueError, OSError):
        return refused("路径越出工作区根目录，或路径本身不可解析")
    if proposal.find == proposal.replace:
        return EditResult(
            path=relative,
            status=EditStatus.REFUSED_NOOP,
            detail="find 与 replace 完全相同",
            reason=proposal.reason,
        )
    if scope:
        allowed = [entry.strip() for entry in scope if entry.strip()]
        if allowed and not any(
            relative == entry or relative.startswith(entry.rstrip("/") + "/") for entry in allowed
        ):
            return EditResult(
                path=relative,
                status=EditStatus.REFUSED_OUT_OF_SCOPE,
                detail=f"不在任务声明的改动范围内：{allowed}",
                reason=proposal.reason,
            )

    exists = target.is_file()
    if proposal.find == "":
        # Empty find is the "new file" form. It must not overwrite anything.
        if exists:
            return EditResult(
                path=relative,
                status=EditStatus.REFUSED_EXISTS,
                detail="文件已存在：新建必须用非空 find 定位",
                reason=proposal.reason,
            )
        try:
            workspace.write_text(relative, proposal.replace)
        except (WorkspaceError, RepositoryError, ValueError, OSError) as error:
            return refused(f"新建文件被拒绝：{error}")
        return EditResult(
            path=relative, status=EditStatus.APPLIED, detail="新建文件", reason=proposal.reason
        )
    if not exists:
        return EditResult(
            path=relative,
            status=EditStatus.NOT_FOUND,
            detail="目标文件不存在",
            reason=proposal.reason,
        )
    try:
        text = workspace.read_text(relative)
    except (WorkspaceError, RepositoryError, ValueError, OSError) as error:
        return refused(f"目标文件无法安全读取：{error}")
    occurrences = text.count(proposal.find)
    if occurrences == 0:
        return EditResult(
            path=relative,
            status=EditStatus.NOT_FOUND,
            detail="find 文本未在文件中出现",
            reason=proposal.reason,
        )
    if occurrences > 1:
        return EditResult(
            path=relative,
            status=EditStatus.AMBIGUOUS,
            detail=f"find 文本出现 {occurrences} 次，无法确定改哪一处",
            occurrences=occurrences,
            reason=proposal.reason,
        )
    try:
        workspace.write_text(relative, text.replace(proposal.find, proposal.replace, 1))
    except (WorkspaceError, RepositoryError, ValueError, OSError) as error:
        return refused(f"写入被拒绝：{error}")
    return EditResult(
        path=relative,
        status=EditStatus.APPLIED,
        occurrences=occurrences,
        reason=proposal.reason,
    )


def apply_patch(
    workspace: Workspace,
    patch: ModelPatch,
    *,
    scope: Iterable[str] | None = None,
) -> list[EditResult]:
    """Apply edits in order; each is independent and its outcome is reported.

    A refused edit does not stop the rest: the caller needs the full list to
    decide whether the patch is usable, and stopping at the first refusal would
    hide whether later edits were also out of bounds.
    """
    results: list[EditResult] = []
    for proposal in patch.edits:
        results.append(apply_edit(workspace, proposal, scope=scope))
    return results


# --- patch generation (model-facing) -----------------------------------------

PATCH_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "这次改动做了什么"},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "仓库相对路径"},
                    "find": {
                        "type": "string",
                        "description": "被替换的原文，须与文件逐字一致且只出现一次；新建文件留空",
                    },
                    "replace": {"type": "string", "description": "替换后的文本"},
                    "reason": {"type": "string", "description": "这处改动的理由"},
                },
                "required": ["path", "find", "replace", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "edits"],
    "additionalProperties": False,
}

PATCH_SYSTEM_PROMPT = (
    "你是仓库级开发智能体的补丁生成器。只依据给定的代码片段作答，不要臆造未提供的代码。"
    "每条 edit 的 find 必须是目标文件中**逐字**存在的片段，并且在该文件中只出现一次；"
    "需要新建文件时把 find 留空字符串。"
    "只改动完成任务所必需的代码，不要顺手重构、不要改测试、不要改依赖锁定文件。"
)


def build_patch_messages(
    *,
    requirement: str,
    scope: Iterable[str],
    chunks: Iterable[Any],
    feedback: Iterable[str] = (),
    level: str = "L1",
) -> list[dict]:
    """The patch prompt. Failure feedback is verbatim, never summarised by the model."""
    scope_list = [entry for entry in scope if entry]
    context = "\n\n".join(
        f"### {chunk.path}:{chunk.start_line}-{chunk.end_line}\n{chunk.text}" for chunk in chunks
    )
    parts = [
        f"需求：{requirement}",
        f"允许改动的路径范围：{', '.join(scope_list) or '（未声明；仍不得越出仓库根目录）'}",
        f"当前推理等级：{level}",
        f"相关代码片段：\n{context or '（无检索结果）'}",
    ]
    if feedback:
        parts.append(
            "上一轮验证反馈（请针对这些具体失败修复，不要重复同样的改法）：\n"
            + "\n".join(f"- {item}" for item in feedback)
        )
    return [
        {"role": "system", "content": PATCH_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def request_patch(
    provider: Any,
    messages: list[dict],
    *,
    budget: Budget,
    metrics: ProviderMetrics | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> tuple[ModelPatch, int]:
    """Ask for a patch under the strict local contract; returns the patch and call count."""
    metrics = metrics if metrics is not None else ProviderMetrics()
    budget.require_model_budget()
    before = metrics.snapshot()
    try:
        patch, response = generate_validated(
            provider,
            messages,
            ModelPatch,
            schema=PATCH_SCHEMA,
            max_attempts=max_attempts,
            metrics=metrics,
        )
    finally:
        # Charged even when the contract failed; see ``parse_requirement``.
        budget.absorb_calls(metrics, before)
    return patch, response.model_calls


__all__ = [
    "EDIT_OUTCOME",
    "MAX_COPY_BYTES",
    "MAX_COPY_FILES",
    "PATCH_SCHEMA",
    "PATCH_SYSTEM_PROMPT",
    "EditProposal",
    "EditResult",
    "EditStatus",
    "ModelPatch",
    "Workspace",
    "WorkspaceError",
    "apply_edit",
    "apply_patch",
    "build_patch_messages",
    "outcome_for",
    "request_patch",
]
