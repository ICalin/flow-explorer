"""flow: show a code path, or what a PR or local change touched, as a call tree."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from flow_explorer.describe import cached_descriptions, describe_changes
from flow_explorer.graph import build_graph
from flow_explorer.split import cached_split, suggest_split
from flow_explorer.render import render_html
from flow_explorer.sources import (
    CACHE_DIR,
    FlowError,
    Source,
    local_source,
    parse_pr_target,
    pr_source,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flow", description=__doc__)
    parser.add_argument(
        "target",
        nargs="?",
        default=".",
        help="owner/repo#123, a GitHub PR URL, or a local folder (default: .)",
    )
    parser.add_argument("--base", help="local only: branch to compare with")
    parser.add_argument(
        "--entry", help="start from path/to/file:function instead of the changes"
    )
    parser.add_argument("--depth", type=int, default=8, help="tree depth (default: 8)")
    parser.add_argument("--tests", action="store_true", help="include test files")
    parser.add_argument("--out", help="output HTML path")
    parser.add_argument("--json", action="store_true", help="also write the graph JSON")
    parser.add_argument("--open", action="store_true", help="open the page when done")
    parser.add_argument(
        "--describe",
        action="store_true",
        help="ask a model for short notes on the change (sends the diffs to it)",
    )
    parser.add_argument(
        "--split",
        action="store_true",
        help="ask a model how to split the change into smaller PRs (sends the diffs to it)",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="print the graph and file contents as JSON, and write no page",
    )
    parser.add_argument(
        "--checkout", help="PR only: read the code from this clean checkout at the PR head"
    )
    parser.add_argument(
        "--no-reuse",
        action="store_true",
        help="PR only: use the cached copy, even if a local checkout is at the PR head",
    )
    return parser


def _load_source(args: argparse.Namespace) -> Source:
    pr = parse_pr_target(args.target)
    if pr:
        owner, repo, number = pr
        return pr_source(owner, repo, number, args.checkout, not args.no_reuse)
    return local_source(args.target, args.base)


def _default_out(source: Source) -> Path:
    slug = re.sub(r"[^\w.-]+", "-", source.label.split(":")[0]).strip("-")
    return CACHE_DIR / "out" / f"{slug}.html"


def main() -> int:
    args = _parser().parse_args()
    try:
        source = _load_source(args)
        graph = build_graph(
            source, args.entry, args.depth, args.tests, include_files=args.print_json
        )
        if args.describe:
            describe_changes(source, graph)
        graph["descriptions"] = cached_descriptions(source, graph)
        if args.split:
            suggest_split(source, graph)
        graph["split"] = cached_split(source, graph)
    except FlowError as error:
        print(f"flow: {error}", file=sys.stderr)
        return 1

    if args.print_json:
        print(json.dumps(graph))
        return 0

    out = Path(args.out).expanduser() if args.out else _default_out(source)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(graph), encoding="utf-8")
    if args.json:
        out.with_suffix(".json").write_text(json.dumps(graph, indent=1), encoding="utf-8")

    counts = Counter(node["status"] for node in graph["nodes"].values())
    print(source.label)
    print(f"  code:  {graph['source']['checkout_label']} at {source.root}")
    print(f"  base:  {source.base_label}")
    print("  nodes: " + ", ".join(f"{count} {name}" for name, count in sorted(counts.items())))
    if not graph["rows"]:
        print("  No changed functions found.")
    print(f"  page:  {out}")
    if args.open:
        subprocess.run(["open", str(out)], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
