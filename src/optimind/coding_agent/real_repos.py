"""Pinned third-party repositories for the real-repository benchmark (§1).

**Why fetch at a pinned commit instead of vendoring the tree here.** Three
reasons, and each of them is a thing a report must be able to say out loud:

* the licence stays with its owner — the SPDX id and the source URL are recorded,
  and the code is not copied into a repository under a different licence;
* the pinned commit plus :func:`archive_digest` is checkable by a third party
  with nothing but git: ``git archive --format=tar HEAD | sha256sum`` on that
  commit reproduces the recorded ``sha256``. A "revision" nobody else can
  re-create is a claim, not a provenance record;
* the repository's *own* test suite is the only honest regression check, and it
  can only be run from a checkout of the repository.

**Where the network is used.** :func:`fetch` is the only function in this module
that touches the network, and it is explicit: it clones into a host-local cache
(``~/.cache/optimind/real-repos``, overridable with ``OPTIMIND_REAL_REPO_CACHE``)
and verifies the tree digest before keeping it. :func:`materialise_into` clones
*from that cache*, so every run after the first fetch is offline and
byte-reproducible, and a machine without network can still run a task set that
was fetched once.

**What is recorded, and why each field is needed.** ``commit`` and
``tree_digest`` pin the input; ``license_id``/``license_note`` say under what
terms it may be used; ``test_baseline`` is the measured summary line of the
repository's suite on the *base* commit in this environment — without it,
"the suite still passes" is unverifiable, and a pre-existing failure would be
attributed to the agent. ``test_baseline_failures`` is that same measurement in
the form :func:`optimind.coding_agent.verification.check_regression` consumes,
so a repository whose suite is red for unrelated reasons in this interpreter is
declared rather than silently dropped from the benchmark.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from pydantic import Field

from optimind.coding_agent.types import AgentModel

CACHE_ENV = "OPTIMIND_REAL_REPO_CACHE"
DEFAULT_CACHE_ROOT = Path.home() / ".cache" / "optimind" / "real-repos"
_COMMIT_PATTERN = r"^[0-9a-f]{40}$"
_DIGEST_PATTERN = r"^sha256:[0-9a-f]{64}$"

# The regression argv is a template: ``{python}`` is substituted with the
# interpreter the harness itself runs on, so the suite is executed by the same
# environment the run is measured in. ``-p no:cacheprovider`` keeps the checkout
# clean — a ``.pytest_cache`` written into the cache directory would make the
# cache differ from its recorded digest in a way that is invisible in `git
# status` but very visible in a later diff.
PYTEST_TEMPLATE = ["{python}", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]


class RepoCacheError(Exception):
    """The cache does not hold the pinned revision, or cannot be created."""


class RepoPin(AgentModel):
    """One third-party repository, pinned and measured."""

    key: str = Field(min_length=1)
    url: str = Field(min_length=1)
    commit: str = Field(pattern=_COMMIT_PATTERN)
    version: str = Field(min_length=1)
    license_id: str = Field(min_length=1)
    license_note: str = Field(min_length=1)
    tree_digest: str = Field(pattern=_DIGEST_PATTERN)
    tracked_files: int = Field(gt=0)
    package_root: str = Field(min_length=1)
    test_command: list[str] = Field(min_length=1)
    test_baseline: str = Field(min_length=1)
    test_baseline_failures: int = Field(ge=0)
    # Skips the suite reports on the base commit. A third-party suite skips
    # platform-specific cases routinely, so this is declared rather than read as
    # a silenced test (see verification.check_regression.baseline_skipped).
    test_baseline_skipped: int = Field(ge=0)
    test_seconds: float = Field(gt=0)
    test_env_note: str = Field(min_length=1)
    contamination_note: str = ""

    def describe(self) -> dict:
        """The provenance block a report quotes, one field per claim."""
        return {
            "key": self.key,
            "source_url": self.url,
            "commit": self.commit,
            "version": self.version,
            "license_id": self.license_id,
            "license_note": self.license_note,
            "tree_digest": self.tree_digest,
            "tree_digest_command": "git archive --format=tar HEAD | shasum -a 256",
            "tracked_files": self.tracked_files,
            "package_root": self.package_root,
            "test_command": list(self.test_command),
            "test_baseline": self.test_baseline,
            "test_baseline_failures": self.test_baseline_failures,
            "test_baseline_skipped": self.test_baseline_skipped,
            "test_seconds": self.test_seconds,
            "test_env_note": self.test_env_note,
            "contamination_note": self.contamination_note,
        }


CLICK = RepoPin(
    key="click",
    url="https://github.com/pallets/click",
    commit="cf19179e8e2fd54c601378cec9e0d21bb12b6fb1",
    version="8.5.1",
    license_id="BSD-3-Clause",
    license_note="BSD-3-Clause（仓库 LICENSE.txt；仅在缓存中按固定 commit 检出，未复制进本仓库）",
    tree_digest="sha256:1b1ae4f09df1440550d7dc974fcab364442599925e82af231e7f39621d2cb568",
    tracked_files=179,
    package_root="src/click",
    test_command=list(PYTEST_TEMPLATE),
    test_baseline="2433 passed, 25 skipped, 31000 deselected, 1 xfailed in 5.94s",
    test_baseline_failures=0,
    test_baseline_skipped=25,
    test_seconds=5.94,
    test_env_note=(
        "本机 .venv：Python 3.12.4（Anaconda 打包）+ pytest 9.1.1。测量条件与 harness 沙箱一致："
        "PYTHONPATH 以仓库 src/ 开头（见 verification._pythonpath_for），"
        "于是测的是固定 commit 的源码而不是 .venv 里已安装的 click 8.5.0——"
        "不加 src/ 时两者版本不同会让 37 项自带用例失败（enum/Sentinel 与 pickle 交互、"
        "help 文本断言、3 项时序相关用例），那测的是环境里另一份 click，不是本仓库的基线。"
    ),
    contamination_note="",
)

ITSDANGEROUS = RepoPin(
    key="itsdangerous",
    url="https://github.com/pallets/itsdangerous",
    commit="096c8d42545d3b68ea21a4f890fb2b2d8979c0bd",
    version="2.2.0",
    license_id="BSD-3-Clause",
    license_note="BSD-3-Clause（仓库 LICENSE.txt；仅在缓存中按固定 commit 检出，未复制进本仓库）",
    tree_digest="sha256:e894ebed28ba8a612f01c2daf5a4d524494c61d19f4448a5518322b7e137dc5a",
    tracked_files=60,
    package_root="src/itsdangerous",
    test_command=list(PYTEST_TEMPLATE),
    test_baseline="297 passed in 0.53s",
    test_baseline_failures=0,
    test_baseline_skipped=0,
    test_seconds=0.53,
    test_env_note=(
        "本机 .venv：Python 3.12.4 + pytest 9.1.1 + freezegun 1.5.5（测试依赖；仓库 "
        "requirements/tests.txt 固定为 8.1.1/1.4.0，本机装的是较新版本）"
    ),
    contamination_note="",
)

BOLTONS = RepoPin(
    key="boltons",
    url="https://github.com/mahmoud/boltons",
    commit="4332b35a278d694f30c99881faa61cde695c7a96",
    version="26.2.0",
    license_id="BSD-3-Clause",
    license_note=(
        "仓库根目录 LICENSE 为 BSD-3-Clause 风格文本（GitHub 的 licence 自动识别给出 "
        "NOASSERTION，未识别；以仓库内 LICENSE 原文为准）；仅在缓存中按固定 commit 检出，"
        "未复制进本仓库"
    ),
    tree_digest="sha256:17b2cc249ef862d31421a5b8051cbea5098edd685f85438a509c833fb38fbb58",
    tracked_files=112,
    package_root="boltons",
    test_command=list(PYTEST_TEMPLATE),
    test_baseline="519 passed in 1.76s",
    test_baseline_failures=0,
    test_baseline_skipped=0,
    test_seconds=1.76,
    test_env_note="本机 .venv：Python 3.12.4 + pytest 9.1.1（仓库测试仅依赖 stdlib 与 pytest）",
    contamination_note="",
)

REGISTRY: dict[str, RepoPin] = {pin.key: pin for pin in (CLICK, ITSDANGEROUS, BOLTONS)}


def pin_for(key: str) -> RepoPin:
    try:
        return REGISTRY[key]
    except KeyError:
        known = ", ".join(sorted(REGISTRY))
        raise ValueError(f"未知仓库 key：{key!r}。已登记：{known}") from None


# --- git plumbing -------------------------------------------------------------


def _run(argv: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run git with an argv list, never a shell, and never an interactive prompt.

    ``GIT_TERMINAL_PROMPT=0`` plus an empty credential helper: a clone that
    decides to ask for a username would otherwise hang the whole run waiting on
    a terminal that does not exist.
    """
    environment = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "true",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    completed = subprocess.run(  # noqa: S603 - argv list, no shell
        argv,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        env=environment,
        check=False,
    )
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", "replace").strip()[:300]
        raise RepoCacheError(f"git 命令失败：{argv} -> {stderr}")
    return completed


def _checkout(repo: Path, commit: str) -> None:
    """Detached checkout of an exact commit; no advice line about the detached HEAD."""
    _run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "advice.detachedHead=false",
            "checkout",
            "--quiet",
            commit,
        ]
    )


def cache_root() -> Path:
    override = os.environ.get(CACHE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_CACHE_ROOT


def repo_dir(pin: RepoPin, cache: Path | None = None) -> Path:
    return (cache if cache is not None else cache_root()) / pin.key


def head_commit(repo: Path) -> str:
    completed = _run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    return completed.stdout.decode("utf-8").strip()


def archive_digest(repo: Path) -> str:
    """``sha256`` of ``git archive --format=tar HEAD`` — recomputable by anyone."""
    completed = _run(["git", "-C", str(repo), "archive", "--format=tar", "HEAD"])
    return "sha256:" + hashlib.sha256(completed.stdout).hexdigest()


def tracked_files(repo: Path) -> int:
    completed = _run(["git", "-C", str(repo), "ls-files"])
    return len([line for line in completed.stdout.decode("utf-8").splitlines() if line.strip()])


class CacheState(AgentModel):
    """What the cache actually holds, and whether it is the pinned revision."""

    key: str
    path: str
    present: bool
    head: str = ""
    tree_digest: str = ""
    tracked_files: int = 0
    problems: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.present and not self.problems


def inspect(pin: RepoPin, *, cache: Path | None = None) -> CacheState:
    """Verify a cached checkout against every recorded claim about it."""
    path = repo_dir(pin, cache)
    if not path.is_dir():
        return CacheState(
            key=pin.key, path=str(path), present=False, problems=["未检出（缓存中不存在）"]
        )
    problems: list[str] = []
    try:
        head = head_commit(path)
        digest = archive_digest(path)
        count = tracked_files(path)
    except RepoCacheError as error:
        return CacheState(key=pin.key, path=str(path), present=True, problems=[str(error)])
    if head != pin.commit:
        problems.append(f"HEAD 不是固定 commit：{head} != {pin.commit}")
    if digest != pin.tree_digest:
        problems.append(f"树摘要不一致：{digest} != {pin.tree_digest}")
    if count != pin.tracked_files:
        problems.append(f"跟踪文件数不一致：{count} != {pin.tracked_files}")
    return CacheState(
        key=pin.key,
        path=str(path),
        present=True,
        head=head,
        tree_digest=digest,
        tracked_files=count,
        problems=problems,
    )


def fetch(pin: RepoPin, *, cache: Path | None = None, force: bool = False) -> CacheState:
    """Clone the pinned commit into the cache. **The only networked function here.**

    A cached checkout that already verifies is left alone, so a run set never
    re-fetches. A mismatch is an error rather than a silent re-clone: if the
    cache disagrees with the recorded digest, one of the two claims is wrong and
    re-cloning over the top would erase the evidence of which.
    """
    target = repo_dir(pin, cache)
    if target.is_dir() and not force:
        state = inspect(pin, cache=cache)
        if state.ok:
            return state
        raise RepoCacheError(f"缓存中的 {pin.key} 与固定 commit 不符：{state.problems}")
    staging = target.with_name(target.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _run(
            [
                "git",
                "-c",
                "credential.helper=",
                "clone",
                "--quiet",
                "--no-tags",
                pin.url,
                str(staging),
            ]
        )
        _checkout(staging, pin.commit)
        digest = archive_digest(staging)
        if digest != pin.tree_digest:
            raise RepoCacheError(
                f"{pin.key} 检出后的树摘要不一致：{digest} != {pin.tree_digest}"
                "（记录与实际不一致，拒绝写入缓存）"
            )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    staging.rename(target)
    return inspect(pin, cache=cache)


def materialise_into(pin: RepoPin, dest: Path, *, cache: Path | None = None) -> tuple[Path, str]:
    """Clone the cached pinned revision into ``dest``; return ``(path, commit)``.

    Offline by construction: the clone source is the local cache, and the
    recorded ``origin`` URL is restored afterwards so a checkout left behind on
    disk still says where it came from. The commit in the clone *is* the pinned
    commit — no new commit is created, unlike the self-authored tasks, because
    here the base revision is an upstream one that already exists and can be
    re-obtained.
    """
    state = inspect(pin, cache=cache)
    if not state.ok:
        raise RepoCacheError(
            f"{pin.key} 的固定 commit 不在缓存中（{state.path}）：{state.problems}；"
            f"请先联网执行 ``python -m optimind.coding_agent.real_repos fetch --repo {pin.key}``"
        )
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["git", "clone", "--quiet", "--no-tags", state.path, str(dest)])
    _checkout(dest, pin.commit)
    _run(["git", "-C", str(dest), "remote", "set-url", "origin", pin.url])
    head = head_commit(dest)
    if head != pin.commit:
        raise RepoCacheError(f"{pin.key} 物化后的 HEAD 不是固定 commit：{head} != {pin.commit}")
    return dest, head


def manifest(keys: list[str] | None = None) -> list[dict]:
    """The provenance block of every registered repository, in a stable order."""
    chosen = sorted(REGISTRY) if not keys else list(keys)
    blocks = []
    for key in chosen:
        pin = pin_for(key)
        blocks.append({**pin.describe(), "cache": inspect(pin).model_dump()})
    return blocks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m optimind.coding_agent.real_repos",
        description="固定 commit 的第三方仓库缓存：检查 / 抓取 / 物化 / 列出溯源信息",
    )
    parser.add_argument(
        "action",
        choices=["inspect", "fetch", "materialise", "manifest"],
        help=(
            "inspect 只读检查缓存；fetch 联网抓取；materialise 从缓存克隆到指定目录；"
            "manifest 输出溯源清单"
        ),
    )
    parser.add_argument(
        "--repo", action="append", default=[], help="仓库 key（可重复；缺省为全部）"
    )
    parser.add_argument(
        "--cache",
        default="",
        help=f"缓存根目录（缺省 ${CACHE_ENV} 或 {DEFAULT_CACHE_ROOT}）",
    )
    parser.add_argument("--dest", default="", help="materialise 的输出目录")
    parser.add_argument("--force", action="store_true", help="fetch 时强制重新克隆")
    args = parser.parse_args(argv)
    cache = Path(args.cache).expanduser() if args.cache else None
    keys = args.repo or sorted(REGISTRY)
    if args.action == "manifest":
        print(json.dumps(manifest(keys), ensure_ascii=False, indent=2))
        return 0
    exit_code = 0
    for key in keys:
        pin = pin_for(key)
        if args.action == "inspect":
            state = inspect(pin, cache=cache)
            print(f"{key}: {state.model_dump_json()}")
            exit_code = exit_code or (0 if state.ok else 1)
        elif args.action == "fetch":
            state = fetch(pin, cache=cache, force=args.force)
            print(f"{key}: {state.model_dump_json()}")
        else:
            if not args.dest:
                parser.error("materialise 需要 --dest")
            path, head = materialise_into(pin, Path(args.dest) / key, cache=cache)
            print(f"{key}: {path} @ {head}")
    return exit_code


__all__ = [
    "BOLTONS",
    "CACHE_ENV",
    "CLICK",
    "DEFAULT_CACHE_ROOT",
    "ITSDANGEROUS",
    "PYTEST_TEMPLATE",
    "REGISTRY",
    "CacheState",
    "RepoCacheError",
    "RepoPin",
    "archive_digest",
    "cache_root",
    "fetch",
    "head_commit",
    "inspect",
    "main",
    "manifest",
    "materialise_into",
    "pin_for",
    "repo_dir",
    "tracked_files",
]


if __name__ == "__main__":
    sys.exit(main())
