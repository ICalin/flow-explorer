"""Where the code and the diff come from: a GitHub PR, or a local working folder."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

CACHE_DIR = Path(os.environ.get("FLOW_CACHE_DIR", "~/.cache/flow-explorer")).expanduser()
GH_CREDENTIAL_HELPER = "!gh auth git-credential"
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

CHECKOUT_LABELS = {
    "main": "main checkout",
    "worktree": "git worktree",
    "cache": "cached copy",
}


class FlowError(Exception):
    pass


@dataclass
class Source:
    label: str
    kind: str  # pr | local
    checkout: str  # main | worktree | cache
    root: Path
    base_sha: str
    base_label: str
    github: str | None = None  # owner/repo
    head_sha: str | None = None  # None when the working folder is the head
    branch: str | None = None
    url: str | None = None
    description: str | None = None
    # Local only: the branch on GitHub and what differs from it, new path -> pushed path.
    pushed_ref: str | None = None
    pushed_sha: str | None = None
    changed_since_push: dict[str, str] = field(default_factory=dict)
    # New path -> old path. Old is None for a new file, new is "" never: removed
    # files are keyed by their old path and listed in ``removed``.
    changed: dict[str, str | None] = field(default_factory=dict)
    removed: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)

    @property
    def base_files(self) -> set[str]:
        added = {new for new, old in self.changed.items() if old is None}
        renamed = {
            old: new for new, old in self.changed.items() if old and old != new
        }
        return (self.files - added - set(renamed.values())) | set(renamed) | self.removed

    def read_head(self, path: str) -> str | None:
        try:
            return (self.root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def read_pushed(self, path: str) -> str | None:
        if self.pushed_sha is None:
            return None
        result = _git(self.root, "show", f"{self.pushed_sha}:{path}", check=False, binary=True)
        if result.returncode != 0:
            return None
        try:
            return result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def git_diff(self, old_path: str, new_path: str) -> str:
        """Git's diff of one file in a PR, as GitHub shows it."""
        result = _git(
            self.root, "diff", "-M", self.base_sha, self.head_sha, "--", old_path, new_path,
            check=False,
        )
        return result.stdout if result.returncode == 0 else ""

    def read_base(self, path: str) -> str | None:
        result = _git(
            self.root, "show", f"{self.base_sha}:{path}", check=False, binary=True
        )
        if result.returncode != 0:
            return None
        try:
            return result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return None


def _git(
    cwd: Path, *args: str, check: bool = True, binary: bool = False
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=not binary,
        env=GIT_ENV,
    )
    if check and result.returncode != 0:
        stderr = result.stderr.decode() if binary else result.stderr
        raise FlowError(f"git {' '.join(args)} failed: {stderr.strip()}")
    return result


def _git_out(cwd: Path, *args: str) -> str:
    return _git(cwd, *args).stdout.strip()


def _gh_json(*args: str):
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise FlowError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def _parse_name_status(output: str) -> tuple[dict[str, str | None], set[str]]:
    changed: dict[str, str | None] = {}
    removed: set[str] = set()
    tokens = output.split("\0")
    index = 0
    while index < len(tokens) and tokens[index]:
        status = tokens[index]
        if status[0] in "RC":
            old, new = tokens[index + 1], tokens[index + 2]
            changed[new] = old
            index += 3
            continue
        path = tokens[index + 1]
        if status[0] == "A":
            changed[path] = None
        elif status[0] == "D":
            removed.add(path)
        else:
            changed[path] = path
        index += 2
    return changed, removed


def parse_pr_target(target: str) -> tuple[str, str, int] | None:
    match = re.fullmatch(r"([\w.-]+)/([\w.-]+)#(\d+)", target) or re.search(
        r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)", target
    )
    return (match[1], match[2], int(match[3])) if match else None


def _origin_slug(root: Path) -> str | None:
    result = _git(root, "remote", "get-url", "origin", check=False)
    match = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", result.stdout.strip())
    return match[1] if match else None


def _checkout_kind(root: Path) -> str:
    git_dir = Path(_git_out(root, "rev-parse", "--absolute-git-dir")).resolve()
    common = _git_out(root, "rev-parse", "--git-common-dir")
    common_dir = (root / common).resolve()
    return "main" if git_dir == common_dir else "worktree"


def _default_base(root: Path) -> str:
    result = _git(
        root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False
    )
    candidates = [result.stdout.strip(), "origin/main", "origin/master", "main", "master"]
    for candidate in candidates:
        if candidate and _git(root, "rev-parse", "--verify", "-q", candidate, check=False).returncode == 0:
            return candidate
    raise FlowError("Could not find a base branch. Pass one with --base.")


def _upstream(root: Path) -> str | None:
    result = _git(
        root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _own_upstream(root: Path, branch: str) -> str | None:
    """The branch's own pushed copy. A branch can track the one it is stacked on instead."""
    upstream = _upstream(root)
    return upstream if upstream and upstream.rsplit("/", 1)[-1] == branch else None


def _branch_below(root: Path, branch: str, main_ref: str) -> str | None:
    """The branch this one is stacked on: the nearest branch below it that main lacks.

    Comparing a stacked branch with main would show the lower branch's work as its own.
    """
    upstream = _upstream(root)
    # A branch made to track another one says which branch it is stacked on.
    if upstream and upstream != _own_upstream(root, branch) and not _merged(root, upstream, main_ref):
        return upstream
    head = _git_out(root, "rev-parse", "HEAD")
    # Name, commit, and the branch it tracks, which is often empty.
    refs = [
        (line.split(" ") + [""])[:3]
        for line in _git_out(
            root,
            "for-each-ref",
            "--format=%(refname:short) %(objectname) %(upstream:short)",
            "--merged=HEAD",
            f"--no-merged={main_ref}",
            "refs/heads",
            "refs/remotes/origin",
        ).splitlines()
    ]
    own = {branch, f"origin/{branch}", _own_upstream(root, branch)}
    # Branches stacked on this one, which can sit at the same commit before their own work.
    above = {name for name, _, tracks in refs if tracks in own}
    above |= {f"origin/{name}" for name in above}
    best: tuple[int, bool, str] | None = None
    for name, sha, _ in refs:
        if name in own or name in above or name.endswith("/HEAD"):
            continue
        # With no branch checked out, a branch at this very commit is likely this work itself.
        # On a named branch, it is the one below, before anything was committed on top.
        if sha == head and branch == "HEAD":
            continue
        distance = int(_git_out(root, "rev-list", "--count", f"{sha}..HEAD"))
        # On a tie the pushed copy wins, since that is what a PR on GitHub compares with.
        candidate = (distance, not name.startswith("origin/"), name)
        best = min(best, candidate) if best else candidate
    return best[2] if best else None


def _merged(root: Path, ref: str, into: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ref, into, check=False).returncode == 0


def local_source(path: str, base: str | None) -> Source:
    start = Path(path).expanduser().resolve()
    result = _git(start, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        raise FlowError(f"{start} is not inside a git repository.")
    root = Path(result.stdout.strip())
    branch = _git_out(root, "rev-parse", "--abbrev-ref", "HEAD")
    if base:
        base_ref = base
    else:
        main_ref = _default_base(root)
        base_ref = _branch_below(root, branch, main_ref) or main_ref
    base_sha = _git_out(root, "merge-base", base_ref, "HEAD")
    changed, removed = _parse_name_status(
        _git_out(root, "diff", "--name-status", "-M", "-z", base_sha)
    )
    untracked = _git_out(root, "ls-files", "--others", "--exclude-standard", "-z")
    for file in filter(None, untracked.split("\0")):
        changed[file] = None
    tracked = _git_out(root, "ls-files", "-z")
    files = (set(filter(None, tracked.split("\0"))) | set(changed)) - removed
    pushed_ref, pushed_sha, since_push = _pushed_state(root, branch, base_ref, untracked)
    return Source(
        label=f"{root.name} @ {branch}",
        kind="local",
        checkout=_checkout_kind(root),
        root=root,
        base_sha=base_sha,
        base_label=f"{base_ref} ({base_sha[:8]})",
        github=_origin_slug(root),
        branch=branch,
        changed=changed,
        removed=removed,
        files=files,
        pushed_ref=pushed_ref,
        pushed_sha=pushed_sha,
        changed_since_push=since_push,
    )


def _pushed_state(
    root: Path, branch: str, base_ref: str, untracked: str
) -> tuple[str | None, str | None, dict[str, str]]:
    """The branch's copy on GitHub, as last fetched, and the files that differ from it."""
    upstream = _own_upstream(root, branch)
    candidates = [upstream] if upstream else []
    # With no branch checked out, "origin/HEAD" would be the default branch.
    if branch != "HEAD":
        candidates.append(f"origin/{branch}")
    ref = next(
        (
            name
            for name in candidates
            if name and _git(root, "rev-parse", "--verify", "-q", name, check=False).returncode == 0
        ),
        None,
    )
    if ref is None:
        return None, None, {}
    sha = _git_out(root, "rev-parse", ref)
    # A branch that tracks the base has no copy of its own, so nothing of it is pushed.
    if _merged(root, sha, base_ref):
        return None, None, {}
    changed, removed = _parse_name_status(
        _git_out(root, "diff", "--name-status", "-M", "-z", sha)
    )
    since = {new: old or new for new, old in changed.items()}
    since.update({path: path for path in removed})
    for file in filter(None, untracked.split("\0")):
        since[file] = file
    return ref, sha, since


def _existing_checkouts(owner: str, repo: str) -> list[Path]:
    """Every checkout and worktree of this GitHub repo under the repo folders."""
    slug = f"{owner}/{repo}".lower()
    found: list[Path] = []
    folders = os.environ.get("FLOW_REPO_DIRS", "")
    for folder in filter(None, folders.split(":")):
        checkout = Path(folder).expanduser() / repo
        if not (checkout / ".git").exists():
            continue
        origin = _origin_slug(checkout)
        if origin is None or origin.lower() != slug:
            continue
        listing = _git(checkout, "worktree", "list", "--porcelain", check=False).stdout
        for line in listing.splitlines():
            if line.startswith("worktree "):
                found.append(Path(line.removeprefix("worktree ")))
    return found


def _usable_checkout(root: Path, head_sha: str, base_sha: str) -> bool:
    """At the PR head, with no tracked edits, and able to read the base version."""
    if not root.is_dir():
        return False
    head = _git(root, "rev-parse", "HEAD", check=False).stdout.strip()
    if head != head_sha:
        return False
    status = _git(root, "status", "--porcelain", "--untracked-files=no", check=False)
    if status.returncode != 0 or status.stdout.strip():
        return False
    has_base = _git(root, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False)
    return has_base.returncode == 0


def _cached_checkout(owner: str, repo: str, head_sha: str, base_sha: str) -> Path:
    """Fetch only the two commits, and download file contents as they are needed."""
    store = CACHE_DIR / "repos" / owner / f"{repo}.git"
    worktree = CACHE_DIR / "worktrees" / owner / repo / head_sha[:12]
    if not store.exists():
        store.parent.mkdir(parents=True, exist_ok=True)
        _git(store.parent, "init", "--bare", "-q", store.name)
        _git(store, "remote", "add", "origin", f"https://github.com/{owner}/{repo}.git")
        _git(store, "config", "credential.helper", GH_CREDENTIAL_HELPER)
    if _git(store, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False).returncode or _git(
        store, "cat-file", "-e", f"{head_sha}^{{commit}}", check=False
    ).returncode:
        print(f"Fetching {owner}/{repo} at {head_sha[:8]}...", file=sys.stderr, flush=True)
        _git(store, "fetch", "-q", "--depth=1", "--filter=blob:none", "origin", head_sha, base_sha)
    if not (worktree / ".git").exists():
        print(f"Checking out into {worktree}...", file=sys.stderr, flush=True)
        worktree.parent.mkdir(parents=True, exist_ok=True)
        _git(store, "worktree", "prune")
        _git(store, "worktree", "add", "-q", "--detach", str(worktree), head_sha)
    return worktree


def pr_source(
    owner: str, repo: str, number: int, checkout: str | None, reuse: bool
) -> Source:
    slug = f"{owner}/{repo}"
    pull = _gh_json("api", f"repos/{slug}/pulls/{number}")
    head_sha = pull["head"]["sha"]
    compare = _gh_json(
        "api", f"repos/{slug}/compare/{pull['base']['sha']}...{head_sha}"
    )
    base_sha = compare["merge_base_commit"]["sha"]

    candidates = [Path(checkout).expanduser().resolve()] if checkout else []
    if reuse and not checkout:
        candidates = _existing_checkouts(owner, repo)
    root = next(
        (path for path in candidates if _usable_checkout(path, head_sha, base_sha)),
        None,
    )
    if checkout and root is None:
        raise FlowError(
            f"{checkout} is not usable: it must be clean, at {head_sha[:8]}, and "
            f"contain {base_sha[:8]}."
        )
    kind = _checkout_kind(root) if root else "cache"
    root = root or _cached_checkout(owner, repo, head_sha, base_sha)

    changed, removed = _parse_name_status(
        _git_out(root, "diff", "--name-status", "-M", "-z", base_sha, head_sha)
    )
    files = set(
        filter(None, _git_out(root, "ls-tree", "-r", "-z", "--name-only", head_sha).split("\0"))
    )
    return Source(
        label=f"{slug}#{number}: {pull['title']}",
        kind="pr",
        checkout=kind,
        root=root,
        base_sha=base_sha,
        base_label=f"{pull['base']['ref']} ({base_sha[:8]})",
        github=slug,
        head_sha=head_sha,
        branch=pull["head"]["ref"],
        url=pull["html_url"],
        description=pull.get("body"),
        changed=changed,
        removed=removed,
        files=files,
    )
