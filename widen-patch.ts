// Adds unchanged lines around every hunk of a one-file patch.

type Hunk = { oldStart: number; newStart: number; body: string[] };

const HUNK_HEADER = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

function parseHunks(rows: string[]): { header: string[]; hunks: Hunk[] } {
  const header: string[] = [];
  const hunks: Hunk[] = [];
  for (const row of rows) {
    const match = HUNK_HEADER.exec(row);
    if (match) {
      hunks.push({ oldStart: Number(match[1]), newStart: Number(match[2]), body: [] });
    } else if (hunks.length > 0) {
      hunks[hunks.length - 1].body.push(row);
    } else {
      header.push(row);
    }
  }
  return { header, hunks };
}

const newLength = (hunk: Hunk) => hunk.body.filter((row) => row[0] !== "-").length;
const oldLength = (hunk: Hunk) => hunk.body.filter((row) => row[0] !== "+").length;

/**
 * `newText` must hold the file the patch applies to. Lines between hunks are the
 * same on both sides, so context always comes from it. Hunks that meet are merged.
 */
export function widenPatch(patch: string, newText: string, extra: number): string {
  if (extra <= 0) return patch;
  const rows = patch.replace(/\n$/, "").split("\n");
  const { header, hunks } = parseHunks(rows);
  const lines = newText.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  const context = (from: number, to: number) =>
    lines.slice(from - 1, to - 1).map((line) => ` ${line}`);

  const merged: Hunk[] = [];
  for (const hunk of hunks) {
    const previous = merged[merged.length - 1];
    const previousEnd = previous ? previous.newStart + newLength(previous) : 1;
    const gap = hunk.newStart - previousEnd;
    if (previous && gap <= 2 * extra) {
      previous.body.push(...context(previousEnd, hunk.newStart), ...hunk.body);
      continue;
    }
    if (previous) previous.body.push(...context(previousEnd, previousEnd + extra));
    const before = Math.min(extra, gap);
    merged.push({
      oldStart: hunk.oldStart - before,
      newStart: hunk.newStart - before,
      body: [...context(hunk.newStart - before, hunk.newStart), ...hunk.body],
    });
  }
  const last = merged[merged.length - 1];
  if (last) {
    const end = last.newStart + newLength(last);
    last.body.push(...context(end, Math.min(end + extra, lines.length + 1)));
  }
  const output = merged.flatMap((hunk) => [
    `@@ -${hunk.oldStart},${oldLength(hunk)} +${hunk.newStart},${newLength(hunk)} @@`,
    ...hunk.body,
  ]);
  return `${[...header, ...output].join("\n")}\n`;
}
