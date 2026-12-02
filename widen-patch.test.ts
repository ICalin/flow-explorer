import assert from "node:assert/strict";
import { test } from "node:test";
import { widenPatch } from "./widen-patch.ts";

const file = Array.from({ length: 30 }, (_, index) => `line ${index + 1}`).join("\n") + "\n";
const hunk = (at: number) => [`@@ -${at},1 +${at},1 @@`, `-old ${at}`, `+line ${at}`];
const patch = (...hunks: string[][]) => `--- a/f\n+++ b/f\n${hunks.flat().join("\n")}\n`;

test("adds the same number of lines above and below", () => {
  const widened = widenPatch(patch(hunk(10)), file, 2);
  assert.equal(
    widened,
    "--- a/f\n+++ b/f\n@@ -8,5 +8,5 @@\n line 8\n line 9\n-old 10\n+line 10\n line 11\n line 12\n",
  );
});

test("stops at the start and the end of the file", () => {
  const top = widenPatch(patch(hunk(2)), file, 5);
  assert.match(top, /^@@ -1,7 \+1,7 @@$/m);
  const bottom = widenPatch(patch(hunk(29)), file, 5);
  assert.match(bottom, /^@@ -24,7 \+24,7 @@$/m);
  assert.doesNotMatch(bottom, /line 31|^ $/m);
});

test("merges hunks that meet", () => {
  const widened = widenPatch(patch(hunk(10), hunk(14)), file, 2);
  assert.equal(widened.match(/^@@/gm)?.length, 1);
  assert.match(widened, /^@@ -8,9 \+8,9 @@$/m);
  assert.match(widened, /^ line 12$/m);
});

test("keeps hunks that stay apart", () => {
  const widened = widenPatch(patch(hunk(5), hunk(20)), file, 2);
  assert.equal(widened.match(/^@@/gm)?.length, 2);
  assert.match(widened, /^@@ -18,5 \+18,5 @@$/m);
});

test("keeps line offsets when a hunk changes the length", () => {
  const added = ["@@ -5,0 +6,2 @@", "+line 6", "+line 7"];
  const widened = widenPatch(patch(added), file, 1);
  assert.match(widened, /^@@ -4,2 \+5,4 @@$/m);
});

test("zero leaves the patch alone", () => {
  assert.equal(widenPatch(patch(hunk(10)), file, 0), patch(hunk(10)));
});
