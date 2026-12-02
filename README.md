# Flow Explorer

A BB plugin and a CLI that show what a PR or a local change touched, as a call tree.

To use it, install it from Git:

```
bb plugin install git:https://github.com/ICalin/flow-explorer.git@main
```

Then set "Folders that hold your repos" in the plugin's settings, or run
`bb plugin config flow-explorer set repoFolders ~/code`. A PR then reuses a clean checkout
already at its commit, and is downloaded to a cache only when there is none.

To work on it, from this folder:

```
npm install
bb plugin install .   # registers this folder
bb plugin dev         # rebuilds and reloads on save
```

- `server.ts`: runs the CLI and returns its graph over RPC.
- `app.tsx`: the page, the node details and the thread header button.
- `flow-tree.tsx`: draws the tree.
- `cli/`: the Python CLI, which also works without BB. See `cli/README.md`.

Tests: `bin/test` covers the CLI and `widen-patch.ts`.
