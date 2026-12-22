"""Repository understanding: bounded scan, symbol search, git state, context choice.

Two rules shape this module:

* **Every path is confined to the repository root.** Reads are resolved through
  :func:`resolve_within_root`, which refuses anything that escapes — including
  symlinks pointing outward, which ``Path.resolve()`` would otherwise follow.
  A "read the repo" capability that can read ``~/.ssh`` is not a read capability,
  it is a leak.
* **Context is chosen under a declared budget, not "as much as fits".**
  Retrieval is scored deterministically and cut at a character budget, so a run's
  prompt size is a decision that can be reported, not an accident of file sizes.

Scanning and symbol extraction are deliberately lexical (no import graph, no
LSP). That is a real limitation — a caller must not read `symbols` as a complete
index of a dynamic language — and it is recorded as such in KNOWN_LIMITATIONS.
"""

import math
import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from pydantic import Field

from optimind.coding_agent.types import AgentModel

# Pruned by name; these are never useful context and can be enormous.
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "dist",
        "build",
        ".next",
        ".idea",
        ".vscode",
    }
)
SKIP_DIR_PREFIXES = (".venv", "venv", "env")
SKIP_FILE_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".o",
    ".a",
    ".bin",
    ".exe",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".pdf",
    ".zip",
    ".gz",
    ".tar",
    ".whl",
    ".mp3",
    ".mp4",
    ".mov",
    ".onnx",
    ".pt",
    ".pkl",
    ".db",
)
MAX_FILE_BYTES = 512 * 1024  # larger files are not context, they are data

LANGUAGES = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".sh": "shell",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".md": "markdown",
}
TEXT_SUFFIXES = frozenset(LANGUAGES) | {".txt", ".cfg", ".ini", ".lock", ""}

SYMBOL_PATTERNS: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"^(?P<indent>[ \t]*)(?:async\s+)?(?:def|class)\s+(?P<name>\w+)"),
    "typescript": re.compile(
        r"^(?:export\s+)?(?:async\s+)?(?:function|class|const|let|interface|type)\s+(?P<name>\w+)"
    ),
    "javascript": re.compile(
        r"^(?:export\s+)?(?:async\s+)?(?:function|class|const|let)\s+(?P<name>\w+)"
    ),
    "go": re.compile(r"^func\s+(?:\([^)]*\)\s*)?(?P<name>\w+)"),
    "rust": re.compile(r"^(?:pub\s+)?(?:fn|struct|enum|trait)\s+(?P<name>\w+)"),
}
SYMBOL_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs"})


class RepositoryError(Exception):
    """A path or scan request fell outside the repository contract."""


def resolve_within_root(root: Path, candidate: str | Path) -> Path:
    """Resolve ``candidate`` and refuse anything outside ``root``.

    Symlinks are resolved *before* the containment check, so a link inside the
    tree that points at ``$HOME`` is rejected rather than silently followed.
    """
    root_resolved = Path(root).resolve()
    raw = Path(candidate)
    target = (root_resolved / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise RepositoryError(f"路径越界，拒绝访问：{raw}")
    return target


def _relative_posix(root: Path, path: Path) -> str:
    return path.resolve().relative_to(Path(root).resolve()).as_posix()


class FileEntry(AgentModel):
    path: str
    size_bytes: int = Field(ge=0)
    language: str


class Symbol(AgentModel):
    path: str
    name: str = Field(min_length=1)
    line: int = Field(ge=1)


class GitState(AgentModel):
    branch: str = ""
    head: str = ""
    dirty_paths: list[str] = Field(default_factory=list)
    untracked_paths: list[str] = Field(default_factory=list)
    available: bool = True
    detail: str = ""


class RetrievedChunk(AgentModel):
    """A selected slice of a file, with the reason it was selected."""

    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    text: str
    score: float
    reasons: list[str] = Field(default_factory=list)

    @property
    def line_count(self) -> int:
        return self.end_line - self.start_line + 1


class RepoIndex(AgentModel):
    root: str
    files: list[FileEntry] = Field(default_factory=list)
    symbols: list[Symbol] = Field(default_factory=list)
    git: GitState = Field(default_factory=GitState)
    skipped_large: list[str] = Field(default_factory=list)

    @property
    def languages(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self.files:
            counts[entry.language] = counts.get(entry.language, 0) + 1
        return dict(sorted(counts.items()))

    def read_text(self, path: str, *, max_bytes: int = MAX_FILE_BYTES) -> str:
        target = resolve_within_root(self.root, path)
        if not target.is_file():
            raise RepositoryError(f"不是文件：{path}")
        if target.stat().st_size > max_bytes:
            raise RepositoryError(f"文件超过上下文上限，拒绝整读：{path}")
        return target.read_text(encoding="utf-8", errors="replace")

    def find_symbol(self, name: str) -> list[Symbol]:
        return [s for s in self.symbols if s.name == name]

    def grep(
        self,
        pattern: str,
        *,
        max_hits: int = 50,
        suffix_filter: Iterable[str] | None = None,
    ) -> list[tuple[str, int, str]]:
        """Literal/regex line search over indexed text files (bounded hits)."""
        try:
            matcher = re.compile(pattern)
        except re.error as error:
            raise RepositoryError(f"检索正则非法：{error}") from None
        allowed = set(suffix_filter) if suffix_filter else None
        hits: list[tuple[str, int, str]] = []
        for entry in self.files:
            if len(hits) >= max_hits:
                break
            if allowed is not None and Path(entry.path).suffix not in allowed:
                continue
            try:
                text = self.read_text(entry.path)
            except (RepositoryError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if matcher.search(line):
                    hits.append((entry.path, number, line.strip()[:200]))
                    if len(hits) >= max_hits:
                        break
        return hits


def git_state(root: Path, *, timeout: float = 15.0) -> GitState:
    """Best-effort git status; absence of git is reported, never assumed away."""

    def run(args: list[str]) -> tuple[int, str]:
        try:
            completed = subprocess.run(  # noqa: S603 - argv list, no shell
                ["git", *args],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return 1, f"{type(error).__name__}: {error}"
        return completed.returncode, completed.stdout.strip()

    code, head = run(["rev-parse", "HEAD"])
    if code != 0:
        return GitState(available=False, detail=head[:200] or "git 不可用")
    _, branch = run(["rev-parse", "--abbrev-ref", "HEAD"])
    _, porcelain = run(["status", "--porcelain"])
    dirty: list[str] = []
    untracked: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        code_two, path = line[:2], line[3:]
        (untracked if code_two.strip() == "??" else dirty).append(path.strip())
    return GitState(branch=branch, head=head, dirty_paths=dirty, untracked_paths=untracked)


def build_index(root: Path | str, *, max_files: int = 5000) -> RepoIndex:
    """Walk the repository once, building a bounded file and symbol view."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise RepositoryError(f"仓库根目录不存在：{root}")
    files: list[FileEntry] = []
    symbols: list[Symbol] = []
    skipped_large: list[str] = []
    for current, dirnames, filenames in os.walk(root_path, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIRS and not name.startswith(SKIP_DIR_PREFIXES)
        ]
        for name in sorted(filenames):
            if len(files) >= max_files:
                break
            absolute = Path(current) / name
            suffix = absolute.suffix.lower()
            if suffix in SKIP_FILE_SUFFIXES or suffix not in TEXT_SUFFIXES:
                continue
            try:
                size = absolute.stat().st_size
            except OSError:
                continue
            relative = _relative_posix(root_path, absolute)
            if size > MAX_FILE_BYTES:
                skipped_large.append(relative)
                continue
            language = LANGUAGES.get(suffix, "text")
            files.append(FileEntry(path=relative, size_bytes=size, language=language))
            pattern = SYMBOL_PATTERNS.get(language)
            if pattern is None or suffix not in SYMBOL_EXTENSIONS:
                continue
            try:
                text = absolute.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                match = pattern.match(line)
                if match:
                    symbols.append(Symbol(path=relative, name=match.group("name"), line=number))
    return RepoIndex(
        root=str(root_path),
        files=files,
        symbols=symbols,
        git=git_state(root_path),
        skipped_large=skipped_large,
    )


class ContextBudget(AgentModel):
    """How much repository text one step may carry, and the honest measure of it."""

    max_chars: int = Field(default=24_000, gt=0)
    max_chunks: int = Field(default=12, gt=0)
    max_lines_per_chunk: int = Field(default=80, gt=0)
    used_chars: int = Field(default=0, ge=0)
    used_chunks: int = Field(default=0, ge=0)
    dropped_chunks: int = Field(default=0, ge=0)

    def remaining_chars(self) -> int:
        return max(0, self.max_chars - self.used_chars)

    def exhausted(self) -> bool:
        return self.remaining_chars() == 0 or self.used_chunks >= self.max_chunks

    def admit(self, text: str) -> str:
        """Take the prefix that fits, or nothing at all.

        Counting what was withheld is the *caller's* job here, because only the
        caller knows how many candidates were left unread — a budget that
        reported zero dropped chunks while silently skipping most of the
        repository would be worse than no accounting at all.
        """
        allowance = self.remaining_chars()
        if allowance <= 0:
            return ""
        taken = text[:allowance]
        self.used_chars += len(taken)
        self.used_chunks += 1
        return taken

    def snapshot(self) -> dict:
        return {
            "max_chars": self.max_chars,
            "used_chars": self.used_chars,
            "remaining_chars": self.remaining_chars(),
            "max_chunks": self.max_chunks,
            "used_chunks": self.used_chunks,
            "dropped_chunks": self.dropped_chunks,
            "max_lines_per_chunk": self.max_lines_per_chunk,
        }


def _tokens(query: str) -> list[str]:
    return [token for token in re.split(r"[^0-9A-Za-z_一-鿿]+", query) if len(token) >= 2]


MAX_INDEX_TEXT_BYTES = 48 * 1024 * 1024


def _load_texts(index: RepoIndex, *, max_bytes: int = MAX_INDEX_TEXT_BYTES) -> dict[str, str]:
    """Read the indexed files once, under a total byte ceiling.

    Selection needs the corpus twice — once to weigh the query terms, once to
    score and slice chunks — and reading it twice would be two disk passes for
    the same bytes. Files past the ceiling are skipped whole rather than
    truncated, so what is weighed and what is selected are always the same text.
    """
    texts: dict[str, str] = {}
    total = 0
    for entry in index.files:
        if total + entry.size_bytes > max_bytes:
            continue
        try:
            text = index.read_text(entry.path)
        except (RepositoryError, OSError):
            continue
        texts[entry.path] = text
        total += len(text)
    return texts


def _term_weights(texts: dict[str, str], terms: list[str]) -> dict[str, float]:
    """Smoothed inverse document frequency, computed from the repository itself.

    Counting hits alone ranked the generic word ``codes`` (which appears in
    hundreds of test names) above ``validate_schedule`` (which appears once) —
    the frequent-but-uninformative term won on volume. Weighting each term by how
    rare it is in *this* repository inverts that, and uses nothing but the
    repository's own text, so there is no tuning constant to defend or to fit
    against a benchmark.
    """
    documents = len(texts)
    if documents == 0:
        return dict.fromkeys(terms, 1.0)
    counts = dict.fromkeys(terms, 0)
    for text in texts.values():
        haystack = text.lower()
        for term in terms:
            if term.lower() in haystack:
                counts[term] += 1
    return {term: 1.0 + math.log((1.0 + documents) / (1.0 + counts[term])) for term in terms}


def select_context(
    index: RepoIndex,
    query: str,
    *,
    budget: ContextBudget | None = None,
    prefer_paths: Iterable[str] = (),
    window_lines: int = 30,
) -> list[RetrievedChunk]:
    """Deterministically score and select context under a hard character budget.

    Scoring is lexical and explainable — symbol-name hits, path hits, proximity to
    paths the task already named, whether git reports the file as dirty, and how
    rare each query term is in the repository. Each surviving chunk records
    *why* it was picked, so a retrieval decision can be reviewed rather than
    taken on trust.

    Two phases, deliberately: every candidate is scored first, and only then is
    the character budget spent, in rank order. Admitting chunks as they were
    discovered would make the budget cut depend on directory-walk order — the
    single most relevant file could be dropped for no reason other than being
    visited late.
    """
    budget = budget or ContextBudget()
    prefer = [p.strip() for p in prefer_paths if p and p.strip()]
    terms = _tokens(query)
    texts = _load_texts(index)
    weights = _term_weights(texts, terms)
    symbols_by_path: dict[str, set[str]] = {}
    for symbol in index.symbols:
        symbols_by_path.setdefault(symbol.path, set()).add(symbol.name)
    candidates: list[tuple[float, str, int, str, list[str]]] = []
    for entry in index.files:
        reasons: list[str] = []
        score = 0.0
        path_lower = entry.path.lower()
        matched = symbols_by_path.get(entry.path, set())
        for term in terms:
            lowered = term.lower()
            weight = weights.get(term, 1.0)
            if lowered in path_lower:
                score += 3.0 * weight
                reasons.append(f"路径含 {term}")
            if any(lowered == name.lower() for name in matched):
                score += 4.0 * weight
                reasons.append(f"符号名精确匹配 {term}")
            elif any(lowered in name.lower() for name in matched):
                score += 1.5 * weight
                reasons.append(f"符号名含 {term}")
        if any(entry.path == path or entry.path.startswith(path) for path in prefer):
            score += 2.0
            reasons.append("与任务指定路径相关")
        if entry.path in index.git.dirty_paths:
            score += 0.5
            reasons.append("工作区已修改")
        if score <= 0:
            continue
        lines = _lines_of(index, texts, entry.path)
        if not lines:
            continue
        hits = _line_hits(lines, terms)
        if hits:
            body_weight = max(weights.get(term, 1.0) for term in terms)
            score += min(2.0 * body_weight, 0.5 * body_weight * len(hits))
            reasons.append(f"正文命中 {len(hits)} 行")
        anchor = hits[0] if hits else 1
        half = max(1, window_lines // 2)
        start = max(1, anchor - half)
        end = min(start + budget.max_lines_per_chunk - 1, len(lines))
        candidates.append((score, entry.path, start, "\n".join(lines[start - 1 : end]), reasons))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    admitted: list[RetrievedChunk] = []
    for score, path, start, text, reasons in candidates:
        if budget.exhausted():
            break
        taken = budget.admit(text)
        if not taken:
            break
        admitted.append(
            RetrievedChunk(
                path=path,
                start_line=start,
                end_line=start + taken.count("\n"),
                text=taken,
                score=round(score, 3),
                reasons=reasons,
            )
        )
    budget.dropped_chunks += len(candidates) - len(admitted)
    return admitted


def _lines_of(index: RepoIndex, texts: dict[str, str], path: str) -> list[str]:
    """Cached text if present, otherwise a bounded direct read."""
    text = texts.get(path)
    if text is None:
        try:
            text = index.read_text(path)
        except (RepositoryError, OSError):
            return []
    return text.splitlines()


def _line_hits(lines: list[str], terms: list[str]) -> list[int]:
    hits: list[int] = []
    for number, line in enumerate(lines, start=1):
        lowered = line.lower()
        if any(term.lower() in lowered for term in terms):
            hits.append(number)
            if len(hits) >= 5:
                break
    return hits
