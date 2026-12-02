"""Compare two versions of a repo and build the call tree of what changed."""

from __future__ import annotations

import difflib
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote

from flow_explorer.complexity import decisions
from flow_explorer.pyindex import Edge, Repo, Symbol, parse_module
from flow_explorer.sources import CHECKOUT_LABELS, FlowError, Source
from flow_explorer.tsindex import Repos, TsParser, TsRepo, is_ts_path

# How many unchanged calls in a row the tree follows to reach a changed symbol.
MAX_UNCHANGED_HOPS = 4
MAX_SOURCE_LINES = 400
# Files above this size still get a patch, but no expandable full-file view.
MAX_EMBEDDED_FILE_CHARS = 1_000_000
ENTRY_NODE_LIMIT = 400
MAX_COMMENT_LINES = 300
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
# How far to look above the top changed functions, and how much of it to draw.
MAX_CALLER_LEVELS = 3
MAX_CALLERS_PER_SYMBOL = 4
# A name found in more files than this is too common to search for by text.
MAX_CALLER_CANDIDATE_FILES = 300


def is_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        bool({"tests", "test", "__tests__", "__mocks__", "e2e", "fixtures"} & set(pure.parts[:-1]))
        # Test support packages, such as packages/mock-data or packages/test-factories.
        or any(part.startswith(("mock-", "test-")) for part in pure.parts[:-1])
        or pure.name.startswith("test_")
        or pure.name.endswith("_test.py")
        or pure.name == "conftest.py"
        or bool(re.search(r"\.(test|spec|stories|cy)\.[a-z]+$", pure.name))
    )


def is_code_path(path: str) -> bool:
    return path.endswith(".py") or is_ts_path(path)


@dataclass(frozen=True)
class Link:
    target: str
    kind: str  # call | ref | const | task | member | override
    status: str  # same | added | removed
    line: int


class Comparison:
    """The head and base versions of a repo, addressed by head path."""

    def __init__(self, source: Source, include_tests: bool) -> None:
        self.source = source
        self.include_tests = include_tests
        self.new_to_old = {
            new: old for new, old in source.changed.items() if old and old != new
        }
        self.old_to_new = {old: new for new, old in self.new_to_old.items()}
        py_files = {path for path in source.files if path.endswith(".py")}
        base_py = {path for path in source.base_files if path.endswith(".py")}
        ts_files = {path for path in source.files if is_ts_path(path)}
        base_ts = {path for path in source.base_files if is_ts_path(path)}
        markers = source.files - py_files - ts_files
        parser = TsParser()
        self.head = Repos(
            Repo(py_files, source.read_head, markers),
            TsRepo(ts_files, source.read_head, markers, source.read_head, parser),
        )
        self.base = Repos(
            Repo(base_py, self._read_base, markers),
            TsRepo(base_ts, self._read_base, markers, source.read_head, parser),
        )
        self._links: dict[str, list[Link]] = {}
        self._overrides: dict[str, list[str]] | None = None
        self._with_a_caller: set[str] | None = None
        self._file_texts: dict[tuple[str, str], str | None] = {}
        self._git_diff_lines: dict[str, set[tuple[str, int]]] = {}

    def git_diff_lines(self, path: str) -> set[tuple[str, int]] | None:
        """Lines of Git's own diff of a file in a PR. None when it is not a PR."""
        if self.source.head_sha is None:
            return None
        if path not in self._git_diff_lines:
            old_path = self.new_to_old.get(path, path)
            self._git_diff_lines[path] = diff_line_numbers(
                self.source.git_diff(old_path, path)
            )
        return self._git_diff_lines[path]

    def file_text(self, path: str, side: str) -> str | None:
        """Full text of a file by head path. ``side`` is "head" or "base"."""
        key = (path, side)
        if key not in self._file_texts:
            self._file_texts[key] = (
                self.source.read_head(path)
                if side == "head"
                else self._read_base(self.new_to_old.get(path, path))
            )
        return self._file_texts[key]

    def _read_base(self, path: str) -> str | None:
        source = self.source
        if path in source.removed or path in self.old_to_new or path in source.changed:
            return source.read_base(path)
        return source.read_head(path)

    def _new_path(self, path: str) -> str:
        return self.old_to_new.get(path, path)

    def _new_id(self, symbol: Symbol) -> str:
        return f"{self._new_path(symbol.path)}::{symbol.qual}"

    def head_symbol(self, node_id: str) -> Symbol | None:
        path, qual = node_id.split("::", 1)
        return self.head.symbol(path, qual)

    def base_symbol(self, node_id: str) -> Symbol | None:
        path, qual = node_id.split("::", 1)
        return self.base.symbol(self.new_to_old.get(path, path), qual)

    def status(self, node_id: str) -> str:
        head, base = self.head_symbol(node_id), self.base_symbol(node_id)
        if head and base:
            return "unchanged" if head.source == base.source else "changed"
        return "added" if head else "removed"

    def symbol(self, node_id: str) -> Symbol:
        return self.head_symbol(node_id) or self.base_symbol(node_id)

    def links(self, node_id: str) -> list[Link]:
        """What this symbol leads to, in call order."""
        links = self.call_links(node_id)
        members = self._changed_members(node_id, {link.target for link in links})
        return sorted([*links, *members], key=lambda link: link.line)

    def call_links(self, node_id: str) -> list[Link]:
        """Links found in the code, without the fallback from a class to its methods."""
        if node_id in self._links:
            return self._links[node_id]
        head, base = self.head_symbol(node_id), self.base_symbol(node_id)
        head_edges = self._edges(self.head, head)
        base_edges = self._edges(self.base, base)
        links = [
            Link(target, edge.kind, "same" if target in base_edges else "added", edge.line)
            for target, edge in head_edges.items()
        ]
        links += [
            Link(target, edge.kind, "removed", edge.line)
            for target, edge in base_edges.items()
            if target not in head_edges
        ]
        links += [
            Link(target, "override", "same", self.symbol(target).line)
            for target in self._changed_overrides().get(node_id, [])
        ]
        links = [
            link
            for link in links
            if self.include_tests
            or not is_test_path(link.target.split("::", 1)[0])
        ]
        links.sort(key=lambda link: link.line)
        self._links[node_id] = links
        return links

    def _edges(self, repo: Repo, symbol: Symbol | None) -> dict[str, Edge]:
        if symbol is None:
            return {}
        return {self._new_id(edge.target): edge for edge in repo.edges(symbol)}

    def _changed_members(self, node_id: str, existing: set[str]) -> list[Link]:
        """A class leads to its changed methods that nothing is seen calling.

        Without this, a method called through something we cannot resolve would float
        as its own root. A method with a real caller belongs under that caller.
        """
        symbol = self.symbol(node_id)
        if symbol.kind != "class":
            return []
        path, qual = node_id.split("::", 1)
        prefix = f"{qual}."
        return [
            Link(member, "member", "same", self.symbol(member).line)
            for member in self.changed_ids_in_file(path)
            if member.split("::", 1)[1].startswith(prefix)
            and member not in existing
            and member not in self._changed_with_a_caller()
            and "." not in member.split("::", 1)[1].removeprefix(prefix)
        ]

    def _changed_with_a_caller(self) -> set[str]:
        if self._with_a_caller is None:
            reached: set[str] = set()
            for path in self.changed_paths():
                for node_id in self.changed_ids_in_file(path):
                    reached |= _reachable_changed(self.call_links, self.status, node_id)
            self._with_a_caller = reached
        return self._with_a_caller

    def _changed_overrides(self) -> dict[str, list[str]]:
        """Base method id -> changed overrides of it.

        A call to ``self.x()`` in a base class resolves to the base method, but a
        subclass may run its own, so the base method leads to the changed override.
        """
        if self._overrides is not None:
            return self._overrides
        self._overrides = {}
        for path in self.changed_paths():
            for node_id in self.changed_ids_in_file(path):
                method = self.head_symbol(node_id)
                if method is None or method.kind != "method":
                    continue
                class_qual, _, name = method.qual.rpartition(".")
                cls = self.head.symbol(method.path, class_qual)
                if cls is None or cls.kind != "class":
                    continue
                for base in self._all_bases(cls):
                    base_method = self.head.symbol(base.path, f"{base.qual}.{name}")
                    if base_method:
                        self._overrides.setdefault(base_method.id, []).append(node_id)
        return self._overrides

    def _all_bases(self, cls: Symbol) -> list[Symbol]:
        found: dict[str, Symbol] = {}
        pending = [cls]
        while pending:
            for base in self.head.class_bases(pending.pop()):
                if base.id not in found:
                    found[base.id] = base
                    pending.append(base)
        return list(found.values())

    def changed_ids_in_file(self, path: str) -> list[str]:
        if path not in self.source.changed and path not in self.source.removed:
            return []
        head = self.head.module(path)
        base_path = self.new_to_old.get(path, path)
        base = self.base.module(base_path)
        quals = {*(head.symbols if head else {}), *(base.symbols if base else {})}
        ids = (f"{path}::{qual}" for qual in sorted(quals))
        return [node_id for node_id in ids if self.status(node_id) != "unchanged"]

    def changed_paths(self) -> list[str]:
        paths = sorted({*self.source.changed, *self.source.removed})
        return [
            path
            for path in paths
            if is_code_path(path) and (self.include_tests or not is_test_path(path))
        ]


class TreeBuilder:
    def __init__(self, comparison: Comparison, depth: int, expand_all: bool) -> None:
        self.comparison = comparison
        self.depth = depth
        self.expand_all = expand_all
        self.rows: list[dict] = []
        self.expanded: set[str] = set()
        self._leads_to_change: dict[tuple[str, int], bool] = {}

    def leads_to_change(self, node_id: str, hops: int, stack: frozenset = frozenset()) -> bool:
        key = (node_id, hops)
        if key in self._leads_to_change:
            return self._leads_to_change[key]
        if hops <= 0 or node_id in stack:
            return False
        stack = stack | {node_id}
        result = False
        for link in self.comparison.links(node_id):
            if self.comparison.status(link.target) != "unchanged" and link.kind != "const":
                result = True
                break
            if self.leads_to_change(link.target, hops - 1, stack):
                result = True
                break
        self._leads_to_change[key] = result
        return result

    def add_root(self, node_id: str) -> None:
        self._visit(node_id, None, None, self.depth, frozenset())

    def _visit(
        self,
        node_id: str,
        parent: int | None,
        link: Link | None,
        depth: int,
        path: frozenset,
        neighbour: bool = False,
        leaf: bool = False,
    ) -> None:
        key = len(self.rows)
        duplicate = node_id in self.expanded
        expand = not neighbour and not leaf and not duplicate and depth > 0
        kept = self._kept_links(node_id, path) if expand else []
        self.rows.append(
            {
                "key": key,
                "id": node_id,
                "parent": parent,
                "kind": link.kind if link else None,
                "edge": link.status if link else None,
                "line": link.line if link else None,
                "repeat": duplicate,
                "neighbour": neighbour,
                "cut": not neighbour and not leaf and not duplicate and depth <= 0
                and bool(self.comparison.links(node_id)),
            }
        )
        if not expand:
            return
        self.expanded.add(node_id)
        for child, as_neighbour, as_leaf in kept:
            if self.expand_all and len(self.rows) >= ENTRY_NODE_LIMIT:
                return
            self._visit(
                child.target, key, child, depth - 1, path | {node_id}, as_neighbour, as_leaf
            )

    def _kept_links(
        self, node_id: str, path: frozenset
    ) -> list[tuple[Link, bool, bool]]:
        """Links to draw, each with whether it is a neighbour and whether it stops there."""
        comparison = self.comparison
        parent_changed = comparison.status(node_id) != "unchanged"
        kept = []
        for link in comparison.links(node_id):
            if link.target in path or link.target == node_id:
                continue
            status = comparison.status(link.target)
            if link.kind == "const" and status == "unchanged":
                continue
            if self.expand_all or status != "unchanged":
                kept.append((link, False, False))
            elif self.leads_to_change(link.target, MAX_UNCHANGED_HOPS):
                kept.append((link, False, False))
            elif link.kind == "task" and parent_changed:
                # A flow leaving for the background is worth seeing, changed or not.
                kept.append((link, False, True))
            elif parent_changed:
                kept.append((link, True, False))
        return kept


def _reachable_changed(
    links: Callable[[str], list[Link]], status: Callable[[str], str], start: str
) -> set[str]:
    reached: set[str] = set()
    seen: set[tuple[str, int]] = set()
    stack = [(start, MAX_UNCHANGED_HOPS)]
    while stack:
        node_id, hops = stack.pop()
        for link in links(node_id):
            changed = status(link.target) != "unchanged"
            next_hops = MAX_UNCHANGED_HOPS if changed else hops - 1
            if changed:
                reached.add(link.target)
            state = (link.target, next_hops)
            if next_hops >= 0 and state not in seen:
                seen.add(state)
                stack.append(state)
    reached.discard(start)
    return reached


def _changed_roots(comparison: Comparison) -> tuple[list[str], list[str]]:
    candidates: list[str] = []
    consts: list[str] = []
    for path in comparison.changed_paths():
        for node_id in comparison.changed_ids_in_file(path):
            if comparison.symbol(node_id).kind == "const":
                consts.append(node_id)
            else:
                candidates.append(node_id)
    reach = {
        node_id: _reachable_changed(comparison.links, comparison.status, node_id)
        for node_id in candidates
    }
    roots = []
    for index, node_id in enumerate(candidates):
        callers = [other for other in candidates if node_id in reach[other]]
        # In a cycle of changed symbols, the first one in file order stays the root.
        keep = all(
            other in reach[node_id] and candidates.index(other) > index
            for other in callers
        )
        if keep:
            roots.append(node_id)
    return roots, consts


class CallerFinder:
    """Finds who calls a symbol, by searching for its name and checking the matches."""

    def __init__(self, comparison: Comparison) -> None:
        self.comparison = comparison
        self._texts: dict[str, str] | None = None

    def _search_terms(self, symbol: Symbol) -> list[str]:
        """Text a caller's file must contain. A default export can be imported as any
        name, so its file name is searched for as well."""
        terms = [symbol.qual.rsplit(".", 1)[-1]]
        if is_ts_path(symbol.path):
            module = self.comparison.head.module(symbol.path)
            if module and module.exports.get("default", {}).get("local") == symbol.qual:
                pure = PurePosixPath(symbol.path)
                terms.append(pure.parent.name if pure.stem == "index" else pure.stem)
        return terms

    def _candidate_files(self, terms: list[str]) -> list[str]:
        if self._texts is None:
            repo = self.comparison.head
            texts = {
                path: repo.read(path)
                for path in repo.paths
                if self.comparison.include_tests or not is_test_path(path)
            }
            self._texts = {path: text for path, text in texts.items() if text}
        files = sorted(
            path for path, text in self._texts.items() if any(term in text for term in terms)
        )
        return [] if len(files) > MAX_CALLER_CANDIDATE_FILES else files

    def _same_call_targets(self, symbol: Symbol) -> set[str]:
        """A call to a base class method may run this override, so it counts too."""
        targets = {symbol.id}
        class_qual, _, name = symbol.qual.rpartition(".")
        cls = self.comparison.head.symbol(symbol.path, class_qual) if class_qual else None
        if symbol.kind == "method" and cls is not None and cls.kind == "class":
            for base in self.comparison._all_bases(cls):
                targets.add(f"{base.path}::{base.qual}.{name}")
        return targets

    def callers_of(self, symbol: Symbol) -> list[tuple[Symbol, int]]:
        repo = self.comparison.head
        name = symbol.qual.rsplit(".", 1)[-1]
        targets = self._same_call_targets(symbol)
        found: list[tuple[Symbol, int]] = []
        for path in self._candidate_files(self._search_terms(symbol)):
            module = repo.module(path)
            if module is None:
                continue
            for caller in module.symbols.values():
                if caller.kind not in ("function", "method"):
                    continue
                # Python names can be pre-filtered. A TypeScript import may be renamed.
                if not is_ts_path(path) and name not in caller.source:
                    continue
                if caller.id == symbol.id:
                    continue
                for edge in repo.edges(caller):
                    if edge.target.id in targets and edge.kind in ("call", "ref", "task"):
                        found.append((caller, edge.line))
                        break
        return found


def _find_callers(comparison: Comparison, roots: list[str]) -> tuple[list[dict], dict[str, int]]:
    """Who leads to the top functions, level by level, drawn up to a limit per symbol."""
    finder = CallerFinder(comparison)
    links: list[dict] = []
    more: dict[str, int] = {}
    seen = set(roots)
    frontier = [root for root in roots if comparison.head_symbol(root)]
    for _ in range(MAX_CALLER_LEVELS):
        next_frontier: list[str] = []
        for node_id in frontier:
            callers = finder.callers_of(comparison.head_symbol(node_id))
            hidden = len(callers) - MAX_CALLERS_PER_SYMBOL
            if hidden > 0:
                more[node_id] = hidden
            for caller, line in callers[:MAX_CALLERS_PER_SYMBOL]:
                links.append({"id": caller.id, "target": node_id, "line": line})
                if caller.id not in seen:
                    seen.add(caller.id)
                    next_frontier.append(caller.id)
        frontier = next_frontier
    return links, more


def _resolve_entry(comparison: Comparison, entry: str) -> str:
    path, _, qual = entry.rpartition(":")
    if not path or not qual:
        raise FlowError(f"Entry must look like path/to/file:function, got {entry!r}.")
    node_id = f"{path}::{qual}"
    if comparison.head_symbol(node_id) is None:
        raise FlowError(f"Could not find {qual} in {path}.")
    return node_id


def _diff_lines(comparison: Comparison, node_id: str, status: str) -> list[str]:
    head, base = comparison.head_symbol(node_id), comparison.base_symbol(node_id)
    if status == "changed":
        lines = list(
            difflib.unified_diff(
                base.source.splitlines(), head.source.splitlines(), lineterm="", n=2
            )
        )
        return lines[2:]
    symbol = head or base
    prefix = {"added": "+", "removed": "-"}.get(status, " ")
    return [f"{prefix}{line}" for line in symbol.source.splitlines()[:MAX_SOURCE_LINES]]


def _patch(path: str, old: list[str], new: list[str]) -> str:
    def without_final_blank(lines: list[str]) -> list[str]:
        return lines[:-1] if lines and lines[-1] == "" else lines

    rows = difflib.unified_diff(
        without_final_blank(old),
        without_final_blank(new),
        f"a/{path}",
        f"b/{path}",
        lineterm="",
        n=3,
    )
    return "\n".join([f"diff --git a/{path} b/{path}", *rows]) + "\n"


def diff_line_numbers(patch: str) -> set[tuple[str, int]]:
    """Every (side, line) a unified diff shows, which is what GitHub accepts comments on."""
    lines: set[tuple[str, int]] = set()
    old_line = new_line = 0
    for row in patch.splitlines():
        hunk = HUNK_HEADER.match(row)
        if hunk:
            old_line, new_line = int(hunk[1]), int(hunk[2])
        elif old_line == 0 and new_line == 0 or row.startswith("\\"):
            continue
        elif row.startswith("+"):
            lines.add(("RIGHT", new_line))
            new_line += 1
        elif row.startswith("-"):
            lines.add(("LEFT", old_line))
            old_line += 1
        else:
            lines.add(("RIGHT", new_line))
            lines.add(("LEFT", old_line))
            old_line += 1
            new_line += 1
    return lines


def _comment_lines(
    patch: str, removed: bool, allowed: set[tuple[str, int]] | None = None
) -> list[dict]:
    """Lines of a patch that GitHub accepts a PR comment on, new side unless removed.

    A patch that only deletes offers the unchanged lines around the deletion, since a
    deleted line of a changed function has no reliable old line number here.

    ``allowed`` holds the lines of Git's own diff of the file. This patch comes from a
    different diff tool, which can line moved code up differently, and GitHub rejects a
    comment on a line outside its diff.
    """
    added: list[dict] = []
    deleted: list[dict] = []
    context: list[dict] = []
    old_line = new_line = 0
    for row in patch.splitlines():
        hunk = HUNK_HEADER.match(row)
        if hunk:
            old_line, new_line = int(hunk[1]), int(hunk[2])
        elif old_line == 0 and new_line == 0:
            continue
        elif row.startswith("+"):
            added.append({"line": new_line, "side": "RIGHT", "text": row[1:]})
            new_line += 1
        elif row.startswith("-"):
            deleted.append({"line": old_line, "side": "LEFT", "text": row[1:]})
            old_line += 1
        else:
            context.append({"line": new_line, "side": "RIGHT", "text": row[1:]})
            old_line += 1
            new_line += 1
    def permitted(candidates: list[dict]) -> list[dict]:
        if allowed is None:
            return candidates
        return [entry for entry in candidates if (entry["side"], entry["line"]) in allowed]

    lines = permitted(deleted) if removed else permitted(added) or permitted(context)
    return lines[:MAX_COMMENT_LINES]


def _node_view(comparison: Comparison, node_id: str, status: str) -> dict | None:
    """How to show this symbol inside its whole file.

    A changed symbol's diff should show that symbol only, even when other
    functions in the file changed too. So the two sides are the same file except
    for this symbol: one side is the real file, the other has the symbol's lines
    swapped (``edit_side``, ``start``, ``end``, ``replacement``, 0-based, end
    exclusive). Everything outside the symbol then matches, which is what lets a
    diff viewer expand context to the rest of the file.
    """
    head, base = comparison.head_symbol(node_id), comparison.base_symbol(node_id)
    path = node_id.split("::", 1)[0]
    if status == "unchanged":
        return {"kind": "source", "start": head.line, "end": head.end_line}
    side, symbol = ("base", base) if status == "removed" else ("head", head)
    text = comparison.file_text(path, side)
    if text is None:
        return None
    lines = text.split("\n")
    start, end = symbol.line - 1, symbol.end_line
    replacement: list[str] = []
    if status == "changed":
        base_text = comparison.file_text(path, "base")
        if base_text is None:
            return None
        replacement = base_text.split("\n")[base.line - 1 : base.end_line]
    edited = [*lines[:start], *replacement, *lines[end:]]
    edit_side = "new" if status == "removed" else "old"
    old, new = (lines, edited) if edit_side == "new" else (edited, lines)
    patch = _patch(path, old, new)
    diff_lines = comparison.git_diff_lines(path)
    return {
        "kind": "diff",
        "text": side,
        "edit_side": edit_side,
        "start": start,
        "end": end,
        "replacement": replacement,
        "patch": patch,
        "comment_lines": _comment_lines(patch, status == "removed", diff_lines),
        # Every line that can be picked in the diff. A removed function has real old line
        # numbers, but other old-side numbers here are not the file's, so they are left out.
        "commentable": sorted(
            [side, line]
            for side, line in diff_lines or ()
            if side == ("LEFT" if status == "removed" else "RIGHT")
        ),
    }


def _embedded_files(comparison: Comparison, nodes: dict[str, dict]) -> dict[str, dict]:
    """File text the page needs to rebuild each view, once per file."""
    files: dict[str, dict] = {}
    for node in nodes.values():
        view = node.get("view")
        if view is None:
            continue
        side = view.get("text", "head")
        text = comparison.file_text(node["file"], side)
        if text is not None and len(text) <= MAX_EMBEDDED_FILE_CHARS:
            files.setdefault(node["file"], {})[side] = text
    return files


def _file_node(comparison: Comparison, path: str) -> dict | None:
    """A whole changed file, for files kept out of the tree such as tests and schemas."""
    source = comparison.source
    old_path = comparison.new_to_old.get(path, path)
    removed = path in source.removed
    status = (
        "removed" if removed else "added" if source.changed.get(path, path) is None else "changed"
    )
    head = None if removed else comparison.file_text(path, "head")
    base = None if status == "added" else comparison.file_text(path, "base")
    if (head is None and not removed) or (base is None and status != "added"):
        return None
    if "\0" in (head or "") or "\0" in (base or ""):
        return None  # A binary file, such as an image, has no lines to review.
    head_lines = (head or "").split("\n")
    base_lines = (base or "").split("\n") if base is not None else []
    # Git's own diff when it is a PR, so its line numbers are the ones GitHub accepts.
    patch = (
        source.git_diff(old_path, path)
        if source.head_sha
        else _patch(path, base_lines, [] if removed else head_lines)
    )
    rows = patch.splitlines()
    body = rows[next((i for i, row in enumerate(rows) if row.startswith("@@")), len(rows)) :]
    allowed = diff_line_numbers(patch) if source.head_sha else None
    lines = base_lines if removed else head_lines
    digest_source = "\n".join([status, *body]).encode("utf-8", "surrogatepass")
    ref = source.head_sha or (source.base_sha if removed else None)
    return {
        "id": f"{path}::",
        "digest": hashlib.sha1(digest_source).hexdigest()[:16],
        "label": PurePosixPath(path).name,
        "qual": PurePosixPath(path).name,
        "kind": "file",
        "file": path,
        "line": 1,
        "status": status,
        "added": sum(1 for row in body if row.startswith("+")),
        "removed": sum(1 for row in body if row.startswith("-")),
        "diff": body[:MAX_SOURCE_LINES],
        "editor_url": None if removed else f"zed://file{quote(str(source.root / path))}:1",
        "github_url": _github_url(source, old_path if removed else path, 1, ref),
        "view": {
            "kind": "diff",
            # The two sides: the real file, and the real file with every line swapped
            # for the other side's, so the diff can expand to the whole file.
            "text": "base" if removed else "head",
            "edit_side": "new" if removed else "old",
            "start": 0,
            "end": len(lines),
            "replacement": [] if removed else base_lines,
            "patch": patch,
            "comment_lines": _comment_lines(patch, removed, allowed),
            "commentable": sorted([side, line] for side, line in allowed or ()),
        },
    }


def _symbol_sources(comparison: Comparison, path: str, text: str) -> dict[str, str]:
    if is_ts_path(path):
        parsed = comparison.head.typescript.parser.parse(path, text)
        return {entry["qual"]: entry["source"] for entry in parsed.get("symbols", [])}
    module = parse_module(path, text)
    return {qual: symbol.source for qual, symbol in module.symbols.items()} if module else {}


def _mark_new_since_push(comparison: Comparison, nodes: dict[str, dict]) -> None:
    """Marks what differs from the branch as last pushed: later edits, and new code."""
    source = comparison.source
    pushed: dict[str, dict[str, str]] = {}
    for node_id, node in nodes.items():
        node["new"] = False
        path = node["file"]
        if source.pushed_sha is None or path not in source.changed_since_push:
            continue
        if node["kind"] == "file":
            node["new"] = True
            continue
        if node["status"] == "unchanged":
            continue
        if path not in pushed:
            text = source.read_pushed(source.changed_since_push[path])
            pushed[path] = {} if text is None else _symbol_sources(comparison, path, text)
        now = comparison.head_symbol(node_id)
        node["new"] = (now.source if now else None) != pushed[path].get(node["qual"])


def _github_url(source: Source, path: str, line: int, ref: str | None) -> str | None:
    if not source.github or not ref:
        return None
    return f"https://github.com/{source.github}/blob/{ref}/{quote(path)}#L{line}"


def _node_payload(comparison: Comparison, node_id: str) -> dict:
    source = comparison.source
    symbol = comparison.symbol(node_id)
    status = comparison.status(node_id)
    path = node_id.split("::", 1)[0]
    diff = _diff_lines(comparison, node_id, status)
    if status == "removed":
        old_path = comparison.new_to_old.get(path, path)
        github = _github_url(source, old_path, symbol.line, source.base_sha)
        editor = None
    else:
        # Local edits are not on GitHub, so only an unchanged file can be linked.
        ref = source.head_sha
        if ref is None and path not in source.changed:
            ref = source.base_sha
        github = _github_url(source, path, symbol.line, ref)
        editor = f"zed://file{quote(str(source.root / path))}:{symbol.line}"
    digest_source = "\n".join([status, *diff]).encode("utf-8", "surrogatepass")
    head, base = comparison.head_symbol(node_id), comparison.base_symbol(node_id)
    return {
        "id": node_id,
        # Changes when the function does, so a review tick can expire.
        "digest": hashlib.sha1(digest_source).hexdigest()[:16],
        # A nested function reads better without its long enclosing name.
        "label": symbol.qual.rsplit(".", 1)[-1]
        if symbol.kind == "function"
        else ".".join(symbol.qual.split(".")[-2:]),
        "qual": symbol.qual,
        "kind": symbol.kind,
        "file": path,
        "line": symbol.line,
        "status": status,
        "added": sum(1 for row in diff if row.startswith("+")),
        "removed": sum(1 for row in diff if row.startswith("-")),
        "diff": diff,
        # Branches before and after, a measure of how much logic changed.
        "decisions": [
            decisions(path, base.source) if base else 0,
            decisions(path, head.source) if head else 0,
        ],
        "editor_url": editor,
        "github_url": github,
    }


def build_graph(
    source: Source,
    entry: str | None = None,
    depth: int = 8,
    include_tests: bool = False,
    include_files: bool = False,
) -> dict:
    comparison = Comparison(source, include_tests)
    tree = TreeBuilder(comparison, depth, expand_all=bool(entry))
    if entry:
        roots, consts = [_resolve_entry(comparison, entry)], []
    else:
        roots, consts = _changed_roots(comparison)
    for root in roots:
        tree.add_root(root)

    callers, more_callers = _find_callers(comparison, roots)
    ids = {row["id"] for row in tree.rows} | {link["id"] for link in callers}
    all_changed = [*source.changed, *source.removed]
    other_files = sorted(path for path in all_changed if not is_code_path(path))
    tests = sorted(
        path
        for path in all_changed
        if is_code_path(path) and is_test_path(path) and not include_tests
    )
    shown_files = {node_id.split("::", 1)[0] for node_id in ids}
    no_symbols = sorted(
        path
        for path in comparison.changed_paths()
        if path not in shown_files and path not in other_files
    )
    # Sorted so that the same code gives byte-identical output between runs.
    nodes = {node_id: _node_payload(comparison, node_id) for node_id in sorted(ids)}
    # Changed code each changed function reaches, for checking a proposed PR split.
    for node_id, node in nodes.items():
        node["needs"] = (
            []
            if node["status"] == "unchanged"
            else sorted(
                target
                for target in _reachable_changed(comparison.links, comparison.status, node_id)
                if target in nodes
            )
        )
    files: dict[str, dict] = {}
    test_files: list[str] = []
    other_file_ids: list[str] = []
    no_symbol_ids: list[str] = []
    if include_files:
        for node_id, node in nodes.items():
            node["view"] = _node_view(comparison, node_id, node["status"])
        for paths, listed in (
            (tests, test_files),
            (other_files, other_file_ids),
            (no_symbols, no_symbol_ids),
        ):
            for path in paths:
                node = _file_node(comparison, path)
                if node is not None:
                    node["needs"] = []
                    nodes[node["id"]] = node
                    listed.append(node["id"])
        files = _embedded_files(comparison, nodes)
    _mark_new_since_push(comparison, nodes)
    return {
        "source": {
            "label": source.label,
            "description": source.description,
            "kind": source.kind,
            "checkout": source.checkout,
            "checkout_label": CHECKOUT_LABELS[source.checkout],
            "root": str(source.root),
            "base": source.base_label,
            "branch": source.branch,
            "url": source.url,
            "head_sha": source.head_sha,
            # Local only: where "new since your last push" is measured from.
            "pushed": (
                {"ref": source.pushed_ref, "sha": source.pushed_sha} if source.pushed_sha else None
            ),
            "entry": entry,
        },
        "nodes": nodes,
        "files": files,
        "rows": tree.rows,
        "callers": callers,
        "more_callers": more_callers,
        "split": None,
        # Changed test files, as whole files. They are not in the tree.
        "test_files": test_files,
        # Changed files that are not code, such as API schemas, as whole files.
        "other_files": other_file_ids,
        # Changed code files with no changed function, such as settings, as whole files.
        "files_without_symbols": no_symbol_ids,
        "not_shown": {
            "tests": tests,
            "other_files": other_files,
            "files_without_symbols": no_symbols,
            "unused_constants": sorted(c for c in consts if c not in ids),
        },
    }
