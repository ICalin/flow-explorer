// The top-down call tree, drawn with Cytoscape.
import cytoscape from "cytoscape";
import dagre from "cytoscape-dagre";
import { useCallback, useEffect, useRef } from "react";
import type { Viewport } from "./flow-store";
import type { FlowGraph, FlowRow } from "./server";

cytoscape.use(dagre);

type NodeMove = { id: string; from: { x: number; y: number } };
/** One drag: every node it moved, so undo puts them all back together. */
type Move = NodeMove[];
type ElementInput = { data: Record<string, string | number | undefined> };

const MIN_START_ZOOM = 0.75;
const MAX_START_ZOOM = 1.1;

export const NEW_COLOR = "#db61a2";
/** One colour per proposed PR when a split is shown. */
export const SPLIT_COLORS = ["#2f81f7", "#a371f7", "#3fb950", "#d29922", "#f85149"];

export const STATUS_COLORS: Record<string, string> = {
  added: "#3fb950",
  changed: "#d29922",
  removed: "#f85149",
  unchanged: "#6e7681",
};

/** Cytoscape cannot read CSS variables or oklch(), so paint a pixel and read it. */
function toRgb(color: string): string {
  const context = document.createElement("canvas").getContext("2d");
  if (!context) return color;
  context.fillStyle = color;
  context.fillRect(0, 0, 1, 1);
  const [red, green, blue] = context.getImageData(0, 0, 1, 1).data;
  return `rgb(${red}, ${green}, ${blue})`;
}

/** The active theme's colours, read from an element styled with its tokens. */
function themeColors(parent: HTMLElement) {
  const probe = document.createElement("div");
  probe.className = "bg-card text-foreground";
  parent.appendChild(probe);
  const { color, backgroundColor } = getComputedStyle(probe);
  probe.remove();
  return { foreground: toRgb(color), raised: toRgb(backgroundColor) };
}

type TreeView = {
  showNeighbours: boolean;
  showCallers: boolean;
  collapsed: readonly number[];
};

/** Rows left once neighbours and folded branches are taken out. */
function visibleRows(graph: FlowGraph, view: TreeView) {
  const collapsed = new Set(view.collapsed);
  const hiddenBelow = new Map<number, number>();
  const foldedBy = new Map<number, number>();
  const visible = new Set<number>();
  const rows = graph.rows.filter((row) => {
    if (!view.showNeighbours && row.neighbour) return false;
    if (row.parent !== null) {
      const folder = collapsed.has(row.parent) ? row.parent : foldedBy.get(row.parent);
      if (folder !== undefined && !(collapsed.has(row.parent) && !visible.has(row.parent))) {
        foldedBy.set(row.key, folder);
        hiddenBelow.set(folder, (hiddenBelow.get(folder) ?? 0) + 1);
        return false;
      }
      if (!visible.has(row.parent)) return false;
    }
    visible.add(row.key);
    return true;
  });
  return { rows, hiddenBelow, keys: visible };
}

function elements(graph: FlowGraph, view: TreeView) {
  const { rows, hiddenBelow, keys } = visibleRows(graph, view);
  const elementOf = new Map<string, string>();
  for (const row of rows) {
    if (!elementOf.has(row.id)) elementOf.set(row.id, `n${row.key}`);
  }
  const nodes = rows.map((row) => {
    const node = graph.nodes[row.id];
    const folded = hiddenBelow.get(row.key);
    const marks =
      (row.repeat ? " ↺" : "") + (row.cut ? " …" : "") + (folded ? ` ▸${folded}` : "");
    return {
      data: {
        id: `n${row.key}`,
        key: row.key,
        symbol: row.id,
        label: node.label + marks,
        baseLabel: node.label + marks,
        status: node.status,
        repeat: row.repeat ? 1 : 0,
      },
    };
  });
  const edges = rows
    .filter((row) => row.parent !== null && keys.has(row.parent))
    .map((row) => ({
      data: {
        id: `e${row.key}`,
        source: `n${row.parent}`,
        target: `n${row.key}`,
        kind: row.kind,
        edge: row.edge,
      },
    }));
  if (!view.showCallers) return [...nodes, ...edges];

  const callerNodes: ElementInput[] = [];
  const callerEdges: ElementInput[] = [];
  for (const caller of graph.callers) {
    if (!elementOf.has(caller.id)) {
      const id = `c${callerNodes.length}`;
      elementOf.set(caller.id, id);
      const node = graph.nodes[caller.id];
      callerNodes.push({
        data: { id, symbol: caller.id, label: node.label, status: node.status, caller: 1 },
      });
    }
  }
  graph.callers.forEach((caller, index) => {
    const source = elementOf.get(caller.id);
    const target = elementOf.get(caller.target);
    if (source && target) {
      callerEdges.push({ data: { id: `ce${index}`, source, target, kind: "caller" } });
    }
  });
  Object.entries(graph.more_callers).forEach(([id, count], index) => {
    const target = elementOf.get(id);
    if (!target) return;
    callerNodes.push({
      data: { id: `m${index}`, label: `+${count} more`, status: "unchanged", more: 1 },
    });
    callerEdges.push({
      data: { id: `me${index}`, source: `m${index}`, target, kind: "caller" },
    });
  });
  return [...nodes, ...edges, ...callerNodes, ...callerEdges];
}

function layOut(cy: cytoscape.Core): void {
  cy.layout({
    name: "dagre",
    rankDir: "TB",
    nodeSep: 18,
    rankSep: 42,
    fit: true,
    padding: 24,
  } as cytoscape.LayoutOptions).run();
  if (cy.nodes().empty()) return;
  // Big trees stay readable: keep the text legible and start at the top, then pan.
  const box = cy.elements().boundingBox();
  const zoom = Math.min(Math.max(cy.zoom(), MIN_START_ZOOM), MAX_START_ZOOM);
  cy.zoom(zoom);
  const fits = box.w * zoom <= cy.width();
  const x = fits
    ? (cy.width() - box.w * zoom) / 2 - box.x1 * zoom
    : cy.width() / 2 - cy.nodes().first().position("x") * zoom;
  cy.pan({ x, y: 24 - box.y1 * zoom });
}

export function FlowTree({
  graph,
  view,
  selectedId,
  selectedKey,
  reviewedIds,
  commentCounts,
  writingDescriptions,
  onlyNew,
  splitOf,
  selectMode,
  fitRequest,
  undoMoveRequest,
  resetLayoutRequest,
  onMoveCount,
  viewport,
  onViewport,
  onSelect,
  onDeselect,
  onOpen,
}: {
  graph: FlowGraph;
  view: TreeView;
  /** Null when nothing is highlighted. */
  selectedId: string | null;
  selectedKey: number | null;
  reviewedIds: ReadonlySet<string>;
  /** Unsent review comments per function, shown on its node. */
  commentCounts: ReadonlyMap<string, number>;
  writingDescriptions: boolean;
  /** Fade everything that is not new since the last push. */
  onlyNew: boolean;
  /** Proposed PR index per function, to colour the tree. Null shows no split. */
  splitOf: ReadonlyMap<string, number> | null;
  /** Dragging on empty space draws a box that selects nodes, instead of panning. */
  selectMode: boolean;
  fitRequest: number;
  undoMoveRequest: number;
  resetLayoutRequest: number;
  /** How many dragged nodes can be put back. */
  onMoveCount: (count: number) => void;
  /** Where the user left the tree. Null starts from the default position. */
  viewport: Viewport | null;
  onViewport: (viewport: Viewport) => void;
  onSelect: (id: string, key: number | null) => void;
  onDeselect: () => void;
  onOpen: () => void;
}) {
  const instance = useRef<cytoscape.Core | null>(null);
  const moves = useRef<Move[]>([]);
  const setMoves = useCallback(
    (next: Move[]) => {
      moves.current = next;
      onMoveCount(next.length);
    },
    [onMoveCount],
  );
  const undoMove = useCallback(() => {
    const cy = instance.current;
    const move = moves.current[moves.current.length - 1];
    if (!cy || !move) return false;
    for (const node of move) cy.getElementById(node.id).position(node.from);
    setMoves(moves.current.slice(0, -1));
    return true;
  }, [setMoves]);
  const container = useRef<HTMLDivElement>(null);
  const tip = useRef<HTMLDivElement>(null);
  // Cytoscape handlers live as long as the instance, so they read the latest props.
  const latest = useRef({
    writingDescriptions,
    graph,
    viewport,
    selectedKey,
    onViewport,
    onSelect,
    onDeselect,
    onOpen,
  });
  latest.current = {
    writingDescriptions,
    graph,
    viewport,
    selectedKey,
    onViewport,
    onSelect,
    onDeselect,
    onOpen,
  };

  useEffect(() => {
    if (container.current === null) return;
    const { foreground, raised } = themeColors(container.current);
    const cy = cytoscape({
      container: container.current,
      wheelSensitivity: 0.3,
      // Shift-drag on empty space draws a box that selects several nodes.
      boxSelectionEnabled: true,
      selectionType: "single",
      style: [
        {
          selector: "node",
          style: {
            label: "data(label)",
            "font-size": 11,
            "font-family": "ui-monospace, Menlo, monospace",
            color: foreground,
            "background-color": raised,
            shape: "round-rectangle",
            width: "label",
            height: "label",
            padding: "8px",
            "text-valign": "center",
            "text-halign": "center",
            "text-wrap": "wrap",
            "text-max-width": "170px",
            "text-overflow-wrap": "anywhere",
            "border-width": 2,
            "border-color": (node: cytoscape.NodeSingular) =>
              STATUS_COLORS[node.data("status")],
          },
        },
        { selector: 'node[status = "removed"]', style: { "border-style": "dashed" } },
        {
          selector: 'node[status = "unchanged"]',
          style: { color: "#8b949e", "border-width": 1 },
        },
        {
          selector: "node[repeat = 1]",
          style: { "border-style": "dotted", opacity: 0.8 },
        },
        {
          selector: "node.same",
          style: { "underlay-color": "#6ea8fe", "underlay-opacity": 0.18, "underlay-padding": 5 },
        },
        {
          selector: "node.picked",
          style: { "underlay-color": "#6ea8fe", "underlay-opacity": 0.4, "underlay-padding": 6 },
        },
        {
          selector: "edge",
          style: {
            width: 1.5,
            "line-color": "#6e7681",
            "target-arrow-color": "#6e7681",
            "target-arrow-shape": "triangle",
            "curve-style": "taxi",
            "taxi-direction": "downward",
            // A fixed turn gives a parent's arrows one shared line, whatever the
            // child heights. The node borders already show what was added.
            "taxi-turn": "16px",
            "taxi-turn-min-distance": "4px",
            "arrow-scale": 0.8,
          },
        },
        {
          selector: 'edge[edge = "removed"]',
          style: {
            "line-color": "#f85149",
            "target-arrow-color": "#f85149",
            "line-style": "dashed",
          },
        },
        {
          selector:
            'edge[kind = "ref"], edge[kind = "const"], edge[kind = "member"], edge[kind = "override"]',
          style: { "line-style": "dotted" },
        },
        {
          selector: "node[?caller], node[?more]",
          style: { "border-style": "dashed", "border-color": "#8957e5", "border-width": 1.5 },
        },
        { selector: "node[?more]", style: { color: "#8b949e", "font-style": "italic" } },
        { selector: "node.reviewed", style: { opacity: 0.45 } },
        {
          selector: "node.new",
          style: {
            "outline-color": NEW_COLOR,
            "outline-width": 2,
            "outline-offset": 3,
            "outline-style": "solid",
          },
        },
        { selector: "node.faded", style: { opacity: 0.2 } },
        {
          selector: "node.grouped",
          style: { "overlay-color": "#2f81f7", "overlay-opacity": 0.22, "overlay-padding": 4 },
        },
        { selector: "edge.faded", style: { opacity: 0.2 } },
        {
          selector: 'edge[kind = "task"]',
          style: {
            "line-color": "#0891b2",
            "target-arrow-color": "#0891b2",
            "line-style": "dashed",
            "line-dash-pattern": [2, 4],
            "target-arrow-shape": "diamond",
          },
        },
        {
          selector: 'edge[kind = "caller"]',
          style: {
            "line-color": "#8957e5",
            "target-arrow-color": "#8957e5",
            "line-style": "dashed",
          },
        },
        {
          selector: "edge.lit",
          style: {
            width: 3,
            "line-color": "#2f81f7",
            "target-arrow-color": "#2f81f7",
            "z-index": 10,
          },
        },
      ] as cytoscape.StylesheetJson,
    });
    const hideTip = () => {
      if (tip.current) tip.current.hidden = true;
    };
    cy.on("mouseover", "node", (event) => {
      const element = tip.current;
      const { graph } = latest.current;
      const symbol: string | undefined = event.target.data("symbol");
      const node = symbol ? graph.nodes[symbol] : undefined;
      if (!element || !symbol || !node) return;
      const note = graph.descriptions.notes[symbol];
      const where = document.createElement("div");
      where.className = "text-muted-foreground";
      where.textContent =
        `${node.file}:${node.line}` +
        (node.status === "unchanged" ? "" : ` · ${node.status} +${node.added} −${node.removed}`);
      const text = document.createElement("div");
      if (note) {
        text.textContent = note.text;
      } else if (node.status !== "unchanged") {
        text.className = "text-muted-foreground italic";
        text.textContent = latest.current.writingDescriptions
          ? "Writing its description…"
          : "No description yet. Press describe at the top to write it.";
      }
      const fresh = document.createElement("div");
      fresh.style.color = NEW_COLOR;
      fresh.textContent = node.new ? "New since your last push" : "";
      element.replaceChildren(
        ...(text.textContent ? [text] : []),
        where,
        ...(fresh.textContent ? [fresh] : []),
      );
      element.hidden = false;
      const box = event.target.renderedBoundingBox();
      const gap = 6;
      const below = box.y2 + gap;
      element.style.left = `${Math.max(gap, Math.min(box.x1, cy.width() - element.offsetWidth - gap))}px`;
      element.style.top = `${
        below + element.offsetHeight > cy.height() ? box.y1 - element.offsetHeight - gap : below
      }px`;
    });
    cy.on("mouseout grab", "node", hideTip);
    cy.on("pan zoom", hideTip);
    cy.on("tap", "node", (event) => {
      const symbol: string | undefined = event.target.data("symbol");
      if (symbol) latest.current.onSelect(symbol, event.target.data("key") ?? null);
    });
    cy.on("tap", (event) => {
      if (event.target === cy) latest.current.onDeselect();
    });
    // Dragging a node moves its branch, or every selected node when several are selected.
    // Option-drag moves just the one node.
    let drag: {
      primary: string;
      before: Move;
      followers: cytoscape.NodeCollection;
      last: { x: number; y: number };
    } | null = null;
    cy.on("grabon", "node", (event) => {
      const node = event.target as cytoscape.NodeSingular;
      const selected = cy.nodes(":selected");
      const asGroup = node.selected() && selected.length > 1;
      const alone = (event.originalEvent as MouseEvent | undefined)?.altKey === true;
      const followers =
        asGroup || alone ? cy.collection() : node.successors("node").difference(node);
      const moving = asGroup ? selected : node.union(followers);
      drag = {
        primary: node.id(),
        before: moving.map((each) => ({ id: each.id(), from: { ...each.position() } })),
        followers,
        last: { ...node.position() },
      };
    });
    cy.on("drag", "node", (event) => {
      if (!drag || event.target.id() !== drag.primary) return;
      const at = event.target.position();
      const shift = { x: at.x - drag.last.x, y: at.y - drag.last.y };
      drag.last = { ...at };
      if (shift.x !== 0 || shift.y !== 0) drag.followers.shift(shift);
    });
    cy.on("freeon", "node", () => {
      if (!drag) return;
      const moved = drag.before.some(({ id, from }) => {
        const at = cy.getElementById(id).position();
        return at.x !== from.x || at.y !== from.y;
      });
      if (moved) setMoves([...moves.current, drag.before]);
      drag = null;
    });
    cy.on("select unselect", "node", () => {
      const selected = cy.nodes(":selected");
      cy.nodes().removeClass("grouped");
      if (selected.length > 1) selected.addClass("grouped");
    });
    cy.on("dbltap", "node", (event) => {
      const symbol: string | undefined = event.target.data("symbol");
      if (symbol) latest.current.onOpen();
    });
    instance.current = cy;
    // BB's right panel opening or closing resizes this page.
    let width = container.current.clientWidth;
    const observer = new ResizeObserver(([entry]) => {
      cy.resize();
      const picked = cy.nodes(".picked");
      if (entry.contentRect.width !== width && picked.nonempty()) cy.center(picked);
      width = entry.contentRect.width;
    });
    observer.observe(container.current);
    return () => {
      observer.disconnect();
      latest.current.onViewport({ zoom: cy.zoom(), pan: cy.pan() });
      instance.current = null;
      cy.destroy();
    };
  }, []);

  // Folding or new notes only move things around: keep the tree where it is, and
  // the node you clicked under the pointer.
  const drawn = useRef<{ rows: string; showNeighbours: boolean; showCallers: boolean } | null>(
    null,
  );
  useEffect(() => {
    const cy = instance.current;
    if (!cy) return;
    const rows = JSON.stringify(graph.rows);
    const previous = drawn.current;
    const sameTree =
      previous?.rows === rows &&
      previous.showNeighbours === view.showNeighbours &&
      previous.showCallers === view.showCallers;
    const zoom = cy.zoom();
    const pan = { ...cy.pan() };
    const anchorId = `n${latest.current.selectedKey}`;
    const anchorBefore = sameTree ? cy.getElementById(anchorId).renderedPosition() : undefined;
    cy.elements().remove();
    cy.add(elements(graph, view));
    layOut(cy);
    setMoves([]);
    drawn.current = {
      rows,
      showNeighbours: view.showNeighbours,
      showCallers: view.showCallers,
    };
    const saved = latest.current.viewport;
    if (sameTree) {
      cy.zoom(zoom);
      const anchor = cy.getElementById(anchorId);
      if (anchorBefore && anchor.nonempty()) {
        const at = anchor.position();
        cy.pan({ x: anchorBefore.x - at.x * zoom, y: anchorBefore.y - at.y * zoom });
      } else {
        cy.pan(pan);
      }
    } else if (saved !== null) {
      cy.viewport(saved);
    }
  }, [graph, view, setMoves]);

  useEffect(() => {
    const cy = instance.current;
    if (!cy) return;
    cy.nodes().removeClass("same picked");
    cy.edges().removeClass("lit");
    if (selectedId === null) return;
    const copies = cy.nodes().filter((node) => node.data("symbol") === selectedId);
    copies.addClass("same");
    const clicked = cy.getElementById(`n${selectedKey}`);
    const picked = (clicked.nonempty() ? clicked : copies.first()) as cytoscape.NodeCollection;
    picked.addClass("picked");
    // How the code got here, and what it calls next.
    picked.predecessors("edge").addClass("lit");
    picked.outgoers("edge").addClass("lit");
  }, [selectedId, selectedKey, graph, view]);

  useEffect(() => {
    instance.current?.nodes().forEach((node) => {
      node.toggleClass("reviewed", reviewedIds.has(node.data("symbol")));
    });
  }, [reviewedIds, graph, view]);

  useEffect(() => {
    instance.current?.nodes("[baseLabel]").forEach((node) => {
      const count = commentCounts.get(node.data("symbol"));
      node.data("label", node.data("baseLabel") + (count ? ` ✎${count}` : ""));
    });
  }, [commentCounts, graph, view]);

  useEffect(() => {
    instance.current?.nodes().forEach((node) => {
      const isNew = graph.nodes[node.data("symbol")]?.new === true;
      node.toggleClass("new", isNew);
      node.toggleClass("faded", onlyNew && !isNew);
    });
    instance.current?.edges().forEach((edge) => {
      edge.toggleClass("faded", onlyNew && !edge.target().hasClass("new"));
    });
  }, [onlyNew, graph, view]);

  useEffect(() => {
    instance.current?.nodes().forEach((node) => {
      const index = splitOf?.get(node.data("symbol"));
      if (index === undefined) {
        node.removeStyle("background-color background-opacity");
      } else {
        node.style({
          "background-color": SPLIT_COLORS[index % SPLIT_COLORS.length],
          "background-opacity": 0.35,
        });
      }
    });
  }, [splitOf, graph, view]);

  useEffect(() => {
    if (fitRequest > 0) instance.current?.fit(undefined, 24);
  }, [fitRequest]);

  // In select mode, dragging on empty space draws the box. Holding Space pans instead,
  // and Escape clears the selection.
  useEffect(() => {
    const cy = instance.current;
    const element = container.current;
    if (!cy || !element) return;
    cy.userPanningEnabled(!selectMode);
    element.style.cursor = selectMode ? "crosshair" : "";
    if (!selectMode) return;
    const typing = (event: KeyboardEvent) =>
      (event.target as HTMLElement | null)?.closest("input, textarea, [contenteditable='true']");
    const onDown = (event: KeyboardEvent) => {
      if (typing(event)) return;
      if (event.key === "Escape") cy.nodes().unselect();
      if (event.key === " " && !event.repeat) {
        event.preventDefault();
        cy.userPanningEnabled(true);
        element.style.cursor = "grab";
      }
    };
    const onUp = (event: KeyboardEvent) => {
      if (event.key !== " ") return;
      cy.userPanningEnabled(false);
      element.style.cursor = "crosshair";
    };
    window.addEventListener("keydown", onDown);
    window.addEventListener("keyup", onUp);
    return () => {
      window.removeEventListener("keydown", onDown);
      window.removeEventListener("keyup", onUp);
      cy.userPanningEnabled(true);
      element.style.cursor = "";
    };
  }, [selectMode]);

  useEffect(() => {
    if (undoMoveRequest > 0) undoMove();
  }, [undoMoveRequest, undoMove]);

  useEffect(() => {
    const cy = instance.current;
    if (resetLayoutRequest === 0 || !cy) return;
    layOut(cy);
    setMoves([]);
  }, [resetLayoutRequest, setMoves]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== "z" || !(event.metaKey || event.ctrlKey) || event.shiftKey) {
        return;
      }
      // Typing keeps its own undo.
      const target = event.target as HTMLElement | null;
      if (target?.closest("input, textarea, [contenteditable='true']")) return;
      if (undoMove()) event.preventDefault();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [undoMove]);

  return (
    <div className="relative h-full min-h-0 w-full overflow-hidden">
      <div ref={container} className="h-full w-full" />
      <div
        ref={tip}
        hidden
        role="tooltip"
        className="pointer-events-none absolute z-10 max-w-xs rounded-md border border-border bg-popover px-2 py-1 text-xs text-popover-foreground shadow-md"
      />
    </div>
  );
}
