// Flow Explorer frontend: a page with the call tree, a right-panel tab with the
// selected function's changes, and a button in the thread header that opens the page
// for that thread's folder.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, RefObject } from "react";
import {
  Markdown,
  definePluginApp,
  experimental_THREAD_ACTION_GROUPS as THREAD_ACTION_GROUPS,
  experimental_Diff as Diff,
  experimental_FileLink as FileLink,
  experimental_SourceCode as SourceCode,
  experimental_useAppPanel as useAppPanel,
  useBbNavigate,
  useRealtime,
  useRpc,
} from "@get-bb/plugin-sdk/app";
import type { FlowGraph, FlowNode, FlowRow, rpcContract } from "./server";
// The server module cannot be imported at runtime here, so its channel name is repeated.
const DESCRIPTIONS_READY = "descriptions-ready";
import { FlowTree, NEW_COLOR, SPLIT_COLORS, STATUS_COLORS } from "./flow-tree";
import {
  addToReview,
  answerQuestion,
  askQuestion,
  clearConversation,
  clearDraft,
  clearHighlight,
  editPendingComment,
  finishReview,
  removeFromReview,
  setDraftBody,
  setDraftLines,
  setReviewEvent,
  setReviewSummary,
  lastSubPath,
  loadFlow,
  saveViewport,
  selectSymbol,
  setEditUndo,
  setCollapsed,
  setReviewed,
  setShowWholeFile,
  setShowCallers,
  setShowNeighbours,
  toggleCollapsed,
  useFlowState,
} from "./flow-store";
import type {
  AskTurn,
  FlowRequest,
  PendingComment,
  PickedLines,
  ReviewEvent,
  Reviewed,
  Run,
} from "./flow-store";
import { widenPatch } from "./widen-patch";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icon";
import { Input } from "@/components/ui/input";

const PANEL_PATH = "flow";
const CONTEXT_STEP = 5;
const MAX_ASK_DIFF_LINES = 200;
const MAX_CHANGE_DIFF_LINES = 80;
const MAX_CHANGE_CONTEXT_CHARS = 150_000;
/** The conversation about the whole change, next to the ones about each function. */
const CHANGE_CONVERSATION = "::change";
const CHANGES_TAB = {
  id: "changes",
  context: { kind: "nav-panel", panelId: "flow" },
  availability: "fixed",
} as const;
const SPLIT_TAB = {
  id: "split",
  context: { kind: "nav-panel", panelId: "flow" },
  availability: "fixed",
} as const;
const REVIEW_TAB = {
  id: "review",
  context: { kind: "nav-panel", panelId: "flow" },
  availability: "fixed",
} as const;

/** The page's URL says what to show: `run/<target>` or `thread/<id>`. */
function parseSubPath(subPath: string): FlowRequest | null {
  if (subPath.startsWith("thread/")) return { threadId: subPath.slice(7) };
  if (!subPath.startsWith("run/")) return null;
  // BB encodes the sub-path again on navigation and hands it back still encoded,
  // while a pasted link is encoded once, so decode until it stops changing.
  let target = subPath.slice(4);
  for (let round = 0; round < 3; round += 1) {
    try {
      const decoded = decodeURIComponent(target);
      if (decoded === target) break;
      target = decoded;
    } catch {
      break;
    }
  }
  return { target };
}

/** Reviews are remembered per PR, or per folder for local work. */
function reviewKeyOf(graph: FlowGraph): string {
  return graph.source.url ?? graph.source.root;
}

/** Functions still ticked: a tick stops counting once the function changes. */
function reviewedIdsOf(graph: FlowGraph, reviewed: Reviewed): Set<string> {
  return new Set(
    Object.keys(reviewed).filter((id) => graph.nodes[id]?.digest === reviewed[id]),
  );
}

/** One stable address per request, however often BB has re-encoded the URL. */
function subPathFor(request: FlowRequest): string {
  return "target" in request
    ? `run/${encodeURIComponent(request.target)}`
    : `thread/${request.threadId}`;
}

/** Rebuilds the two file sides the CLI describes, so the diff can expand context. */
function fullFileContents(graph: FlowGraph, node: FlowNode) {
  const view = node.view;
  if (view?.kind !== "diff") return undefined;
  const text = graph.files[node.file]?.[view.text];
  if (text === undefined) return undefined;
  const lines = text.split("\n");
  const edited = [
    ...lines.slice(0, view.start),
    ...view.replacement,
    ...lines.slice(view.end),
  ].join("\n");
  const [oldText, newText] = view.edit_side === "old" ? [edited, text] : [text, edited];
  return {
    old: { path: node.file, content: oldText },
    new: { path: node.file, content: newText },
  };
}

/** The file's text and this function's lines in it, when the file can be shown. */
function wholeFileOf(graph: FlowGraph, node: FlowNode) {
  const text = graph.files[node.file]?.head;
  const view = node.view;
  if (text === undefined || view === null || node.status === "removed") return null;
  return view.kind === "source"
    ? { text, start: view.start, end: view.end }
    : { text, start: view.start + 1, end: view.end };
}

function NodeCode({
  graph,
  node,
  wholeFile,
  extraContext,
  collapseRequest,
}: {
  graph: FlowGraph;
  node: FlowNode;
  wholeFile: boolean;
  extraContext: number;
  collapseRequest: number;
}) {
  const view = node.view;
  const file = wholeFile ? wholeFileOf(graph, node) : null;
  if (file !== null) {
    return (
      <SourceCode
        content={file.text}
        path={node.file}
        overflow="scroll"
        highlightedLines={{ start: file.start, end: file.end }}
      />
    );
  }
  if (view?.kind === "diff") {
    const sides = fullFileContents(graph, node);
    return (
      <Diff
        // BB's diff can expand lines but not fold them, so a fresh one folds them all.
        key={`${collapseRequest}:${extraContext}`}
        patch={sides ? widenPatch(view.patch, sides.new.content, extraContext) : view.patch}
        path={node.file}
        overflow="scroll"
        experimental_fullFileContents={sides}
      />
    );
  }
  const text = graph.files[node.file]?.head;
  if (view?.kind === "source" && text !== undefined) {
    return (
      <SourceCode
        content={text}
        path={node.file}
        overflow="scroll"
        highlightedLines={{ start: view.start, end: view.end }}
      />
    );
  }
  return (
    <pre className="overflow-auto p-3 font-mono text-xs">
      {node.diff.join("\n")}
    </pre>
  );
}

/** What the agent is told about the function before the question. */
function askContext(run: Run, node: FlowNode): string {
  const { source } = run.graph;
  const lines = node.diff.slice(0, MAX_ASK_DIFF_LINES);
  const cut = node.diff.length > lines.length ? "\n(cut here, read the file for the rest)" : "";
  return [
    `The question is about \`${node.qual}\` in \`${node.file}\`, line ${node.line}. Its status is: ${node.status}.`,
    `Change: ${source.url ?? source.label}, compared with ${source.base}.`,
    "Its diff:",
    "```diff",
    lines.join("\n") + cut,
    "```",
  ].join("\n");
}

/** Everything the change did, for a question about the whole change. */
function changeContext(run: Run): string {
  const { graph } = run;
  const { source } = graph;
  const depth = new Map<number, number>();
  const outline: string[] = [];
  for (const row of graph.rows) {
    if (row.neighbour) continue;
    const level = row.parent === null ? 0 : (depth.get(row.parent) ?? 0) + 1;
    depth.set(row.key, level);
    const node = graph.nodes[row.id];
    outline.push(`${"  ".repeat(level)}${node.qual} [${node.status}]`);
  }
  const parts = [
    `The question is about the whole change: ${source.url ?? source.label}, compared with ${source.base}.`,
    `Description from its author:\n${source.description || "(none)"}`,
    ...(graph.descriptions.summary ? [`Summary: ${graph.descriptions.summary}`] : []),
    `Call tree of the changed code, indented by who calls whom:\n${outline.join("\n") || "(none)"}`,
  ];
  const ids = [
    ...new Set(graph.rows.map((row) => row.id).filter((id) => graph.nodes[id].status !== "unchanged")),
    ...graph.test_files,
    ...graph.other_files,
  ];
  let used = parts.join("\n\n").length;
  const left: string[] = [];
  for (const id of ids) {
    const node = graph.nodes[id];
    const lines = node.diff.slice(0, MAX_CHANGE_DIFF_LINES);
    const cut = node.diff.length > lines.length ? "\n(cut here, read the file for the rest)" : "";
    const section = `${node.qual} in ${node.file}, line ${node.line} [${node.status}]:\n\`\`\`diff\n${lines.join("\n")}${cut}\n\`\`\``;
    if (used + section.length > MAX_CHANGE_CONTEXT_CHARS) {
      left.push(`${node.qual} in ${node.file}`);
      continue;
    }
    used += section.length;
    parts.push(section);
  }
  if (left.length) parts.push(`Diffs left out for length, read these files:\n${left.join("\n")}`);
  return parts.join("\n\n");
}

/** Questions about a function, a file or the whole change, answered right here by an agent. */
function AskBox({
  run,
  conversationId,
  subject,
  context,
  answers = { key: ANSWERS_HEIGHT_KEY, height: DEFAULT_ANSWERS_HEIGHT },
  className = "border-b border-border px-4 py-2",
}: {
  run: Run;
  /** Keeps each function's questions, and the whole change's, apart. */
  conversationId: string;
  subject: string;
  context: () => string;
  /** Where the answers' height is remembered, and its first value. */
  answers?: { key: string; height: number };
  className?: string;
}) {
  const rpc = useRpc<typeof rpcContract>();
  const { conversations } = useFlowState();
  const turns = conversations[conversationId] ?? [];
  const waiting = turns.some((turn) => turn.answer === null && turn.error === null);
  const [question, setQuestion] = useState("");
  const questionBox = useRef<HTMLTextAreaElement>(null);
  const [allowEdits, setAllowEdits] = useState(false);
  const { source } = run.graph;
  // A PR is a copy made for reading, so only a local folder can be changed.
  const canEdit = source.kind === "local";
  const editing = canEdit && allowEdits;
  const end = useRef<HTMLDivElement>(null);
  const [answersHeight, setAnswersHeight] = useState(() =>
    Number(localStorage.getItem(answers.key)) || answers.height,
  );

  /** Drags the line under the answers, giving the rest of the height to the code. */
  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = answersHeight;
    let height = startHeight;
    const onMove = (move: PointerEvent) => {
      height = Math.min(Math.max(startHeight + move.clientY - startY, 60), window.innerHeight - 160);
      setAnswersHeight(height);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      localStorage.setItem(answers.key, String(Math.round(height)));
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  };

  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, [turns.length, waiting]);

  // Grows with the question, up to a few lines, then scrolls.
  useEffect(() => {
    const box = questionBox.current;
    if (!box) return;
    box.style.height = "auto";
    box.style.height = `${Math.min(box.scrollHeight, MAX_QUESTION_HEIGHT)}px`;
  }, [question]);

  const ask = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const text = question.trim();
    if (text === "" || waiting) return;
    const history = turns
      .filter((turn) => turn.answer !== null)
      .map((turn) => ({ question: turn.question, answer: turn.answer ?? "" }));
    const index = askQuestion(conversationId, text);
    setQuestion("");
    rpc
      .call("ask_question", {
        root: run.graph.source.root,
        context: context(),
        history,
        question: text,
        allowEdits: editing,
      })
      .then(
        (result) => answerQuestion(conversationId, index, result),
        (cause: unknown) =>
          answerQuestion(conversationId, index, {
            error: cause instanceof Error ? cause.message : String(cause),
          }),
      );
  };

  return (
    // When space runs out, the answers scroll and the question box stays in view.
    <div className={`flex min-h-0 flex-col ${className}`}>
      {turns.length === 0 ? null : (
        <div
          className="min-h-0 shrink space-y-3 overflow-auto text-sm"
          style={{ maxHeight: answersHeight }}
        >
          {turns.map((turn, index) => (
            <div key={index} className="space-y-1">
              <div className="rounded-md border-l-2 border-primary bg-accent px-2 py-1">
                <div className="text-xs text-muted-foreground">You asked</div>
                <p className="whitespace-pre-wrap font-medium">{turn.question}</p>
              </div>
              {turn.answer !== null ? (
                <>
                  <Markdown content={turn.answer} />
                  {turn.edit ? <EditedFiles nodeId={conversationId} index={index} turn={turn} /> : null}
                </>
              ) : turn.error !== null ? (
                <p className="text-destructive">{turn.error}</p>
              ) : (
                <p className="text-muted-foreground">Working…</p>
              )}
            </div>
          ))}
          <div ref={end} />
        </div>
      )}
      {turns.length === 0 ? null : (
        <div
          role="separator"
          aria-orientation="horizontal"
          aria-label="Drag to resize the answers"
          title="Drag to resize"
          onPointerDown={startResize}
          className="my-1 flex h-3 shrink-0 cursor-row-resize items-center justify-center"
        >
          <span className="h-1 w-10 rounded-full bg-border" />
        </div>
      )}
      <form onSubmit={ask} className="flex shrink-0 items-end gap-2">
        <textarea
          ref={questionBox}
          rows={1}
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            // Enter sends. Shift+Enter, or Enter while composing an accented letter, does not.
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            event.currentTarget.form?.requestSubmit();
          }}
          className="min-h-8 w-full resize-none rounded-md border border-input bg-transparent px-3 py-1.5 text-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          placeholder={
            editing
              ? "Ask the agent to change something"
              : turns.length
                ? "Ask a follow-up"
                : `Ask an agent about this ${subject}`
          }
          aria-label="Ask an agent about this code"
        />
        {canEdit ? (
          <label
            className="flex shrink-0 cursor-pointer select-none items-center gap-1 text-xs"
            title={`The agent may change files in ${source.root}. You can undo each change.`}
          >
            <input
              type="checkbox"
              checked={allowEdits}
              onChange={(event) => setAllowEdits(event.target.checked)}
            />
            allow edits
          </label>
        ) : null}
        <Button
          type="submit"
          size="sm"
          variant="secondary"
          disabled={question.trim() === "" || waiting}
        >
          Ask
        </Button>
        {turns.length > 0 && !waiting ? (
          <Button size="sm" variant="ghost" type="button" onClick={() => clearConversation(conversationId)}>
            Clear
          </Button>
        ) : null}
      </form>
      {editing ? (
        <p className="mt-1 text-xs text-muted-foreground">
          Edits go to {source.checkout === "main" ? "your main checkout" : `this ${source.checkout_label}`}
          , {source.root}.
        </p>
      ) : null}
    </div>
  );
}

/** What the agent changed, with an undo. */
function EditedFiles({ nodeId, index, turn }: { nodeId: string; index: number; turn: AskTurn }) {
  const rpc = useRpc<typeof rpcContract>();
  const { edit, undo } = turn;
  if (!edit) return null;
  const undoIt = () => {
    setEditUndo(nodeId, index, { state: "working" });
    rpc.call("undo_edit", { id: edit.id }).then(
      (result) => setEditUndo(nodeId, index, { state: "done", ...result }),
      (cause: unknown) =>
        setEditUndo(nodeId, index, {
          state: "failed",
          error: cause instanceof Error ? cause.message : String(cause),
        }),
    );
  };
  return (
    <div className="mt-1 rounded border border-border p-2 text-xs">
      <p className="font-medium">Changed {edit.files.length === 1 ? "1 file" : `${edit.files.length} files`}</p>
      <ul className="font-mono">
        {edit.files.map((file) => (
          <li key={file.path}>
            {file.path} <span className="text-muted-foreground">({file.status})</span>
          </li>
        ))}
      </ul>
      {undo?.state === "done" ? (
        <p className="mt-1 text-muted-foreground">
          {undo.skipped.length === 0
            ? "Undone."
            : `Undone, except ${undo.skipped.join(", ")}: changed again since, so left as it is.`}
        </p>
      ) : (
        <div className="mt-1 flex items-center gap-2">
          <Button size="sm" variant="ghost" disabled={undo?.state === "working"} onClick={undoIt}>
            Undo
          </Button>
          <span className="text-muted-foreground">
            {undo?.state === "failed" ? undo.error : "Press Run to see it in the tree."}
          </span>
        </div>
      )}
    </div>
  );
}

const DOUBLE_CLICK_MS = 250;
/** The comment box's choice for a comment on the file as a whole. */
const WHOLE_FILE = -2;
const MAX_QUESTION_HEIGHT = 160;
const ANSWERS_HEIGHT_KEY = "flow-explorer:answers-height";
const DEFAULT_ANSWERS_HEIGHT = 288;
// Above the tree, so it starts small to leave the tree room.
const CHANGE_ANSWERS = { key: "flow-explorer:change-answers-height", height: 160 };
const CHANGE_ASK_OPEN_KEY = "flow-explorer:change-ask-open";
const FILES_HEIGHT_KEY = "flow-explorer:files-height";
const DETAILS_CLOSED_KEY = "flow-explorer:details-closed";
const DEFAULT_FILES_HEIGHT = 220;
const PENDING_LINE_STYLE = "inset 3px 0 0 #d29922, inset 0 0 0 999px rgba(210, 153, 34, 0.14)";
const PICKED_LINE_STYLE = "inset 3px 0 0 #2f81f7, inset 0 0 0 999px rgba(47, 129, 247, 0.18)";

/** The element under a point and its ancestors, looking inside shadow roots. */
function pathAtPoint(x: number, y: number): EventTarget[] {
  let element = document.elementFromPoint(x, y);
  while (element?.shadowRoot) {
    const inner = element.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === element) break;
    element = inner;
  }
  const path: EventTarget[] = [];
  for (let at = element; at; at = at.parentElement) path.push(at);
  return path;
}

function linesLabel(picked: PickedLines): string {
  const numbers = picked.start === picked.end ? `line ${picked.start}` : `lines ${picked.start}–${picked.end}`;
  return picked.side === "LEFT" ? `old ${numbers}` : numbers;
}

type DiffRow = { line: number; side: "LEFT" | "RIGHT"; inGutter: boolean };

function rowAt(path: EventTarget[]): DiffRow | null {
  for (const target of path) {
    if (!(target instanceof Element)) continue;
    const number = target.getAttribute("data-column-number");
    const value = number ?? target.getAttribute("data-line");
    if (value) {
      const type = target.getAttribute("data-line-type") ?? "";
      return {
        line: Number(value),
        side: type.includes("deletion") ? "LEFT" : "RIGHT",
        inGutter: number !== null,
      };
    }
  }
  return null;
}

function shadowRootsIn(root: ParentNode): ShadowRoot[] {
  const found: ShadowRoot[] = [];
  for (const node of Array.from(root.querySelectorAll("*"))) {
    if (node.shadowRoot) found.push(node.shadowRoot, ...shadowRootsIn(node.shadowRoot));
  }
  return found;
}

/** Text selection is switched off inside the viewer while a drag picks lines. */
function lockTextSelection(area: HTMLElement): () => void {
  const styles = shadowRootsIn(area).map((root) => {
    const style = document.createElement("style");
    style.textContent = "* { user-select: none !important; }";
    root.appendChild(style);
    return style;
  });
  area.style.userSelect = "none";
  getSelection()?.removeAllRanges();
  return () => {
    for (const style of styles) style.remove();
    area.style.userSelect = "";
  };
}

/**
 * Lets lines of BB's diff be pressed or dragged. The viewer offers no selection API, so
 * this reads its page structure. If that changes, pressing does nothing and the dropdown
 * still works. Hold Option while dragging to select text instead. Pressing a picked line
 * again lets it go.
 */
function useLinePicking(
  area: RefObject<HTMLDivElement | null>,
  commentable: ReadonlySet<string>,
  picked: PickedLines | null,
  pendingLines: readonly PickedLines[],
  onPick: (picked: PickedLines) => void,
  onUnpick: () => void,
  onRejected: (message: string) => void,
) {
  const latest = useRef({ commentable, picked, pendingLines, onPick, onUnpick, onRejected });
  latest.current = { commentable, picked, pendingLines, onPick, onUnpick, onRejected };
  const shown = useRef<PickedLines | null>(null);
  const painted = useRef<HTMLElement[]>([]);

  const paint = useCallback(() => {
    for (const node of painted.current) node.style.boxShadow = "";
    painted.current = [];
    const lines = shown.current;
    const pendingLines = latest.current.pendingLines;
    if ((!lines && pendingLines.length === 0) || !area.current) return;
    if (latest.current.commentable.size === 0) return;
    const contains = (range: PickedLines, side: string, line: number) =>
      range.side === side && line >= range.start && line <= range.end;
    for (const root of [area.current, ...shadowRootsIn(area.current)]) {
      for (const node of Array.from(root.querySelectorAll<HTMLElement>("[data-line], [data-column-number]"))) {
        const value = node.getAttribute("data-column-number") ?? node.getAttribute("data-line");
        const side = (node.getAttribute("data-line-type") ?? "").includes("deletion") ? "LEFT" : "RIGHT";
        const line = Number(value);
        const style =
          lines && contains(lines, side, line)
            ? PICKED_LINE_STYLE
            : pendingLines.some((range) => contains(range, side, line))
              ? PENDING_LINE_STYLE
              : null;
        if (style) {
          node.style.boxShadow = style;
          painted.current.push(node);
        }
      }
    }
  }, [area]);

  useEffect(() => {
    shown.current = picked;
    paint();
    if (picked === null) return;
    // The comment box opens under the diff, which can cover the lines just picked.
    const timer = setTimeout(() => {
      const first = painted.current.find((node) => node.style.boxShadow === PICKED_LINE_STYLE);
      first?.scrollIntoView({ block: "nearest" });
    }, 80);
    return () => clearTimeout(timer);
  }, [picked, paint]);

  useEffect(() => paint(), [pendingLines, paint]);

  // The viewer rebuilds its rows on +5 lines, Collapse all and its own expand arrows.
  useEffect(() => {
    const element = area.current;
    if (!element) return;
    let frame = 0;
    const watched = new WeakSet<Node>();
    const observer = new MutationObserver(() => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        watchRoots();
        paint();
      });
    });
    const watchRoots = () => {
      for (const root of [element, ...shadowRootsIn(element)]) {
        if (!watched.has(root)) {
          watched.add(root);
          observer.observe(root, { childList: true, subtree: true });
        }
      }
    };
    watchRoots();
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, [area, paint]);

  useEffect(() => {
    const element = area.current;
    if (!element || commentable.size === 0) return;
    const allowed = (side: string, line: number) =>
      latest.current.commentable.has(`${side}:${line}`);

    type Drag = {
      pressed: DiffRow;
      startX: number;
      anchor: number | null;
      side: "LEFT" | "RIGHT";
      to: number;
      crossedLines: boolean;
      selectingTextInLine: boolean;
      x: number;
      y: number;
    };
    let drag: Drag | null = null;
    let unlock: (() => void) | null = null;
    let scrollFrame = 0;
    let pressTimer: ReturnType<typeof setTimeout> | undefined;

    const draftOf = (current: Drag): PickedLines | null =>
      current.anchor === null
        ? null
        : {
            side: current.side,
            start: Math.min(current.anchor, current.to),
            end: Math.max(current.anchor, current.to),
          };

    /** Follows the pointer, stopping at the first line GitHub would refuse. */
    const follow = (current: Drag) => {
      const box = element.getBoundingClientRect();
      const x = Math.min(Math.max(current.x, box.left + 1), box.right - 1);
      const y = Math.min(Math.max(current.y, box.top + 1), box.bottom - 1);
      const row = rowAt(pathAtPoint(x, y));
      if (!row) return;
      if (row.line !== current.pressed.line || row.side !== current.pressed.side) {
        current.crossedLines = true;
        current.selectingTextInLine = false;
        unlock ??= lockTextSelection(element);
      } else if (!current.pressed.inGutter && !current.crossedLines) {
        current.selectingTextInLine = Math.abs(current.x - current.startX) > 4;
      }
      if (current.anchor === null) {
        if (allowed(row.side, row.line)) {
          current.anchor = row.line;
          current.side = row.side;
          current.to = row.line;
        }
      } else if (row.side === current.side) {
        const step = row.line > current.anchor ? 1 : -1;
        let to = current.anchor;
        while (to !== row.line && allowed(current.side, to + step)) to += step;
        current.to = to;
      }
      if (current.crossedLines || current.pressed.inGutter) {
        shown.current = draftOf(current) ?? latest.current.picked;
        paint();
      }
    };

    const autoScroll = () => {
      if (!drag) return;
      const box = element.getBoundingClientRect();
      const edge = 28;
      const speed = drag.y < box.top + edge ? -10 : drag.y > box.bottom - edge ? 10 : 0;
      if (speed !== 0 && (drag.crossedLines || drag.pressed.inGutter)) {
        element.scrollTop += speed;
        follow(drag);
      }
      scrollFrame = requestAnimationFrame(autoScroll);
    };

    const finish = () => {
      if (!drag) return;
      const current = drag;
      drag = null;
      cancelAnimationFrame(scrollFrame);
      unlock?.();
      unlock = null;
      shown.current = latest.current.picked;
      if (current.selectingTextInLine) {
        paint();
        return;
      }
      const lines = draftOf(current);
      if (lines) {
        const { picked } = latest.current;
        const pressedPicked =
          !current.crossedLines &&
          picked !== null &&
          picked.side === lines.side &&
          lines.start >= picked.start &&
          lines.end <= picked.end;
        const act = pressedPicked
          ? () => latest.current.onUnpick()
          : () => latest.current.onPick(lines);
        // A plain press waits a moment, because it may be the start of a double click,
        // which selects a word. The picked line's text box would take that selection away.
        if (current.crossedLines || current.pressed.inGutter) act();
        else pressTimer = setTimeout(act, DOUBLE_CLICK_MS);
        return;
      }
      paint();
      latest.current.onRejected(
        current.pressed.side === "LEFT"
          ? "Deleted lines can't be picked here. Pick a line next to it."
          : `GitHub only takes comments on lines close to the PR's changes, and line ${current.pressed.line} is not one.`,
      );
    };
    const onDown = (event: PointerEvent) => {
      clearTimeout(pressTimer);
      drag = null;
      if (event.button !== 0 || event.altKey) return;
      const row = rowAt(event.composedPath());
      if (!row) return;
      const usable = allowed(row.side, row.line);
      drag = {
        pressed: row,
        startX: event.clientX,
        anchor: usable ? row.line : null,
        side: row.side,
        to: row.line,
        crossedLines: false,
        selectingTextInLine: false,
        x: event.clientX,
        y: event.clientY,
      };
      if (row.inGutter) follow(drag);
      scrollFrame = requestAnimationFrame(autoScroll);
    };
    // The viewer captures the pointer during a press, so events keep naming the line the
    // press began on. The line under the mouse has to be found from its position.
    const onMove = (event: PointerEvent) => {
      if (!drag) return;
      drag.x = event.clientX;
      drag.y = event.clientY;
      follow(drag);
    };
    const onMouseDown = (event: MouseEvent) => {
      // A double click selects a word, so it is not a second press on the line.
      if (event.detail > 1) {
        drag = null;
        cancelAnimationFrame(scrollFrame);
        return;
      }
      // Keeps a drag on the line numbers from selecting text on the way.
      if (!event.altKey && rowAt(event.composedPath())?.inGutter) event.preventDefault();
    };
    element.addEventListener("pointerdown", onDown);
    element.addEventListener("mousedown", onMouseDown);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    return () => {
      clearTimeout(pressTimer);
      cancelAnimationFrame(scrollFrame);
      unlock?.();
      element.removeEventListener("pointerdown", onDown);
      element.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
    };
  }, [area, commentable, paint]);
}

function PendingList({ node, pending }: { node: FlowNode; pending: PendingComment[] }) {
  return (
    <ul className="space-y-1">
      {pending.map((comment) => (
        <li key={comment.id} className="rounded border border-border p-2 text-xs">
          <div className="flex items-center gap-2 text-muted-foreground">
            <span>{linesLabel(comment.lines)}, not sent yet</span>
            <button
              type="button"
              className="ml-auto hover:text-foreground hover:underline"
              onClick={() => editPendingComment(comment)}
            >
              Edit
            </button>
            <button
              type="button"
              className="hover:text-foreground hover:underline"
              aria-label={`Remove the comment on ${node.qual}, ${linesLabel(comment.lines)}`}
              onClick={() => removeFromReview(comment.id)}
            >
              Remove
            </button>
          </div>
          <p className="mt-1 whitespace-pre-wrap">{comment.body}</p>
        </li>
      ))}
    </ul>
  );
}

/** Comments on one function. They join a review, or post alone after a preview. */
function CommentBox({
  run,
  node,
  picked,
  onPick,
  notice,
  closeRequest,
  fileCommentRequest,
}: {
  run: Run;
  node: FlowNode;
  picked: PickedLines | null;
  onPick: (picked: PickedLines) => void;
  notice: string | null;
  /** Goes up each time the box should close. */
  closeRequest: number;
  /** Goes up each time the box should open on the whole file. */
  fileCommentRequest: number;
}) {
  const rpc = useRpc<typeof rpcContract>();
  const panel = useAppPanel();
  const { review } = useFlowState();
  const { url, head_sha: commit } = run.graph.source;
  const lines = node.view?.kind === "diff" ? node.view.comment_lines : [];
  const body = review.drafts[node.id]?.body ?? "";
  const pendingHere = review.pending.filter((comment) => comment.nodeId === node.id);
  const [open, setOpen] = useState(body !== "" || picked !== null || pendingHere.length > 0);
  const [previewing, setPreviewing] = useState(false);
  const [posting, setPosting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [postedUrl, setPostedUrl] = useState<string | null>(null);
  const textBox = useRef<HTMLTextAreaElement>(null);
  const shownLines = useRef(picked);
  const [wholeFile, setWholeFile] = useState(false);

  useEffect(() => {
    if (closeRequest === 0) return;
    setOpen(false);
    setPreviewing(false);
    setWholeFile(false);
  }, [closeRequest]);

  useEffect(() => {
    if (fileCommentRequest === 0) return;
    setWholeFile(true);
    setOpen(true);
    setPreviewing(false);
    const timer = setTimeout(() => textBox.current?.focus(), 60);
    return () => clearTimeout(timer);
  }, [fileCommentRequest]);

  // Pressing a line opens the box, ready to type. Coming back to a function does not.
  useEffect(() => {
    if (picked === null || picked === shownLines.current) return;
    shownLines.current = picked;
    setWholeFile(false);
    setOpen(true);
    setPreviewing(false);
    // After the box has opened and the press has finished, or the diff keeps the focus.
    const timer = setTimeout(() => textBox.current?.focus(), 60);
    return () => clearTimeout(timer);
  }, [picked]);

  const isFile = node.kind === "file";
  const nothingToComment = lines.length === 0 && pendingHere.length === 0 && !isFile && !wholeFile;
  if (!url || !commit || nothingToComment) return null;
  const first = lines[0];
  const target =
    picked ?? (first ? { side: first.side, start: first.line, end: first.line } : null);
  // A file with no line GitHub takes can still get a comment on the file as a whole.
  const onFile = wholeFile || target === null;
  const inList = onFile
    ? WHOLE_FILE
    : target.start === target.end
      ? lines.findIndex((line) => line.side === target.side && line.line === target.start)
      : -1;
  const ready = body.trim() !== "";
  const where = onFile ? "the whole file" : linesLabel(target);

  const post = () => {
    setPosting(true);
    setError(null);
    rpc
      .call(
        "github_comment",
        onFile
          ? { prUrl: url, commit, path: node.file, wholeFile: true, body: body.trim() }
          : {
              prUrl: url,
              commit,
              path: node.file,
              line: target.end,
              ...(target.start === target.end ? {} : { startLine: target.start }),
              side: target.side,
              body: body.trim(),
            },
      )
      .then((result) => {
        setPostedUrl(result.url);
        clearDraft(node.id);
        setPreviewing(false);
      })
      .catch((cause: unknown) => {
        setError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => setPosting(false));
  };

  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      className="max-h-[50%] shrink-0 overflow-auto border-t border-border px-4 py-2 text-sm"
    >
      <summary className="cursor-pointer text-muted-foreground">
        Comment on the GitHub PR
        {open ? null : " (or press or drag lines in the diff)"}
        {!open && pendingHere.length > 0 ? `, ${pendingHere.length} not sent yet` : ""}
      </summary>
      <div className="mt-2 space-y-2">
        <PendingList node={node} pending={pendingHere} />
        <select
          aria-label="Line to comment on"
          className="w-full rounded border border-border bg-background p-1 font-mono text-xs"
          value={inList}
          disabled={previewing}
          onChange={(event) => {
            const value = Number(event.target.value);
            setWholeFile(value === WHOLE_FILE);
            const line = lines[value];
            if (line) onPick({ side: line.side, start: line.line, end: line.line });
          }}
        >
          <option value={WHOLE_FILE}>Whole file: {node.file}</option>
          {inList === -1 && target ? (
            <option value={-1}>{linesLabel(target)}: picked in the diff</option>
          ) : null}
          {lines.map((line, index) => (
            <option key={`${line.side}${line.line}`} value={index}>
              {line.side === "LEFT" ? "old " : ""}
              {line.line}: {line.text.trim()}
            </option>
          ))}
        </select>
        {notice === null ? null : <p className="text-xs text-destructive">{notice}</p>}
        {previewing ? (
          <>
            <div className="rounded border border-border p-2">
              <Markdown content={body} />
            </div>
            <p className="text-xs text-muted-foreground">
              This posts publicly right away, under your GitHub account, on {node.file},{" "}
              {where}.
            </p>
            <div className="flex gap-2">
              <Button size="sm" disabled={posting} onClick={post}>
                {posting ? "Posting…" : "Post to GitHub"}
              </Button>
              <Button
                size="sm"
                variant="ghost"
                disabled={posting}
                onClick={() => setPreviewing(false)}
              >
                Keep editing
              </Button>
            </div>
          </>
        ) : (
          <>
            <textarea
              ref={textBox}
              aria-label="Comment text"
              className="min-h-16 w-full rounded border border-border bg-background p-2 text-sm"
              placeholder="Write a comment. Markdown works."
              value={body}
              onChange={(event) => setDraftBody(node.id, event.target.value)}
            />
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={!ready || onFile}
                onClick={() => {
                  if (onFile) return;
                  setPostedUrl(null);
                  addToReview({
                    nodeId: node.id,
                    qual: node.qual,
                    path: node.file,
                    lines: target,
                    body: body.trim(),
                    commit,
                  });
                  shownLines.current = null;
                }}
              >
                Add to review
              </Button>
              <Button
                size="sm"
                variant="ghost"
                disabled={!ready}
                onClick={() => {
                  setPostedUrl(null);
                  setPreviewing(true);
                }}
              >
                Post this one now
              </Button>
              {onFile ? (
                <span className="text-xs text-muted-foreground">
                  GitHub takes a comment on a whole file only on its own, not in a review.
                </span>
              ) : null}
              {review.pending.length > 0 ? (
                <Button
                  size="sm"
                  variant="ghost"
                  className="ml-auto"
                  onClick={() =>
                    panel.experimental_openTab({ surface: { kind: "current" }, tab: REVIEW_TAB })
                  }
                >
                  Finish review ({review.pending.length})
                </Button>
              ) : null}
            </div>
          </>
        )}
        {error === null ? null : (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {postedUrl === null ? null : (
          <p className="text-sm">
            Posted.{" "}
            <a href={postedUrl} target="_blank" rel="noreferrer" className="underline">
              View it on GitHub
            </a>
          </p>
        )}
      </div>
    </details>
  );
}

/** The proposed smaller PRs, with what each needs from the others. */
function SplitTab() {
  const { run } = useFlowState();
  const panel = useAppPanel();
  const split = run?.graph.split ?? null;
  if (!run || !split) {
    return (
      <p className="p-4 text-sm text-muted-foreground">
        Press suggest split at the top of the page to see how this change could become smaller
        PRs.
      </p>
    );
  }
  const { nodes } = run.graph;
  const show = (id: string) => {
    selectSymbol(id, null);
    panel.experimental_openTab({ surface: { kind: "current" }, tab: CHANGES_TAB });
  };
  const name = (id: string) => nodes[id]?.qual ?? id;
  const { size } = split;
  const sizeLine = (
    <p className="text-xs text-muted-foreground">
      Based on {size.lines} changed lines of code ({size.lines_in_existing_code} in existing
      functions), {size.functions} functions ({size.new_functions} new),{" "}
      {size.independent_parts} independent {size.independent_parts === 1 ? "part" : "parts"},{" "}
      {size.folders} {size.folders === 1 ? "folder" : "folders"}, {size.decisions_added} decisions
      added, {size.test_files} test files.
    </p>
  );
  if (split.keep_as_one) {
    return (
      <div className="h-full space-y-3 overflow-auto p-4 text-sm">
        <p className="font-medium">Keep it as one PR</p>
        <p>
          <span className="text-muted-foreground">AI advice: </span>
          {split.advice}
        </p>
        {sizeLine}
      </div>
    );
  }
  const item = (id: string) => (
    <li key={id}>
      <button
        type="button"
        className="break-all text-left font-mono text-xs hover:underline"
        onClick={() => show(id)}
      >
        {name(id)}
      </button>
    </li>
  );
  return (
    <div className="h-full space-y-3 overflow-auto p-4 text-sm">
      <p>
        <span className="text-muted-foreground">AI advice: </span>
        {split.advice}
      </p>
      {sizeLine}
      {split.prs.map((pr, index) => (
        <div
          key={index}
          className="space-y-1 rounded border-l-4 border-border p-2"
          style={{ borderLeftColor: SPLIT_COLORS[index % SPLIT_COLORS.length] }}
        >
          <p className="font-medium">
            PR {index + 1}: {pr.title}
          </p>
          {pr.why ? <p className="text-muted-foreground">{pr.why}</p> : null}
          <p className="text-xs">
            {pr.builds_on.length
              ? `Merge after PR ${pr.builds_on.map((other) => other + 1).join(" and PR ")}.`
              : "Needs no other PR."}
          </p>
          {pr.needs_later.map((problem) => (
            <p key={`${problem.id}${problem.needs}`} className="text-xs text-destructive">
              {name(problem.id)} calls {name(problem.needs)}, which is only in PR {problem.pr + 1}.
            </p>
          ))}
          <ul className="space-y-0.5">{pr.functions.map(item)}</ul>
          {pr.tests.length ? (
            <>
              <p className="pt-1 text-xs text-muted-foreground">Tests</p>
              <ul className="space-y-0.5">{pr.tests.map(item)}</ul>
            </>
          ) : null}
        </div>
      ))}
      {split.unplaced.length ? (
        <div className="space-y-1">
          <p className="text-xs text-destructive">Not placed in any PR:</p>
          <ul className="space-y-0.5">{split.unplaced.map(item)}</ul>
        </div>
      ) : null}
      <p className="text-xs text-muted-foreground">
        Proposed by AI, checked against the call tree. It does not change any branch.
      </p>
    </div>
  );
}

/** The right-panel tab that sends every collected comment at once, as one GitHub review. */
function ReviewTab() {
  const { run, review } = useFlowState();
  const rpc = useRpc<typeof rpcContract>();
  const panel = useAppPanel();
  const [previewing, setPreviewing] = useState(false);
  const [posting, setPosting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [postedUrl, setPostedUrl] = useState<string | null>(null);
  const source = run?.graph.source;
  const url = source?.url;
  const commit = source?.head_sha;
  const posted =
    postedUrl === null ? null : (
      <p className="text-sm">
        Review submitted.{" "}
        <a href={postedUrl} target="_blank" rel="noreferrer" className="underline">
          View it on GitHub
        </a>
      </p>
    );
  if (!run || !url || !commit) {
    return (
      <div className="space-y-2 p-4">
        {posted}
        <p className="text-sm text-muted-foreground">
          Reviews are for GitHub PRs. Run a PR to start one.
        </p>
      </div>
    );
  }
  const { pending, summary, event } = review;
  const outdated = pending.filter((comment) => comment.commit !== commit);
  const unsentDrafts = Object.values(review.drafts).filter((draft) => draft.body.trim()).length;

  const submit = () => {
    setPosting(true);
    setError(null);
    rpc
      .call("github_review", {
        prUrl: url,
        commit,
        event,
        body: summary.trim(),
        comments: pending.map((comment) => ({
          path: comment.path,
          line: comment.lines.end,
          ...(comment.lines.start === comment.lines.end ? {} : { startLine: comment.lines.start }),
          side: comment.lines.side,
          body: comment.body,
        })),
      })
      .then((result) => {
        setPostedUrl(result.url);
        finishReview();
        setPreviewing(false);
      })
      .catch((cause: unknown) => {
        setError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => setPosting(false));
  };

  return (
    <div className="h-full space-y-3 overflow-auto p-4 text-sm">
      <p className="font-medium">{source.label}</p>
      {pending.length === 0 ? (
        <p className="text-muted-foreground">
          No comments yet. Press a line in the Changes tab, then use Add to review.
        </p>
      ) : (
        <ul className="space-y-2">
          {pending.map((comment) => {
            const node = run.graph.nodes[comment.nodeId];
            return (
              <li key={comment.id} className="rounded border border-border p-2">
                <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <span className="break-all font-mono">
                    {comment.path}, {linesLabel(comment.lines)}
                  </span>
                  <span className="ml-auto flex gap-2">
                    {node ? (
                      <button
                        type="button"
                        className="hover:text-foreground hover:underline"
                        onClick={() => {
                          selectSymbol(comment.nodeId, null);
                          panel.experimental_openTab({
                            surface: { kind: "current" },
                            tab: CHANGES_TAB,
                          });
                        }}
                      >
                        Show
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="hover:text-foreground hover:underline"
                      aria-label={`Remove the comment on ${comment.path}, ${linesLabel(comment.lines)}`}
                      onClick={() => removeFromReview(comment.id)}
                    >
                      Remove
                    </button>
                  </span>
                </div>
                <div className="mt-1">
                  <Markdown content={comment.body} />
                </div>
                {comment.commit === commit ? null : (
                  <p className="mt-1 text-xs text-destructive">
                    Written before the PR's latest commits, so its line may have moved. Remove it,
                    then add it again.
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {unsentDrafts > 0 ? (
        <p className="text-xs text-muted-foreground">
          {unsentDrafts} written {unsentDrafts === 1 ? "comment is" : "comments are"} not in this
          review yet. Use Add to review to include them.
        </p>
      ) : null}
      {previewing ? (
        <>
          {summary.trim() ? (
            <div className="rounded border border-border p-2">
              <Markdown content={summary} />
            </div>
          ) : null}
          <p className="text-xs text-muted-foreground">
            This publicly {event === "APPROVE" ? "approves the PR" : "comments on the PR"} under
            your GitHub account, with {pending.length}{" "}
            {pending.length === 1 ? "comment" : "comments"}.
          </p>
          <div className="flex gap-2">
            <Button size="sm" disabled={posting} onClick={submit}>
              {posting ? "Submitting…" : event === "APPROVE" ? "Approve on GitHub" : "Comment on GitHub"}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={posting}
              onClick={() => setPreviewing(false)}
            >
              Keep editing
            </Button>
          </div>
        </>
      ) : (
        <>
          <textarea
            aria-label="Review summary"
            className="min-h-20 w-full rounded border border-border bg-background p-2 text-sm"
            placeholder="Overall summary, optional. Markdown works."
            value={summary}
            onChange={(change) => setReviewSummary(change.target.value)}
          />
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              disabled={outdated.length > 0}
              onClick={() => {
                setReviewEvent("APPROVE");
                setPostedUrl(null);
                setPreviewing(true);
              }}
            >
              Approve
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={outdated.length > 0 || (summary.trim() === "" && pending.length === 0)}
              onClick={() => {
                setReviewEvent("COMMENT");
                setPostedUrl(null);
                setPreviewing(true);
              }}
            >
              Comment
            </Button>
          </div>
        </>
      )}
      {error === null ? null : (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {posted}
    </div>
  );
}

function NodeDetails({
  run,
  node,
  note,
  branch,
  isReviewed,
  onReviewed,
  wholeFile,
}: {
  run: Run;
  node: FlowNode;
  note: string | null;
  /** Set when the clicked copy has something below it to fold. */
  branch: { collapsed: boolean; toggle: () => void } | null;
  isReviewed: boolean;
  onReviewed: (reviewed: boolean) => void;
  wholeFile: boolean;
}) {
  const { graph, hostId } = run;
  const [collapseRequest, setCollapseRequest] = useState(0);
  const [extraContext, setExtraContext] = useState(0);
  const canWiden = fullFileContents(graph, node) !== undefined;
  const codeArea = useRef<HTMLDivElement>(null);
  const { review } = useFlowState();
  const picked = review.drafts[node.id]?.picked ?? null;
  const [pickNotice, setPickNotice] = useState<string | null>(null);
  const pick = useCallback(
    (lines: PickedLines) => {
      setDraftLines(node.id, lines);
      setPickNotice(null);
    },
    [node.id],
  );
  // Pressing the picked lines again stops commenting. Typed text is kept for later.
  const [closeComment, setCloseComment] = useState(0);
  const [fileCommentRequest, setFileCommentRequest] = useState(0);
  const unpick = useCallback(() => {
    setDraftLines(node.id, null);
    setPickNotice(null);
    setCloseComment((count) => count + 1);
  }, [node.id]);
  const pendingLines = useMemo(
    () =>
      review.pending
        .filter((comment) => comment.nodeId === node.id)
        .map((comment) => comment.lines),
    [review.pending, node.id],
  );
  const commentable = useMemo(
    () =>
      new Set(
        node.view?.kind === "diff" && graph.source.head_sha && !wholeFile
          ? node.view.commentable.map(([side, line]) => `${side}:${line}`)
          : [],
      ),
    [node, graph.source.head_sha, wholeFile],
  );
  useLinePicking(codeArea, commentable, picked, pendingLines, pick, unpick, setPickNotice);
  const shownFile = wholeFile || node.view?.kind === "source" ? wholeFileOf(graph, node) : null;
  const firstLine = shownFile?.start ?? null;
  const lineCount = shownFile ? shownFile.text.split("\n").length : 0;

  // The viewer does not scroll this area itself. Its lines are all the same height, so
  // the function's position follows from the area's height, once the code has rendered.
  useEffect(() => {
    if (firstLine === null) return;
    let frame = 0;
    let attempts = 0;
    const scroll = () => {
      const area = codeArea.current;
      if (!area) return;
      if (area.scrollHeight <= area.clientHeight && attempts < 60) {
        attempts += 1;
        frame = requestAnimationFrame(scroll);
        return;
      }
      const lineHeight = area.scrollHeight / lineCount;
      area.scrollTop = Math.max(0, (firstLine - 1) * lineHeight - 3 * lineHeight);
    };
    frame = requestAnimationFrame(scroll);
    return () => cancelAnimationFrame(frame);
  }, [firstLine, lineCount, node.id]);

  const absolutePath = `${graph.source.root}/${node.file}`;
  const canOpen = node.status !== "removed" && hostId !== null;
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border px-4 py-2">
        <span className="break-all font-mono text-xs font-semibold">{node.qual}</span>
        <span className="text-xs" style={{ color: STATUS_COLORS[node.status] }}>
          {node.status}
          {node.added || node.removed ? ` +${node.added} −${node.removed}` : ""}
        </span>
        {canOpen ? (
          <FileLink
            target={{ kind: "host", hostId, path: absolutePath }}
            location={{ kind: "line", line: node.line, column: null }}
            className="break-all font-mono text-xs text-muted-foreground hover:underline"
          >
            {node.file}:{node.line}
          </FileLink>
        ) : (
          <span className="break-all font-mono text-xs text-muted-foreground">
            {node.file}:{node.line}
          </span>
        )}
        <span className="ml-auto flex flex-wrap items-center justify-end gap-1">
          {node.status === "unchanged" ? null : (
            <label className="flex cursor-pointer select-none items-center gap-1 px-2 text-sm">
              <input
                type="checkbox"
                checked={isReviewed}
                onChange={(event) => onReviewed(event.target.checked)}
              />
              Reviewed
            </label>
          )}
          {branch ? (
            <Button size="sm" variant="ghost" onClick={branch.toggle}>
              {branch.collapsed ? "Unfold branch" : "Fold branch"}
            </Button>
          ) : null}
          {canWiden && !wholeFile ? (
            <>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setExtraContext((lines) => lines + CONTEXT_STEP)}
              >
                +{CONTEXT_STEP} lines
              </Button>
              <Button
                size="sm"
                variant="ghost"
                disabled={extraContext === 0}
                onClick={() => setExtraContext((lines) => lines - CONTEXT_STEP)}
              >
                −{CONTEXT_STEP} lines
              </Button>
            </>
          ) : null}
          {node.view?.kind === "diff" && !wholeFile ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setExtraContext(0);
                setCollapseRequest((count) => count + 1);
              }}
            >
              Collapse all
            </Button>
          ) : null}
          {node.view?.kind === "diff" && wholeFileOf(graph, node) !== null ? (
            <Button size="sm" variant="secondary" onClick={() => setShowWholeFile(!wholeFile)}>
              {wholeFile ? "Back to changes" : "Open file"}
            </Button>
          ) : null}
          {run.graph.source.url && run.graph.source.head_sha && node.status !== "unchanged" ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setFileCommentRequest((count) => count + 1)}
            >
              Comment on file
            </Button>
          ) : null}
          {node.editor_url ? (
            <Button size="sm" variant="ghost" asChild>
              <a href={node.editor_url}>Zed</a>
            </Button>
          ) : null}
          {node.github_url ? (
            <Button size="sm" variant="ghost" asChild>
              <a href={node.github_url} target="_blank" rel="noreferrer">
                GitHub
              </a>
            </Button>
          ) : null}
        </span>
      </div>
      {note === null ? null : (
        <p className="border-b border-border px-4 py-2 text-sm">
          <span className="text-muted-foreground">AI: </span>
          {note}
        </p>
      )}
      <AskBox
        run={run}
        conversationId={node.id}
        subject={node.kind === "file" ? "file" : "function"}
        context={() => askContext(run, node)}
      />
      <div ref={codeArea} className="min-h-0 flex-1 overflow-auto">
        <NodeCode
          graph={graph}
          node={node}
          wholeFile={wholeFile}
          extraContext={extraContext}
          collapseRequest={collapseRequest}
        />
      </div>
      {/* Below the diff, so opening it never moves the line you just pressed. */}
      <CommentBox
        run={run}
        node={node}
        picked={picked}
        onPick={pick}
        notice={pickNotice}
        closeRequest={closeComment}
        fileCommentRequest={fileCommentRequest}
      />
    </div>
  );
}

/** Changed files kept out of the tree, such as tests. Each opens in the Changes tab. */
function ChangedFiles({
  title,
  ids,
  graph,
  reviewedIds,
  commentCounts,
  selectedId,
  onOpen,
}: {
  title: string;
  ids: string[];
  graph: FlowGraph;
  reviewedIds: ReadonlySet<string>;
  commentCounts: ReadonlyMap<string, number>;
  selectedId: string | null;
  onOpen: (id: string) => void;
}) {
  if (ids.length === 0) return null;
  const done = ids.filter((id) => reviewedIds.has(id)).length;
  return (
    <details className="px-4 py-2 text-xs" open>
      <summary className="cursor-pointer text-muted-foreground">
        {title} ({ids.length}), {done} reviewed
      </summary>
      <ul className="mt-1 space-y-0.5">
        {ids.map((id) => {
          const node = graph.nodes[id];
          const comments = commentCounts.get(id);
          return (
            <li key={id}>
              <button
                type="button"
                onClick={() => onOpen(id)}
                className={`flex w-full items-center gap-2 rounded px-1 py-0.5 text-left hover:bg-accent ${
                  id === selectedId ? "bg-accent" : ""
                } ${reviewedIds.has(id) ? "opacity-50" : ""}`}
              >
                <span
                  className="size-2 shrink-0 rounded-sm"
                  style={{ background: STATUS_COLORS[node.status] }}
                />
                <span className="min-w-0 flex-1 truncate font-mono" title={node.file}>
                  {node.file}
                </span>
                {node.new ? (
                  <span style={{ color: NEW_COLOR }} title="New since your last push">
                    new
                  </span>
                ) : null}
                {comments ? <span>✎{comments}</span> : null}
                <span className="shrink-0 text-muted-foreground">
                  +{node.added} −{node.removed}
                </span>
                {reviewedIds.has(id) ? <span aria-label="reviewed">✓</span> : null}
              </button>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

/** Files kept out of the tree, each listed so it can be opened and reviewed. */
function FileLists(props: Omit<Parameters<typeof ChangedFiles>[0], "title" | "ids">) {
  return (
    <>
      <ChangedFiles {...props} title="Test files" ids={props.graph.test_files} />
      <ChangedFiles
        {...props}
        title="Code files with no changed function"
        ids={props.graph.files_without_symbols}
      />
      <ChangedFiles {...props} title="Other files" ids={props.graph.other_files} />
    </>
  );
}

function NotShown({ graph }: { graph: FlowGraph }) {
  const opened = new Set([
    ...graph.test_files,
    ...graph.other_files,
    ...graph.files_without_symbols,
  ]);
  const unopened = (paths: string[]) => paths.filter((path) => !opened.has(`${path}::`));
  const groups: [string, string[]][] = [
    // Listed on their own when they can be opened, so only the rest are here.
    ["Test files", unopened(graph.not_shown.tests)],
    ["Other files", unopened(graph.not_shown.other_files)],
    ["Code files with no changed function", unopened(graph.not_shown.files_without_symbols)],
    ["Changed constants nothing shown uses", graph.not_shown.unused_constants],
  ];
  const present = groups.filter(([, items]) => items.length > 0);
  if (present.length === 0) return null;
  const total = present.reduce((sum, [, items]) => sum + items.length, 0);
  return (
    <details className="px-4 py-3 text-xs text-muted-foreground">
      <summary className="cursor-pointer">Not in the tree ({total})</summary>
      {present.map(([name, items]) => (
        <div key={name} className="mt-2">
          <div>{name}</div>
          <ul className="mt-1 list-disc pl-4 font-mono">
            {items.map((item) => (
              <li key={item} className="break-all">
                {item}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </details>
  );
}

function Legend() {
  return (
    <>
      {Object.entries(STATUS_COLORS).map(([status, color]) => (
        <span key={status} className="flex items-center gap-1">
          <span className="size-2.5 rounded-sm" style={{ background: color }} />
          {status}
        </span>
      ))}
      <span>↺ repeated</span>
    </>
  );
}

/** The right-panel tab: the function picked in the tree. */
function ChangesTab() {
  const { run, selectedId, selectedKey, collapsed, reviewed, showWholeFile } = useFlowState();
  const rpc = useRpc<typeof rpcContract>();
  const node = run && selectedId ? run.graph.nodes[selectedId] : null;
  if (run === null || node === null || node === undefined) {
    return (
      <p className="p-4 text-sm text-muted-foreground">
        Click a node in the tree to see its changes here.
      </p>
    );
  }
  const hasBranch =
    selectedKey !== null && run.graph.rows.some((row) => row.parent === selectedKey);
  return (
    <NodeDetails
      key={node.id}
      run={run}
      node={node}
      note={run.graph.descriptions.notes[node.id]?.text ?? null}
      branch={
        selectedKey !== null && hasBranch
          ? {
              collapsed: collapsed.includes(selectedKey),
              toggle: () => toggleCollapsed(selectedKey),
            }
          : null
      }
      isReviewed={reviewed[node.id] === node.digest}
      onReviewed={(checked) => {
        const next = setReviewed(node.id, node.digest, checked);
        // Done with it, so its branch folds away. Unticking brings it back.
        if (selectedKey !== null && hasBranch) setCollapsed(selectedKey, checked);
        void rpc.call("reviewed_set", {
          reviewKey: reviewKeyOf(run.graph),
          reviewed: next,
        });
      }}
      wholeFile={showWholeFile}
    />
  );
}

function FlowPage({ subPath }: { subPath: string }) {
  const rpc = useRpc<typeof rpcContract>();
  const navigate = useBbNavigate();
  const panel = useAppPanel();
  const {
    run,
    loading,
    error,
    selectedId,
    selectedKey,
    highlighted,
    showNeighbours,
    showCallers,
    collapsed,
    reviewed,
    review,
    viewport,
    conversations,
  } = useFlowState();
  const [input, setInput] = useState("");
  const [fitRequest, setFitRequest] = useState(0);
  const [undoMoveRequest, setUndoMoveRequest] = useState(0);
  const [resetLayoutRequest, setResetLayoutRequest] = useState(0);
  const [moveCount, setMoveCount] = useState(0);
  const [reruns, setReruns] = useState(0);
  const [openingInBrowser, setOpeningInBrowser] = useState(false);
  const [onlyNew, setOnlyNew] = useState(false);
  const [selectMode, setSelectMode] = useState(false);
  const [splitting, setSplitting] = useState(false);
  const [showSplit, setShowSplit] = useState(true);
  const [browserError, setBrowserError] = useState<string | null>(null);
  const [describing, setDescribing] = useState(false);
  const [changeAskOpen, setChangeAskOpen] = useState(
    () => localStorage.getItem(CHANGE_ASK_OPEN_KEY) === "1",
  );
  const changeTurns = conversations[CHANGE_CONVERSATION]?.length ?? 0;
  const [detailsOpen, setDetailsOpen] = useState(
    () => localStorage.getItem(DETAILS_CLOSED_KEY) !== "1",
  );
  const [filesHeight, setFilesHeight] = useState(
    () => Number(localStorage.getItem(FILES_HEIGHT_KEY)) || DEFAULT_FILES_HEIGHT,
  );

  /** Drags the line above the file lists: up gives them room, down gives it to the tree. */
  const startFilesResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = filesHeight;
    let height = startHeight;
    const onMove = (move: PointerEvent) => {
      height = Math.min(Math.max(startHeight - (move.clientY - startY), 40), window.innerHeight - 200);
      setFilesHeight(height);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      localStorage.setItem(FILES_HEIGHT_KEY, String(Math.round(height)));
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  };

  // These hooks return new objects on every render, so they cannot be effect deps:
  // that would run the CLI again after each render.
  const host = useRef({ rpc, navigate });
  host.current = { rpc, navigate };

  useEffect(() => {
    const request = parseSubPath(subPath);
    if (request === null) {
      // Coming back through the rail: return to what was on screen.
      const last = lastSubPath();
      if (last !== null) {
        host.current.navigate.toPluginPanel(PANEL_PATH, { subPath: last, replace: true });
      }
      return;
    }
    if ("target" in request) setInput(request.target);
    void loadFlow(
      subPathFor(request),
      request,
      (input) => host.current.rpc.call("flow_run", input),
      async (loaded) => {
        const result = await host.current.rpc.call("reviewed_get", {
          reviewKey: reviewKeyOf(loaded.graph),
        });
        return result.reviewed;
      },
    );
  }, [subPath, reruns]);

  useEffect(() => {
    if (run !== null) setInput(run.target);
  }, [run]);

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const target = input.trim();
    if (target === "") return;
    const current = parseSubPath(subPath);
    if (current !== null && "target" in current && current.target === target) {
      setReruns((count) => count + 1);
    } else {
      navigate.toPluginPanel(PANEL_PATH, { subPath: subPathFor({ target }) });
    }
  };

  const selectNode = useCallback(
    (id: string, key: number | null) => {
      selectSymbol(id, key);
      panel.experimental_openTab({ surface: { kind: "current" }, tab: CHANGES_TAB });
    },
    [panel],
  );

  const openFile = useCallback(() => {
    setShowWholeFile(true);
    panel.experimental_openTab({ surface: { kind: "current" }, tab: CHANGES_TAB });
  }, [panel]);

  // Background descriptions finished: read the change again to show them.
  useRealtime(DESCRIPTIONS_READY, (payload) => {
    const target = (payload as { target?: string } | null)?.target;
    if (target !== undefined && target === run?.target) setReruns((count) => count + 1);
  });

  const suggestSplit = () => {
    const request = parseSubPath(subPath);
    if (request === null) return;
    setSplitting(true);
    setBrowserError(null);
    rpc
      .call("flow_split", request)
      .then(() => {
        setShowSplit(true);
        setReruns((count) => count + 1);
        panel.experimental_openTab({ surface: { kind: "current" }, tab: SPLIT_TAB });
      })
      .catch((cause: unknown) => {
        setBrowserError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => setSplitting(false));
  };

  const describe = () => {
    const request = parseSubPath(subPath);
    if (request === null) return;
    setDescribing(true);
    setBrowserError(null);
    rpc
      .call("flow_describe", request)
      // The notes are saved with the code, so re-reading the code picks them up.
      .then(() => setReruns((count) => count + 1))
      .catch((cause: unknown) => {
        setBrowserError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => setDescribing(false));
  };

  const openInBrowser = () => {
    const request = parseSubPath(subPath);
    if (request === null) return;
    setOpeningInBrowser(true);
    setBrowserError(null);
    rpc
      .call("flow_open_in_browser", request)
      .catch((cause: unknown) => {
        setBrowserError(cause instanceof Error ? cause.message : String(cause));
      })
      .finally(() => setOpeningInBrowser(false));
  };

  const graph = run?.graph ?? null;
  const treeView = useMemo(
    () => ({ showNeighbours, showCallers, collapsed }),
    [showNeighbours, showCallers, collapsed],
  );
  const reviewedIds = useMemo(
    () => (graph ? reviewedIdsOf(graph, reviewed) : new Set<string>()),
    [graph, reviewed],
  );
  const commentCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const comment of review.pending) {
      counts.set(comment.nodeId, (counts.get(comment.nodeId) ?? 0) + 1);
    }
    return counts;
  }, [review.pending]);
  const callerCount = graph?.callers.length ?? 0;
  const newCount = graph ? Object.values(graph.nodes).filter((node) => node.new).length : 0;
  const splitOf = useMemo(() => {
    if (!graph?.split || graph.split.keep_as_one || !showSplit) return null;
    const owners = new Map<string, number>();
    graph.split.prs.forEach((pr, index) => {
      for (const id of pr.functions) owners.set(id, index);
    });
    return owners;
  }, [graph, showSplit]);
  const summary = graph?.descriptions.summary ?? null;
  const hasNotes = graph ? Object.keys(graph.descriptions.notes).length > 0 : false;

  return (
    <div className="flex h-full min-h-0 flex-1 flex-col">
      <div className="space-y-2 border-b border-border px-4 py-3">
        <form onSubmit={submit} className="flex items-center gap-2">
          <Input
            value={input}
            onChange={(event) => setInput(event.target.value)}
            placeholder="PR link, owner/repo#123, or a full folder path"
            aria-label="PR or folder"
          />
          <Button type="submit" disabled={loading || input.trim() === ""}>
            {loading ? "Running…" : "Run"}
          </Button>
        </form>
        {error === null ? null : (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {browserError === null ? null : (
          <p role="alert" className="text-sm text-destructive">
            {browserError}
          </p>
        )}
        {graph === null ? null : (
          <>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <button
                type="button"
                aria-expanded={detailsOpen}
                aria-label={detailsOpen ? "Hide the details" : "Show the details"}
                title={detailsOpen ? "Hide the details" : "Show the details"}
                className="-mr-2 w-3 text-foreground"
                onClick={() => {
                  setDetailsOpen(!detailsOpen);
                  localStorage.setItem(DETAILS_CLOSED_KEY, detailsOpen ? "1" : "");
                }}
              >
                {detailsOpen ? "▾" : "▸"}
              </button>
              {graph.source.url ? (
                <a
                  href={graph.source.url}
                  target="_blank"
                  rel="noreferrer"
                  className="font-medium text-foreground hover:underline"
                >
                  {graph.source.label}
                </a>
              ) : (
                <span className="font-medium text-foreground">{graph.source.label}</span>
              )}
              {detailsOpen ? (
                <>
                  <span className="rounded-full border border-border px-2 text-foreground">
                    {graph.source.checkout_label}
                  </span>
                  <span className="break-all font-mono">{graph.source.root}</span>
                  <span>vs {graph.source.base}</span>
                </>
              ) : null}
            </div>
            {summary === null || !detailsOpen ? null : (
              <p className="text-sm">
                <span className="text-muted-foreground">AI summary: </span>
                {summary}
              </p>
            )}
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              {detailsOpen ? (
                <>
                  <Legend />
                  <span className="flex items-center gap-1">
                    <span style={{ color: "#0891b2" }}>◆</span>
                    background task
                  </span>
                </>
              ) : null}
              {graph.source.pushed ? (
                <span className="flex items-center gap-1">
                  <span
                    className="size-2.5 rounded-sm border-2"
                    style={{ borderColor: NEW_COLOR }}
                  />
                  new since {graph.source.pushed.ref} ({newCount})
                  <label className="ml-1 flex cursor-pointer select-none items-center gap-1">
                    <input
                      type="checkbox"
                      checked={onlyNew}
                      onChange={(event) => setOnlyNew(event.target.checked)}
                    />
                    only new
                  </label>
                </span>
              ) : graph.source.kind === "local" ? (
                <span>not pushed yet, so all of it is new</span>
              ) : null}
              <label className="flex cursor-pointer select-none items-center gap-1">
                <input
                  type="checkbox"
                  checked={showNeighbours}
                  onChange={(event) => setShowNeighbours(event.target.checked)}
                />
                show unchanged neighbours
              </label>
              {callerCount > 0 ? (
                <label className="flex cursor-pointer select-none items-center gap-1">
                  <input
                    type="checkbox"
                    checked={showCallers}
                    onChange={(event) => setShowCallers(event.target.checked)}
                  />
                  show callers
                </label>
              ) : null}
              <button
                type="button"
                className="hover:text-foreground hover:underline disabled:opacity-50"
                disabled={splitting}
                title="Asks a model how to split this change into smaller PRs"
                onClick={graph.split && !splitting ? () =>
                  panel.experimental_openTab({ surface: { kind: "current" }, tab: SPLIT_TAB })
                  : suggestSplit}
              >
                {splitting
                  ? "suggesting split…"
                  : graph.split?.keep_as_one
                    ? "split: keep as one"
                    : graph.split
                      ? "split"
                      : "suggest split"}
              </button>
              {graph.split && !graph.split.keep_as_one ? (
                <label className="flex cursor-pointer select-none items-center gap-1">
                  <input
                    type="checkbox"
                    checked={showSplit}
                    onChange={(event) => setShowSplit(event.target.checked)}
                  />
                  colour by split
                </label>
              ) : null}
              <button
                type="button"
                className="hover:text-foreground hover:underline disabled:opacity-50"
                disabled={describing || run?.writingDescriptions}
                title="Sends this change's diffs to a model and saves its short notes"
                onClick={describe}
              >
                {describing || run?.writingDescriptions
                  ? "writing descriptions…"
                  : hasNotes
                    ? "describe again"
                    : "describe"}
              </button>
              <button
                type="button"
                className="hover:text-foreground hover:underline disabled:opacity-50"
                disabled={moveCount === 0}
                title="Put back the last node you dragged (Cmd+Z)"
                onClick={() => setUndoMoveRequest((count) => count + 1)}
              >
                undo move
              </button>
              <button
                type="button"
                className="hover:text-foreground hover:underline"
                title="Dragging a node moves its branch. Option-drag moves one node."
                onClick={() => setResetLayoutRequest((count) => count + 1)}
              >
                reset layout
              </button>
              <button
                type="button"
                aria-pressed={selectMode}
                title="Draw a box on empty space to select nodes, then drag one to move them all. Hold Space to pan, Escape clears."
                className={`rounded px-1 hover:text-foreground ${
                  selectMode ? "bg-accent text-foreground" : "hover:underline"
                }`}
                onClick={() => setSelectMode((on) => !on)}
              >
                ▣ select
              </button>
            </div>
          </>
        )}
      </div>
      {run && graph ? (
        <details
          className="border-b border-border"
          open={changeAskOpen}
          onToggle={(event) => {
            const open = event.currentTarget.open;
            setChangeAskOpen(open);
            localStorage.setItem(CHANGE_ASK_OPEN_KEY, open ? "1" : "");
          }}
        >
          <summary className="cursor-pointer px-4 py-1.5 text-xs text-muted-foreground">
            Ask about the whole change
            {changeTurns > 0 ? ` (${changeTurns})` : ""}
          </summary>
          <AskBox
            run={run}
            conversationId={CHANGE_CONVERSATION}
            subject="whole change"
            context={() => changeContext(run)}
            answers={CHANGE_ANSWERS}
            className="px-4 pb-2"
          />
        </details>
      ) : null}
      {graph === null ? (
        <div className="p-4 text-sm text-muted-foreground">
          {loading
            ? "Reading the code. The first run on a PR may download the repo."
            : "Enter a PR or a folder to see what it changed. Threads also have a Flow Explorer button in their header."}
        </div>
      ) : graph.rows.length === 0 ? (
        <div className="min-h-0 flex-1 overflow-auto">
          <p className="p-4 text-sm text-muted-foreground">
            No changed functions found.
          </p>
          <FileLists
            graph={graph}
            reviewedIds={reviewedIds}
            commentCounts={commentCounts}
            selectedId={selectedId}
            onOpen={(id) => selectNode(id, null)}
          />
          <NotShown graph={graph} />
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          <div className="min-h-0 flex-1">
            <FlowTree
              graph={graph}
              view={treeView}
              selectedId={highlighted ? selectedId : null}
              selectedKey={selectedKey}
              reviewedIds={reviewedIds}
              commentCounts={commentCounts}
              writingDescriptions={run?.writingDescriptions ?? false}
              onlyNew={onlyNew}
              splitOf={splitOf}
              selectMode={selectMode}
              fitRequest={fitRequest}
              undoMoveRequest={undoMoveRequest}
              resetLayoutRequest={resetLayoutRequest}
              onMoveCount={setMoveCount}
              viewport={viewport}
              onViewport={saveViewport}
              onSelect={selectNode}
              onDeselect={clearHighlight}
              onOpen={openFile}
            />
          </div>
          <div className="relative shrink-0 border-t border-border" style={{ height: filesHeight }}>
            <div
              role="separator"
              aria-orientation="horizontal"
              aria-label="Drag to resize the file lists"
              title="Drag to resize"
              onPointerDown={startFilesResize}
              className="absolute inset-x-0 -top-1.5 z-10 flex h-3 cursor-row-resize justify-center"
            >
              <span className="mt-1 h-1 w-10 rounded-full bg-border" />
            </div>
            <div className="h-full overflow-auto">
              <FileLists
                graph={graph}
                reviewedIds={reviewedIds}
                commentCounts={commentCounts}
                selectedId={selectedId}
                onOpen={(id) => selectNode(id, null)}
              />
              <NotShown graph={graph} />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function ThreadButton({ threadId }: { threadId: string }) {
  const navigate = useBbNavigate();
  return (
    <span title="Show this thread's changes in Flow Explorer">
      <Button
        variant="ghost"
        size="icon"
        className="size-7 text-muted-foreground hover:text-foreground"
        aria-label="Show this thread's changes in Flow Explorer"
        onClick={() =>
          navigate.toPluginPanel(PANEL_PATH, { subPath: `thread/${threadId}` })
        }
      >
        <Icon name="flow-explorer/tree" className="size-4" />
      </Button>
    </span>
  );
}

export default definePluginApp((app) => {
  app.slots.navPanel({
    id: "flow",
    title: "Flow Explorer",
    icon: "flow-explorer/tree",
    path: PANEL_PATH,
    component: FlowPage,
  });
  app.slots.experimental_tab({
    context: { kind: "nav-panel", panelId: "flow" },
    availability: "fixed",
    id: CHANGES_TAB.id,
    title: "Changes",
    icon: "flow-explorer/tree",
    component: ChangesTab,
    layout: "flush",
  });
  app.slots.experimental_tab({
    context: { kind: "nav-panel", panelId: "flow" },
    availability: "fixed",
    id: SPLIT_TAB.id,
    title: "Split",
    icon: "flow-explorer/split",
    component: SplitTab,
    layout: "flush",
  });
  app.slots.experimental_tab({
    context: { kind: "nav-panel", panelId: "flow" },
    availability: "fixed",
    id: REVIEW_TAB.id,
    title: "GitHub review",
    icon: "flow-explorer/review",
    component: ReviewTab,
    layout: "flush",
  });
  app.slots.experimental_threadAction({
    id: "flow",
    title: "Flow Explorer",
    icon: "flow-explorer/tree",
    group: THREAD_ACTION_GROUPS.open,
    useData: () => null,
    item: ({ thread, navigate }) => ({
      label: "Flow Explorer",
      icon: "flow-explorer/tree",
      run: () => navigate.toPluginPanel(PANEL_PATH, { subPath: `thread/${thread.id}` }),
    }),
  });
  app.slots.experimental_threadHeaderAction({
    id: "flow",
    title: "Flow Explorer",
    component: ThreadButton,
  });
});
