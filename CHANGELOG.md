# Changelog

## 0.1.0

First release.

- Context autopilot: soft and hard lines, staged checkpoints, typed `/clear` through tmux or iTerm2, resume injection.
- Guards: destructive delete, primary-clone writes, protected paths, ask-human redirect.
- Subagent context and turn caps.
- Claims, per-change worktrees, the coordinator inbox, builder mode, the change-only sweep.
- Guarded landing with in-memory merge and preflights, the protected-branch hook, the failure ledger, the continuous watch with bisect. An optional push after each landing (`land.auto_push`), with `fleet land status --push` to retry a failed one.
- Second-model consults, blind reviews with a parsed verdict, verify and build jobs. On macOS the job runs in an outer sandbox (`sandbox-exec`), and `second.sandbox_writable` lists extra directories it may write. Linux and Windows have no outer sandbox.
- Role skills (chief, lane, fixer, tester, designer) and subagent types (builder, mechanic, reviewer).
- `fleet init` (with `--commit` to commit the files it writes), `fleet doctor`, `fleet lint`, `fleet prune`.
