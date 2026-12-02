"""How hard a change is to review: the measures a split decision rests on."""

from __future__ import annotations

import io
import keyword
import re
import textwrap
import tokenize
from pathlib import PurePosixPath

# A part smaller than this, like a new enum value, is not something to keep in mind.
MIN_PART_LINES = 20
PYTHON_DECISIONS = {"if", "elif", "for", "while", "except", "and", "or", "case"}
# Strings and comments first, so a keyword inside them is not counted.
TS_NOISE = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`(?:\\.|[^`\\])*`", re.S
)
TS_DECISIONS = re.compile(
    r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?\?"
    # A ternary, not an optional member, ``?.`` access or ``?:`` type.
    r"|\?(?![.?:,)=])"
)


def decisions(path: str, text: str) -> int:
    """Branches in the code: if, loops, error handling, and/or. Roughly its paths."""
    if path.endswith(".py"):
        return _python_decisions(text)
    return len(TS_DECISIONS.findall(TS_NOISE.sub(" ", text)))


def _python_decisions(text: str) -> int:
    count = 0
    try:
        for token in tokenize.generate_tokens(io.StringIO(textwrap.dedent(text)).readline):
            if token.type == tokenize.NAME and token.string in PYTHON_DECISIONS:
                count += 1
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # Cut-off code: count the words, which is close enough.
        words = re.findall(r"\b[a-z]+\b", text)
        count = sum(1 for word in words if word in PYTHON_DECISIONS and keyword.iskeyword(word))
    return count


def measure(graph: dict, code: list[str]) -> dict:
    """Measures over the changed code ``code`` (ids in tree order), tests not counted."""
    nodes = graph["nodes"]
    existing = [i for i in code if nodes[i]["status"] != "added"]
    parts = [part for part in _parts(nodes, code) if part["lines"] >= MIN_PART_LINES]
    return {
        "lines": _lines(nodes, code),
        "lines_in_existing_code": _lines(nodes, existing),
        "functions": len(code),
        "new_functions": len(code) - len(existing),
        "independent_parts": len(parts),
        "folders": len({str(PurePosixPath(i.split("::", 1)[0]).parent) for i in code}),
        "decisions_added": _decisions_added(nodes, code),
        "test_files": len(graph["not_shown"]["tests"]),
        "parts": parts,
    }


def _lines(nodes: dict, ids: list[str]) -> int:
    return sum(nodes[i]["added"] + nodes[i]["removed"] for i in ids)


def _decisions_added(nodes: dict, ids: list[str]) -> int:
    return sum(max(0, nodes[i]["decisions"][1] - nodes[i]["decisions"][0]) for i in ids)


def _parts(nodes: dict, code: list[str]) -> list[dict]:
    """Groups of changed code that do not reach each other, largest first."""
    group = {node_id: node_id for node_id in code}

    def root(node_id: str) -> str:
        while group[node_id] != node_id:
            group[node_id] = group[group[node_id]]
            node_id = group[node_id]
        return node_id

    for node_id in code:
        for target in nodes[node_id]["needs"]:
            if target in group:
                group[root(target)] = root(node_id)
    members: dict[str, list[str]] = {}
    for node_id in code:
        members.setdefault(root(node_id), []).append(node_id)
    parts = [
        {"lines": _lines(nodes, ids), "decisions_added": _decisions_added(nodes, ids)}
        for ids in members.values()
    ]
    return sorted(parts, key=lambda part: -part["lines"])
