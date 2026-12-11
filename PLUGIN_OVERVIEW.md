## What you get

- A **Flow Explorer** page: enter a PR or a folder and get a top-down tree of the functions
  the change added, changed or removed, from its entry points down to what they call.
- A button in every thread's header that opens the tree for that thread's folder,
  including uncommitted work.
- Each function's diff beside the tree, with arrows to expand the rest of the file.
  Tick a function as reviewed and its branch folds away; the tick resets if it changes again.
- Test files, settings and other changed files listed under the tree, each reviewable too.
- Marks on what changed since your last push. A branch stacked on another branch is
  compared with that branch, not with main.

## Ask, describe and split

**Ask** answers questions about one function, or about the whole change, right beside it.
For a local folder, **allow edits** lets it change files there too; each change lists the
files it touched and can be undone.

**describe** writes a one-line note per function and a summary of the change.

**suggest split** says whether the change should become smaller PRs, reasoning about what a
reviewer has to understand, and checks the proposed order against the call tree.

These three send the change's code to Claude through the `claude` command, under your own
Claude account. Apart from them and what you post to GitHub, your code stays on this machine.

## Only use Ask on PRs you trust

Text in a PR, such as its code, comments or description, can try to give instructions to
the agent that reads it. Ask runs in the checkout itself: it can read files in that folder,
and with **allow edits** it can change them. describe and suggest split get the diffs only,
with no tools. Viewing the tree and commenting by hand run no agent.

## GitHub

Comments, whole-file comments and reviews (Comment or Approve) are posted through `gh`,
under your GitHub account, only after a preview and a separate click. Comments not sent yet
are kept on this device.

## Requirements

- `python3` and `git`.
- `gh`, signed in, for PRs and comments. A PR reuses a clean checkout you already have,
  or is downloaded to `~/.cache/flow-explorer`.
- `node` for TypeScript and JavaScript.
- Claude Code's `claude` command for Ask, describe and suggest split.

Python, TypeScript and JavaScript are understood. Dynamic calls are not traced, and in
TypeScript neither are methods called on a variable holding an instance.
