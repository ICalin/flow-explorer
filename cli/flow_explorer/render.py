"""Turn a graph into a single HTML page."""

from __future__ import annotations

import json
from pathlib import Path

TEMPLATE = Path(__file__).with_name("template.html")


def render_html(graph: dict) -> str:
    # A "</script>" inside a diff must not end the page's script block.
    data = json.dumps(graph).replace("</", "<\\/")
    return TEMPLATE.read_text(encoding="utf-8").replace("/*__GRAPH__*/null", data)
