"""Proposes smaller PRs for a change. A model groups the code, and the call graph checks it."""

from __future__ import annotations

from collections.abc import Callable

from flow_explorer import complexity, describe
from flow_explorer.sources import FlowError, Source

# Three is the aim. A fourth only when three would leave one too big to review.
MAX_PRS = 4
# Bump when the instructions change, so older proposals are not shown as current.
PROMPT_VERSION = "11"
MAX_DIFF_LINES_PER_NODE = 80
MAX_PROMPT_CHARS = 150_000

SCHEMA = {
    "type": "object",
    "properties": {
        "considerations": {
            "type": "string",
            "description": (
                "The points that decide it: what a reviewer must understand, where the risk "
                "is, and whether a split would help."
            ),
        },
        "advice": {
            "type": "string",
            "description": "One or two short sentences: is splitting worth it, and why.",
        },
        "prs": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_PRS,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short PR title."},
                    "why": {"type": "string", "description": "One sentence: what it does alone."},
                    "functions": {"type": "array", "items": {"type": "string"}},
                    "tests": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "why", "functions", "tests"],
            },
        },
    },
    "required": ["considerations", "advice", "prs"],
}

INSTRUCTIONS = f"""Decide whether this pull request should be split into smaller ones.
Decide by what a reviewer needs, not by a size limit. Consider:
- What does a reviewer have to understand to approve this? Count ideas, not lines. One idea
  spread over many files is easier than three ideas in one file.
- Where is the risk? Changes to existing behaviour can break what works today and need care.
  New code that nothing used before is safer. Mechanical work such as renames, moves, data,
  plumbing and wiring reads fast.
- Would a split help? It helps when it lets reviewers approve the safe parts quickly and spend
  their attention on the risky part, or when unrelated ideas are mixed. It does not help when
  each piece only makes sense next to the others.
- What does a split cost? More reviews, more merges, more waiting. A change a reviewer can
  hold in their head stays one PR, even if it is long or a small piece could be cut out.
Lean towards keeping it whole. Split only when a reviewer would clearly lose focus reading it
in one go: too many ideas to keep in mind at once, unrelated changes mixed together, or
simply too much to read carefully in one sitting.
Size still counts. A large change wears a reviewer out even when it is one feature: by the
end they no longer remember the start. A stack of PRs is the usual answer for a large
feature, so "it is one feature" is not a reason to keep a large change whole. Neither is
"nothing changes for users yet": code behind a flag or not called yet still has to be
reviewed, and it is often the easiest part to cut out first.
For a change of moderate size, having a safe part and a risky part is not enough on its
own. When the reviewer can still follow the whole change, keep it as one PR and use advice
to point out the risky part, so the reviewer knows where to look hardest.
The measures below are evidence for this, not limits.
In advice, give the reason in plain words.
Split as a stack of PRs, merged one after another. A PR does not need to be useful on its
own. It only has to leave the code working and the tests passing. Good cuts, in this
order. These are steps, not one PR each: join neighbouring steps into one PR.
1. Pure refactors and renames, with no change in behaviour.
2. New building blocks, such as a new module, class or helper, even if nothing uses them yet.
3. Changes to existing code that prepare for the feature without changing behaviour.
4. The wiring that switches the new behaviour on.
Rules:
- 2 or 3 PRs, never more than 3 unless one of them would still be too big to review in one
  sitting. Then 4 at most. Fewer, larger cuts beat many small ones.
- Merge order: each function lists the ids it needs. A function must be in
  the same PR as everything it needs, or a later one.
- Every function id below goes in exactly one PR. Use the ids exactly as given.
- Put each test file id in the PR whose code it tests.
- To keep it as one PR, return exactly one PR holding every id, and say why in advice.
"""


def _code_ids(graph: dict) -> list[str]:
    seen: list[str] = []
    for row in graph["rows"]:
        node = graph["nodes"][row["id"]]
        if node["status"] != "unchanged" and row["id"] not in seen:
            seen.append(row["id"])
    return seen


def _test_ids(graph: dict) -> list[str]:
    return [f"{path}::" for path in graph["not_shown"]["tests"]]


def change_size(graph: dict) -> dict:
    """What the split decision rests on, shown to the model and to the reader."""
    return complexity.measure(graph, _code_ids(graph))


def _cache_path(source: Source, graph: dict):
    digests = sorted(graph["nodes"][node_id]["digest"] for node_id in _code_ids(graph))
    tests = sorted(graph["not_shown"]["tests"])
    key = describe._hashed(PROMPT_VERSION, source.label, *digests, *tests)
    return describe._cache_dir() / f"split-{key}.json"


def _prompt(source: Source, graph: dict) -> str:
    notes = graph.get("descriptions", {}).get("notes", {})
    size = change_size(graph)
    sections = [
        INSTRUCTIONS,
        f"Change: {source.label}",
        (
            "Complexity, tests not counted:\n"
            f"- {size['lines']} changed lines of code, {size['lines_in_existing_code']} of them "
            "in existing functions\n"
            f"- {size['functions']} functions: {size['new_functions']} new, "
            f"{size['functions'] - size['new_functions']} changed or removed\n"
            f"- {size['independent_parts']} independent parts"
            + "".join(
                f"\n  - {part['lines']} lines, {part['decisions_added']} decisions added"
                for part in size["parts"]
            )
            + "\n"
            f"- {size['folders']} folders touched\n"
            f"- {size['decisions_added']} decisions added\n"
            f"- {size['test_files']} test files"
        ),
        f"Description from its author:\n{source.description or '(none)'}",
        f"Call tree, indented by who calls whom:\n{describe._outline(graph)}",
        "Test file ids:\n" + ("\n".join(_test_ids(graph)) or "(none)"),
        "Functions:",
    ]
    used = sum(len(section) for section in sections)
    for node_id in _code_ids(graph):
        node = graph["nodes"][node_id]
        note = notes.get(node_id, {}).get("text", "")
        diff = "\n".join(node["diff"][:MAX_DIFF_LINES_PER_NODE])
        before, after = node["decisions"]
        head = f"id: {node_id}\nstatus: {node['status']}\ndecisions: {before} -> {after}\nneeds: {', '.join(node.get('needs', [])) or '-'}\nnote: {note}"
        section = f"{head}\ndiff:\n{diff}"
        if used + len(section) > MAX_PROMPT_CHARS:
            section = head
        used += len(section)
        sections.append(section)
    return "\n\n".join(sections)


def check_split(graph: dict, proposal: dict) -> dict:
    """Keeps what is valid, and works out from the call graph what each PR needs."""
    code = _code_ids(graph)
    tests = _test_ids(graph)
    known = set(code) | set(tests)
    owner: dict[str, int] = {}
    prs = []
    if len(proposal.get("prs", [])) <= 1:
        # One PR: keep everything together, whatever ids the reply listed.
        return {
            "advice": str(proposal.get("advice", "")).strip(),
            "keep_as_one": True,
            "size": change_size(graph),
            "prs": [],
            "unplaced": [],
        }
    for raw in proposal.get("prs", [])[:MAX_PRS]:
        index = len(prs)
        functions = [i for i in raw.get("functions", []) if i in known and i not in owner]
        for node_id in functions:
            owner[node_id] = index
        test_ids = [i for i in raw.get("tests", []) if i in known and i not in owner]
        for node_id in test_ids:
            owner[node_id] = index
        prs.append(
            {
                "title": str(raw.get("title", "")).strip() or f"PR {index + 1}",
                "why": str(raw.get("why", "")).strip(),
                "functions": functions,
                "tests": test_ids,
            }
        )
    for index, pr in enumerate(prs):
        builds_on: set[int] = set()
        needs_later = []
        for node_id in pr["functions"]:
            for target in graph["nodes"][node_id].get("needs", []):
                other = owner.get(target)
                if other is None or other == index:
                    continue
                if other < index:
                    builds_on.add(other)
                else:
                    needs_later.append({"id": node_id, "needs": target, "pr": other})
        pr["builds_on"] = sorted(builds_on)
        pr["needs_later"] = needs_later
    return {
        "advice": str(proposal.get("advice", "")).strip(),
        "keep_as_one": False,
        "size": change_size(graph),
        "prs": prs,
        "unplaced": [node_id for node_id in [*code, *tests] if node_id not in owner],
    }


def cached_split(source: Source, graph: dict) -> dict | None:
    raw = describe._read_json(_cache_path(source, graph))
    return check_split(graph, raw) if raw else None


def suggest_split(
    source: Source,
    graph: dict,
    ask: Callable[[str, dict], dict] = describe._ask_claude,
) -> None:
    """Calls the model unless this exact change already has a proposal."""
    if not _code_ids(graph) or cached_split(source, graph) is not None:
        return
    prompt = _prompt(source, graph)
    for _ in range(2):
        reply = ask(prompt, SCHEMA)
        # An empty reply would read as "keep as one", so it is asked again, never saved.
        if reply.get("prs") and str(reply.get("advice", "")).strip():
            describe._write_json(_cache_path(source, graph), reply)
            return
    raise FlowError("The model gave an empty split. Try again.")
