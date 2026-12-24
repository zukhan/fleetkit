# Context autopilot

A long session gets slower, more expensive and less accurate as its context fills. The context
autopilot watches each main session's context size, tells the session when to wrap up, stops it
at a hard line, and moves it into a fresh context through a short written checkpoint.

## What it does

Context in use is `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` of the
latest usage row, read from the hook payload when it carries usage and otherwise from the tail
of the transcript. If no usage can be read, the autopilot does nothing.

| Line | Default | What happens |
|---|---|---|
| Soft | 150k, and at least `min_gain` above the floor | One short advisory to the model, at most once per cooldown. |
| Hard | 300k | Stop is blocked. Bash, Agent, Task and SendMessage are refused. Read, Write, Edit and a plain `fleet ctx ...` command still work, so the session can checkpoint. |

The handoff has four steps.

1. **Checkpoint.** The session fills in `fleet/RESUME_STATE.template.md` (written by `fleet init`;
   the plugin's own copy is used when it is missing) and saves it inside the project, for example
   as `RESUME_STATE.md` in the worktree root. Add `RESUME_STATE.md` to `.gitignore`: an untracked
   checkpoint otherwise makes `fleet wt done` stop and ask for `--discard-untracked`.
2. **Stage.** The session runs `fleet ctx stage --checkpoint RESUME_STATE.md` and ends its turn.
3. **Clear.** At the next Stop a detached child types `/clear` and then one resume line into the
   session's terminal.
4. **Resume.** The fresh session's SessionStart hook injects a five-line resume contract and the
   checkpoint body. The handoff is used exactly once.

Subagents are left alone. Their bound is the agent cap.

## Commands

```
fleet ctx status [--json]
fleet ctx stage --checkpoint <path> [--resume "<one line>"]
fleet ctx floor
fleet ctx cancel
```

`status` prints tokens in use, the floor, both lines, whether a handoff is staged, which typer
would be used and whether the last typer run failed.

`stage` refuses a checkpoint that is missing, empty, not text, larger than
`context.checkpoint_max_bytes`, or outside the worktree, the primary clone and the state dir.
`--resume` sets the line typed after `/clear`. It must be one plain line: at most 200 characters,
only letters, digits, spaces and `. , : ' " ( ) _ - / = + @ %`, and no leading `/`, `!`, `#`, `&`
or `-`. Any other line is not typed. The built-in default line is used instead and `stage` prints
one warning. The same rule applies to `context.resume_line`.

```
fleet ctx stage --checkpoint RESUME_STATE.md --resume "Resume the importer work from the checkpoint."
```

`floor` records the current context size as the baseline after a resume. A resumed session runs
it once after its required reads. The soft line then sits `min_gain` above that baseline, so a
session that needs 120k just to load its files is not nagged at 150k.

`cancel` drops the staged handoff.

Every verb takes `--session <id>`. Without it the session id comes from `FLEETKIT_SESSION_ID`,
then `CLAUDE_CODE_SESSION_ID`, then the session registry.

## Why a typer exists

Claude Code has no supported way for a hook to clear a session. A hook can add context, refuse a
tool call or block a stop, but only the person at the keyboard can run `/clear`. So the autopilot
types it, the way a person would:

- **tmux:** `tmux send-keys` to the pane in `TMUX_PANE`.
- **iTerm2 (macOS):** AppleScript addressed to the session whose unique id is in
  `ITERM_SESSION_ID`. macOS asks once for permission to control iTerm2.

The typer runs as a detached process, so the Stop hook returns at once. It waits a few seconds,
types `/clear`, waits again, then types the resume line. It only ever types `/clear` and the
sanitized resume line (one line, no control characters, at most 500 characters). Before each line
it rereads the handoff and stands down if the handoff was cancelled or changed.

`/clear` starts a new session id but keeps the same Claude Code process. The fresh session finds
the handoff by where it runs: the Claude Code process id (`CLAUDE_PID` in the hook environment),
else the tmux pane, else the iTerm2 session, else the working directory. Another Claude Code
process cannot take it, even one started from the same terminal. The working directory is the
weakest key: two sessions with no process id, no terminal id and the same directory could take
each other's handoff.

## When typing is impossible

With no tmux pane and no iTerm2 session, in a headless session, when the ownership check fails, or
with `context.typer = "none"`, nothing is typed. The human sees one message: type `/clear` to continue from the checkpoint. The
handoff still resumes when they do, or on the first prompt after the clear. If they quit and
start Claude Code again instead, that is a new process and it does not inherit the handoff: point
it at the checkpoint file by hand.

If the detached typer fails (the terminal did not answer, permission was refused), a hook cannot
tell the human, because no hook is running. The session sits at its prompt with the handoff
staged. `fleet ctx status` shows the failure, and the next prompt typed into that session shows
the same "type `/clear`" message. A prompt that arrives in the old session without a clear does
not consume the handoff. The next Stop tries the typer again.

A handoff that nobody resumes within one hour is dropped.

## The built-in alternative

Projects that do not want anything typed into a terminal can set

```toml
[context]
typer = "none"
```

and rely on Claude Code's own compaction, started earlier with the environment variable
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` (a token count). Compaction summarizes the conversation in
place. It needs no terminal access, but the session does not choose what survives. The soft
advisory and the hard line keep working either way. To switch the whole subsystem off, set
`enabled = false`.

## Config

```toml
[context]
enabled = true
soft = 150000                 # advisory line, tokens
hard = 300000                 # hard stop line, tokens (0 switches it off)
min_gain = 100000             # the soft line is at least this far above the floor
cooldown_minutes = 10         # at most one advisory per this many minutes
typer = "auto"                # auto, tmux, iterm, none
checkpoint_max_bytes = 20000
resume_line = "Resume from the injected checkpoint."
```

`type_delay` (seconds before each typed line, default 3) is read if present.

## How it fails

- **Usage cannot be read:** no advisory and no hard stop for that event.
- **A handler raises:** the dispatcher logs it to `log/hooks.log` and carries on.
- **A Stop that already follows a block:** it is never blocked a second time, so a session cannot loop.
- **Background tasks still running at Stop:** the clear waits for a later Stop.
- **The checkpoint is deleted after staging:** the handoff is dropped and the hard line applies again.
- **The checkpoint is longer than the injection limit:** the body is cut and the text says to
  read the rest from the file.
- **Headless sessions:** a session started with `claude -p` or through an SDK has no input box,
  but it inherits the terminal variables of whatever started it. Typing there would put `/clear`
  into the parent's pane, so a session whose `CLAUDE_CODE_ENTRYPOINT` starts with `sdk` is never
  typed at. Its handoff stays staged, the manual message is shown, and `fleet doctor` says the
  session is headless.
- **Handoff staged without a process id:** if `CLAUDE_PID` was not known when the handoff was
  staged, it is filed under the tmux pane or iTerm2 session. The fresh session looks under its
  process id first and then under those. In that case only, two sessions that share one terminal
  can still collide.
- **Supported terminals:** tmux, and iTerm2 on macOS. Every other terminal, including an editor's
  built-in terminal, gets the manual message.
- **Ownership check:** `TMUX_PANE` and `ITERM_SESSION_ID` are inherited by anything started from
  a pane, so they are not trusted alone. tmux is used only when the pane's root process is the
  Claude Code process or one of its parents. iTerm2 is used only when `TERM_PROGRAM` is
  `iTerm.app`, there is no tmux pane, and the iTerm2 session reports the tty the Claude Code
  process runs on. A check that fails or cannot be made means no typer. `fleet doctor` and
  `fleet ctx status` name the typer, or say why there is none.
- **Typing is skipped when the check fails later:** right before each line the typer checks that
  the Claude Code process recorded at staging is still running and that the terminal still hosts
  it. If not (the person quit or suspended Claude Code during the delay), nothing is typed, the
  handoff goes back to staged, and one line is written to `log/ctx.log` in the state dir.
- **The skipped typer writes without the lock:** when it puts the handoff back to staged, the
  typer process rewrites the session's context state file without taking the `ctx` lock. A hook
  of the same session that writes the file in the same instant can lose its update, or undo
  this one. The window is a few milliseconds.
- **Not tested end to end:** the test suite stubs tmux, iTerm2 and `ps`. Real typing into tmux
  and iTerm2 has not been exercised by it. Try a handoff in your own terminal before relying on it.
- **A hard line below the resume baseline:** once a floor is recorded, the hard line is never
  lower than the floor plus `min_gain`.
- **Testing:** with `FLEETKIT_DRYRUN=1` nothing is typed. Each would-be run is one JSON line in
  `ctx/dryrun.log` in the state dir.

State lives under `ctx/` in the state dir. `fleet prune` removes state for sessions not seen for
seven days, consumed handoffs and stale terminal pointers.
