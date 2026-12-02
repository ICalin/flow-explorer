// What the page shows. It lives outside React so it survives leaving the page,
// and so the page and the right-panel tab read the same state.
import { useSyncExternalStore } from "react";
import type { AgentEdit, FlowGraph } from "./server";

export type Run = {
  target: string;
  hostId: string | null;
  environmentId: string | null;
  projectId: string | null;
  writingDescriptions: boolean;
  graph: FlowGraph;
};
export type Viewport = { zoom: number; pan: { x: number; y: number } };
export type FlowRequest = { target: string } | { threadId: string };

export type Reviewed = Record<string, string>;
export type EditUndo =
  | { state: "working" }
  | { state: "done"; restored: string[]; skipped: string[] }
  | { state: "failed"; error: string };
export type AskTurn = {
  question: string;
  answer: string | null;
  error: string | null;
  /** Files the agent changed, when edits were allowed. */
  edit?: AgentEdit | null;
  undo?: EditUndo;
};

export type PickedLines = { side: "LEFT" | "RIGHT"; start: number; end: number };
export type ReviewEvent = "COMMENT" | "APPROVE";
export type CommentDraft = { body: string; picked: PickedLines | null };
export type PendingComment = {
  id: string;
  nodeId: string;
  qual: string;
  path: string;
  lines: PickedLines;
  body: string;
  /** The PR commit its line numbers belong to. */
  commit: string;
};
export type ReviewDraft = {
  /** What is being written, per function, so switching functions keeps it. */
  drafts: Record<string, CommentDraft>;
  pending: PendingComment[];
  summary: string;
  event: ReviewEvent;
};

const EMPTY_REVIEW: ReviewDraft = { drafts: {}, pending: [], summary: "", event: "COMMENT" };

type FlowState = {
  subPath: string | null;
  run: Run | null;
  loading: boolean;
  error: string | null;
  selectedId: string | null;
  // Which copy was clicked, when a function appears more than once in the tree.
  selectedKey: number | null;
  // Clicking the empty tree clears the highlight but keeps the code on screen.
  highlighted: boolean;
  /** The Changes tab shows the selected function's whole file, not its diff. */
  showWholeFile: boolean;
  showNeighbours: boolean;
  showCallers: boolean;
  /** Row keys whose branch is folded. */
  collapsed: readonly number[];
  reviewed: Reviewed;
  /** Unsent comments of the PR on screen. Kept on this device, so a reload keeps them. */
  review: ReviewDraft;
  /** Questions asked about each function, with their answers, for this session. */
  conversations: Record<string, AskTurn[]>;
  viewport: Viewport | null;
};

type RunFlow = (request: FlowRequest) => Promise<Run>;
type LoadReviewed = (run: Run) => Promise<Reviewed>;

const LAST_SUB_PATH_KEY = "flow-explorer:last-sub-path";

let state: FlowState = {
  subPath: null,
  run: null,
  loading: false,
  error: null,
  selectedId: null,
  selectedKey: null,
  highlighted: false,
  showWholeFile: false,
  showNeighbours: false,
  showCallers: true,
  collapsed: [],
  reviewed: {},
  review: EMPTY_REVIEW,
  conversations: {},
  viewport: null,
};
let runJson: string | null = null;
let latestLoad = 0;
const listeners = new Set<() => void>();

function update(changes: Partial<FlowState>): void {
  state = { ...state, ...changes };
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useFlowState(): FlowState {
  return useSyncExternalStore(subscribe, () => state);
}

/** The last thing shown, also after an app restart. */
export function lastSubPath(): string | null {
  return state.subPath ?? localStorage.getItem(LAST_SUB_PATH_KEY);
}

export function selectSymbol(selectedId: string, selectedKey: number | null): void {
  update({ selectedId, selectedKey, highlighted: true, showWholeFile: false });
}

export function setShowWholeFile(showWholeFile: boolean): void {
  update({ showWholeFile });
}

export function clearHighlight(): void {
  update({ highlighted: false });
}

export function setShowNeighbours(showNeighbours: boolean): void {
  update({ showNeighbours, viewport: null });
}

export function setShowCallers(showCallers: boolean): void {
  update({ showCallers, viewport: null });
}

export function setCollapsed(key: number, folded: boolean): void {
  if (state.collapsed.includes(key) !== folded) toggleCollapsed(key);
}

export function toggleCollapsed(key: number): void {
  const collapsed = state.collapsed.includes(key)
    ? state.collapsed.filter((other) => other !== key)
    : [...state.collapsed, key];
  update({ collapsed });
}

/** Ticks or unticks a function and returns the new set, for the caller to save. */
export function setReviewed(id: string, digest: string, reviewed: boolean): Reviewed {
  const next = { ...state.reviewed };
  if (reviewed) next[id] = digest;
  else delete next[id];
  update({ reviewed: next });
  return next;
}

export function saveViewport(viewport: Viewport): void {
  state = { ...state, viewport };
}

const reviewStorageKey = (prUrl: string) => `flow-explorer:review:${prUrl}`;

function readReview(prUrl: string | null): ReviewDraft {
  if (prUrl === null) return EMPTY_REVIEW;
  try {
    const saved = localStorage.getItem(reviewStorageKey(prUrl));
    return saved ? { ...EMPTY_REVIEW, ...JSON.parse(saved) } : EMPTY_REVIEW;
  } catch {
    return EMPTY_REVIEW;
  }
}

function updateReview(changes: Partial<ReviewDraft>): void {
  const review = { ...state.review, ...changes };
  const prUrl = state.run?.graph.source.url;
  if (prUrl) localStorage.setItem(reviewStorageKey(prUrl), JSON.stringify(review));
  update({ review });
}

function withoutDraft(nodeId: string): Record<string, CommentDraft> {
  const { [nodeId]: _removed, ...rest } = state.review.drafts;
  return rest;
}

export function setDraftBody(nodeId: string, body: string): void {
  const draft = state.review.drafts[nodeId] ?? { body: "", picked: null };
  updateReview({ drafts: { ...state.review.drafts, [nodeId]: { ...draft, body } } });
}

export function setDraftLines(nodeId: string, picked: PickedLines | null): void {
  const draft = state.review.drafts[nodeId] ?? { body: "", picked: null };
  updateReview({ drafts: { ...state.review.drafts, [nodeId]: { ...draft, picked } } });
}

export function clearDraft(nodeId: string): void {
  updateReview({ drafts: withoutDraft(nodeId) });
}

export function addToReview(comment: Omit<PendingComment, "id">): void {
  updateReview({
    drafts: withoutDraft(comment.nodeId),
    pending: [...state.review.pending, { ...comment, id: crypto.randomUUID() }],
  });
}

export function removeFromReview(id: string): void {
  updateReview({ pending: state.review.pending.filter((comment) => comment.id !== id) });
}

/** Takes a comment out of the review and back into its function's text box. */
export function editPendingComment(comment: PendingComment): void {
  updateReview({
    drafts: {
      ...state.review.drafts,
      [comment.nodeId]: { body: comment.body, picked: comment.lines },
    },
    pending: state.review.pending.filter((other) => other.id !== comment.id),
  });
}

export function setReviewSummary(summary: string): void {
  updateReview({ summary });
}

export function setReviewEvent(event: ReviewEvent): void {
  updateReview({ event });
}

/** After a review is submitted. Text not yet added to it stays. */
export function finishReview(): void {
  updateReview({ pending: [], summary: "", event: "COMMENT" });
}

/** Adds a question and returns its place, for {@link answerQuestion}. */
export function askQuestion(nodeId: string, question: string): number {
  const turns = state.conversations[nodeId] ?? [];
  update({
    conversations: {
      ...state.conversations,
      [nodeId]: [...turns, { question, answer: null, error: null }],
    },
  });
  return turns.length;
}

export function answerQuestion(
  nodeId: string,
  index: number,
  result: { answer: string; edit?: AgentEdit | null } | { error: string },
): void {
  const turns = [...(state.conversations[nodeId] ?? [])];
  if (!turns[index]) return;
  turns[index] = {
    ...turns[index],
    answer: "answer" in result ? result.answer : null,
    error: "error" in result ? result.error : null,
    edit: "answer" in result ? (result.edit ?? null) : null,
  };
  update({ conversations: { ...state.conversations, [nodeId]: turns } });
}

export function setEditUndo(nodeId: string, index: number, undo: EditUndo): void {
  const turns = [...(state.conversations[nodeId] ?? [])];
  if (!turns[index]) return;
  turns[index] = { ...turns[index], undo };
  update({ conversations: { ...state.conversations, [nodeId]: turns } });
}

export function clearConversation(nodeId: string): void {
  const { [nodeId]: _removed, ...rest } = state.conversations;
  update({ conversations: rest });
}

/** Rows to fold because their function is ticked and has not changed since. */
function foldedByReview(run: Run, reviewed: Reviewed): number[] {
  const { nodes, rows } = run.graph;
  const parents = new Set(rows.map((row) => row.parent));
  return rows
    .filter((row) => parents.has(row.key) && reviewed[row.id] === nodes[row.id]?.digest)
    .map((row) => row.key);
}

/** Shows the saved result at once when there is one, then refreshes it quietly. */
export async function loadFlow(
  subPath: string,
  request: FlowRequest,
  runFlow: RunFlow,
  loadReviewed: LoadReviewed,
): Promise<void> {
  const id = ++latestLoad;
  localStorage.setItem(LAST_SUB_PATH_KEY, subPath);
  if (subPath === state.subPath) {
    update({ loading: true, error: null });
  } else {
    runJson = null;
    update({
      subPath,
      run: null,
      loading: true,
      error: null,
      selectedId: null,
      selectedKey: null,
      collapsed: [],
      reviewed: {},
      conversations: {},
      viewport: null,
    });
  }
  try {
    const run = await runFlow(request);
    if (id !== latestLoad) return;
    const json = JSON.stringify(run);
    // An identical result keeps the object, so the tree does not redraw.
    if (json === runJson) {
      update({ loading: false });
      return;
    }
    runJson = json;
    const selectedId =
      state.selectedId !== null && state.selectedId in run.graph.nodes
        ? state.selectedId
        : null;
    // New notes on the same code should not undo folding or move the tree.
    const sameTree =
      state.run !== null &&
      JSON.stringify(state.run.graph.rows) === JSON.stringify(run.graph.rows);
    // Ticks are saved but folds are not, so a fresh tree folds what is already reviewed.
    // Failing to read the ticks should not cost the tree.
    const reviewed = await loadReviewed(run).catch((): Reviewed => ({}));
    if (id !== latestLoad) return;
    update({
      run,
      selectedId,
      reviewed,
      review: readReview(run.graph.source.url),
      collapsed: sameTree ? state.collapsed : foldedByReview(run, reviewed),
      viewport: sameTree ? state.viewport : null,
      loading: false,
    });
  } catch (cause) {
    if (id !== latestLoad) return;
    runJson = null;
    update({
      run: null,
      loading: false,
      error: cause instanceof Error ? cause.message : String(cause),
    });
  }
}
