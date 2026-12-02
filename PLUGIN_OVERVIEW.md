See what a PR or a local change touched, as a call tree you can click through.

## What you get

- A **Flow Explorer** page: enter a PR or a folder and get a top-down tree of the
  functions it added, changed or removed.
- A button in every thread's header that opens the tree for that thread's folder,
  including uncommitted work.
- Each function's diff under the tree, with arrows to expand the rest of the file,
  and a way to read the whole file there. The file's path opens it as its own tab.

## How it works

The plugin reads the code with a small Python program on this machine, using `git` and
`gh`. It needs `python3`, `gh` for PRs, and `node` for TypeScript. PRs with no local
checkout are downloaded to `~/.cache/flow-explorer`.

Questions about one function, or about the whole change from the box above the tree, are
answered right there by Claude, through the `claude` command, with only read-only tools in
that checkout. For a local folder, **allow edits** lets it
change files there too. Each change lists the files it touched and can be undone; a file
you changed again since is left alone.

**suggest split** asks Claude whether the change should become smaller PRs, reasoning about
what a reviewer has to understand, with measures such as changed lines, added branches and
independent parts as evidence. The proposal is then checked against the call tree.

The **describe** button is the one thing that sends code off the machine: it gives the
change's diffs to Claude through the `claude` command to write short notes.

Comments and reviews on a PR are posted through `gh`, under your GitHub account, only after
a preview and a separate click. Comments not sent yet are kept on this device.

Python, TypeScript and JavaScript are understood. Dynamic calls are not traced, and in TypeScript neither are methods called on a variable holding an instance.
