<!-- Open work, one row per line, top row first: - [ ] <slug>: <what> (lane: <name or ->, tier: <1|2|3>)
     The slug names the branch and worktree (`fleet wt new <slug>`). It claims the row and refuses when another session has it.
     That lane writes its name in place of "-" and ticks the row "- [x]" in its worktree, before landing. `fleet prune` moves ticked rows to archive/. -->
