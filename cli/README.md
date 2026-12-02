# flow

Shows a call tree of what a PR or a local change touched, for Python, TypeScript and
JavaScript. Python needs only the standard library. TypeScript also needs `node`, and the
`typescript` package from `npm install` in the project root.

```
bin/flow https://github.com/owner/repo/pull/123   # or owner/repo#123
bin/flow                                          # this folder: changes vs origin/main
bin/flow path/to/checkout --base origin/release   # another folder or base
bin/flow --entry path/file.py:function            # start from one function
```

Add `--describe` for short AI notes on the change. This sends the diffs to Claude using
the `claude` command, and the notes are saved per function so unchanged code is not sent
again. Add `--open` to open the page. By default it is written to `~/.cache/flow-explorer/out/`.

## Where the code comes from

- **Local folder:** the page reads that folder, including uncommitted and new files.
  It says whether the folder is the main checkout or a git worktree, and "Open in Zed"
  opens that same folder.
- **PR:** it uses a clean checkout or worktree of the repo already at the PR's commit,
  found under `FLOW_REPO_DIRS` (colon-separated folders, none by default; in BB, the
  plugin's "Folders that hold your repos" setting). Otherwise it downloads a
  cached copy to `~/.cache/flow-explorer`. `--checkout PATH` and `--no-reuse` override this.

Local mode does not fetch, so run `git fetch` first if `origin/main` may be old.

## Limits

Calls are found by reading the code, so dynamic calls (getattr, queues, Lambda to Lambda)
are missing. TypeScript has no type checking, so a method called on a variable holding an
instance is missing too. The page loads Cytoscape from unpkg, so it needs internet.

Tests: `bin/test`
