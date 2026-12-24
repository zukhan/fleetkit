# Guards and agent caps

fleetkit checks every tool call before it runs (the `PreToolUse` hook). Two modules can refuse a call: `guards` and `agentcap`. A refusal is shown to the model with the reason and the command to use instead.

## What these are, and what they are not

The guards are a seat belt against accidents, not a security boundary. They stop mistakes by a cooperating model: a wrong directory, a `cd` that failed, an edit in the wrong clone. They read the command text and make a best effort to work out what it will touch.

A model, script or person that wants to get around them can. A delete inside a script file, a Python `shutil.rmtree`, an alias, or a path built at run time is not seen. Do not rely on the guards to contain hostile code or to protect secrets. Use operating system permissions and Claude Code's own permission rules for that.

## The four guards

They run in this order. The first refusal wins.

### 1. Protected paths

Config: `guards.protected_paths` (list, default empty, which turns the check off).

Refuses any tool call whose `file_path`, `path` or `notebook_path` resolves inside a listed path, and any Bash command that names one. For Bash the command is compared as written and with `~`, `$HOME` and `${HOME}` expanded, so `cat ~/vault/x` and `ls $HOME/vault` are both caught.

```toml
[guards]
protected_paths = ["~/vault", "/srv/customer-data"]
```

Limit: a Bash command that reaches the path without naming it (a relative path after `cd ..`, a variable) is not caught.

### 2. Destructive delete

Config: `guards.destructive_delete` (default `true`), `guards.allowed_delete_roots` (list, default empty).

It looks at Bash commands for recursive deletes:

- `rm` with `-r`, `-R` or `--recursive`
- `find` with `-delete`, or with `-exec rm`
- `git clean` with `-f` and any of `-d`, `-x`, `-X` (not a dry run)
- `xargs rm -r`

`rmdir`, a plain `rm file` and `git clean -f` are not checked.

**The rule.** You may delete named things inside the project, a worktree or a temp directory. You may not delete the project root as a whole, `.git`, your home directory, or anything outside.

In detail, a target is allowed when it is:

- strictly inside the primary clone, and not `.git` or inside it
- a linked worktree of the repository, or anything inside one
- strictly inside a temp directory: `/tmp`, `/private/tmp`, `/var/tmp`, `$TMPDIR`
- strictly inside a path in `guards.allowed_delete_roots`

A wildcard is judged in two ways:

- A wildcard with no letter or digit in it (`*`, `./*`, `*.*`, `?*`, `*/`) stands for the whole directory it expands in. It is allowed inside the project (`build/*`) and refused at the project root.
- A wildcard that keeps a letter or digit (`*.egg-info`, `*/__pycache__`, `.*_cache`) is allowed in the project root, inside the project, in a worktree and in a temp directory. It is refused when it can match `.git` (`.*`, `.g*`), the primary clone itself (`../pro*`), or entries of your home directory or of any directory outside.

`find` at the project root needs a test that narrows it: a name test (`-name`, `-path`, `-regex`) or a time, size or owner test (`-mtime`, `-newer`, `-size`, `-empty`). `-type` alone does not count, and neither does a negated test. A test that can match `.git` is refused. So is a `-name` or `-iname` test that matches a top-level entry of the `.git` directory below the start (`logs`, `hooks`, `config`) or a pack file (`*.pack`, `*.idx`), unless the command has `-not -path './.git/*'` and no `-o`. Below the root (`find build -delete`) no test is needed.

`git clean` is judged by its pathspec, or by the directory it runs in when there is none.

Not refused, run in the primary clone:

```
rm -rf build/ dist/ *.egg-info
rm -rf build/*
rm -rf */__pycache__ .pytest_cache
rm -rf "$PWD/build"
cd build && rm -rf *
find . -name '*.pyc' -delete
find . -name __pycache__ -exec rm -rf {} +
find . -not -path './.git/*' -name '*.orig' -delete
find build -delete
git clean -fdx build
rm -rf /tmp/job
rm -rf ../proj-feature        (a linked worktree)
```

In a linked worktree, `rm -rf *` and `git clean -fdx` are not refused either.

Refused:

```
rm -rf /        rm -rf ~        rm -rf ~/Documents
rm -rf .        rm -rf *        rm -rf ./*        rm -rf *.*        (at the project root)
rm -rf .*       rm -rf .git     rm -rf ..         rm -rf ../pro*
find . -delete
find . -type f -delete
find . -name .git -exec rm -rf {} +
find . -path ./.git -prune -o -name '*.orig' -delete
find ~ -name '*.pyc' -delete
git clean -fdx                  (in the primary clone)
ls | xargs rm -rf
cd /tmp/job; rm -rf *           (the cd may fail: use &&)
rm -rf "$TARGET"
rm -rf /tmp                     (a temp root itself)
```

The parser splits the command on `;`, `&&`, `||`, `|` and newlines. It joins continuation lines, drops comments and heredoc bodies, follows `cd`, `pushd`, `popd` and `git -C`, and looks inside `bash -c '...'`, `sh -c`, `zsh -c`, `eval`, backticks, a quoted `$( ... )` and a heredoc fed to a shell. It skips prefixes such as `sudo -u root`, `env VAR=x`, `timeout 60`, `nice` and `command`. It expands `~`, `$HOME`, `$PWD`, `$(pwd)`, `$TMPDIR` and `{a,b}` lists, and resolves symbolic links.

After `cd dir; rm -rf *` the guard checks both `dir` and the directory before the `cd`, because the `cd` may fail. Join them with `&&` and only `dir` is checked.

**The one fail-closed case.** Everything else in fleetkit fails open: if a check cannot decide, the call goes ahead. A recursive delete is the exception. If the command has one and a target cannot be worked out, it is refused. The message says how to proceed: run it again with a literal absolute path for each target.

**Known limits.**

- A delete through a shell variable set earlier is refused, because the guard does not track variables. `tmp=$(mktemp -d)` followed by `rm -rf "$tmp"` is refused, and so is `for d in build dist; do rm -rf "$d"; done`. Write the literal path. The same goes for any other command substitution, a `{1..3}` sequence, and a `cd` to a place the guard cannot work out.
- `rm -rf *.*` at the project root is refused, although it would not match `.git`: a wildcard with no letter or digit is treated as the whole directory.
- The guard checks a `find` name test only against the name `.git`, the top-level entries of the `.git` directory and pack files. `find . -name logs -exec rm -rf {} +` is refused, because it would remove `.git/logs`. A name that matches only deeper entries is not caught: `find . -name main -delete` is allowed and removes `.git/refs/heads/main`. Tests that are not name tests are not checked either: `find . -newer stamp -delete` and `find . -size +1M -delete` at the project root are allowed, and `find` descends into `.git`. To keep `find` out of `.git`, add `-not -path './.git/*'`. The `-path ./.git -prune -o ...` form is refused, because the guard does not work out what `-prune` does.
- `xargs rm -r` is always refused, because the targets are not in the command.
- Only the commands listed above are checked. `rsync --delete`, `git reset --hard`, `mv`, a redirect over a file, a script file and other languages are not.

```toml
[guards]
allowed_delete_roots = ["~/scratch", "/mnt/build-cache"]
```

A relative entry is taken from the primary clone. `/` and your home directory are ignored as roots.

### 3. Primary write

Config: `guards.primary_write` (default `true`). It also needs `project.worktrees = true` (the default).

The primary clone holds the protected branch and must stay clean so that `fleet land integrate` works. This guard refuses:

- `Write`, `Edit`, `MultiEdit` and `NotebookEdit` on a file that git tracks in the primary clone. Untracked and ignored files stay writable.
- Bash `git add`, `commit`, `checkout <something>`, `switch`, `stash`, `reset`, `merge`, `rebase` and `cherry-pick` when the command runs in the primary clone, after following `cd` and `git -C`.

Read-only git (`status`, `log`, `diff`, `stash list`, a bare `git checkout`) is allowed. Commands that start with `fleet` are never refused: `fleet land integrate` moves the protected branch itself.

The refusal names the fix:

```
fleet wt new <slug>
```

Then edit the file's copy in the new worktree and land it with `fleet land integrate <slug>`.

**Before the setup is committed.** Just after `fleet init`, `fleet.toml` and the ledger directory are not committed yet, and a new worktree would not have them. The refusal then says so instead of pointing at a worktree:

```
fleet.toml and fleet/ are not committed yet, so a new worktree would not have them: run
`fleet init --commit`, or ask the person to commit them in their own terminal.
```

`fleet init --commit` commits those files on the protected branch and is not refused. After it, the normal refusal applies.

Optional key `guards.primary_write_allow` (list of glob patterns relative to the primary root, default empty) lets named tracked files be edited in place:

```toml
[guards]
primary_write_allow = ["fleet/*.md"]
```

The file check costs one `git ls-files` call per write to the primary clone. Writes elsewhere cost nothing.

### 4. Ask-human redirect

Config: `guards.ask_human`, `"allow"` (default) or `"redirect"`.

With `"redirect"`, `AskUserQuestion` is refused, because a question on screen stalls a session when nobody is watching it. The refusal tells the session to:

1. send the question, the options and its own recommendation to the chief: `fleet inbox send "..."`
2. add one row to the decisions file (`<ledgers.dir>/decisions.md`) in its worktree, with the decision it is proceeding on
3. carry on

The registered chief session is exempt, since it is the one that talks to the human.

## Agent caps

Config: `agents.context_warn` (default 125000), `agents.context_cap` (default 150000), `agents.turn_caps` (table of agent type to a number), `agents.uncounted_tools` (default `["SubagentHandback", "ToolSearch"]`).

A subagent that runs too long costs a lot and returns little. Inside a subagent:

- **Context warning.** At `context_warn` tokens the subagent is told once to write its files and report.
- **Context cap.** At `context_cap` tokens every tool call is refused except `Write` and `Edit`, so it can still save its work.
- **Turn cap.** Each tool call counts as one turn. When the count reaches the cap for the agent's type, every further call is refused with "turn cap reached", `Write` and `Edit` included. One advisory is given shortly before. A type with no entry has no turn cap.

A refusal tells the subagent to stop working and deliver its final report now, through its report tool if it has one, otherwise as its final message.

Tools named in `uncounted_tools` are never counted as turns and never refused by either cap. The defaults are calls Claude Code makes for the subagent: `ToolSearch` loads tool schemas, and `SubagentHandback` delivers the final report to the parent. Keep the report tool in the list. Without it a subagent that has spent its cap cannot hand in its report, and the parent is told the subagent ended without one.

In the parent session, `SendMessage` to an agent that has spent a cap is refused, because the message would resume the same full context. Start a fresh agent with a short brief instead. The agent is matched by its id. A message addressed to an agent by name is not matched and goes through.

```toml
[agents]
context_warn = 100000
context_cap = 120000

[agents.turn_caps]
"fleetkit:builder" = 100
"my-reviewer" = 20
```

A cap that is not a positive number means no cap.

Context is read from the subagent's own transcript, found from the hook's `agent_id` and `transcript_path`. If it cannot be found, the context checks do nothing and the turn cap still works. The parent's transcript is never used in its place.

State is one small file per agent, `<state>/agents/<agent-id>.json`, holding the agent id and type, turns, tokens and whether it is capped. The count is kept when the subagent stops, because Claude Code reports a stop several times for one agent and a stopped agent can be resumed. A resumed agent carries on from its old count. `fleet prune` deletes records older than 7 days.

## Turning things off

| To turn off | Set |
|---|---|
| Protected paths | `guards.protected_paths = []` |
| Destructive delete | `guards.destructive_delete = false` |
| Primary write | `guards.primary_write = false`, or `project.worktrees = false` |
| Ask-human redirect | `guards.ask_human = "allow"` |
| Context warning or cap | `agents.context_warn = 0`, `agents.context_cap = 0` |
| A turn cap | remove the type from `agents.turn_caps`, or set it to `0` |
| Everything, for one session | start it with `FLEETKIT_DISABLE=1` |

`FLEETKIT_DISABLE` turns off every fleetkit hook. Unset, empty, `0`, `false`, `no` and `off` (in any case, spaces around the value ignored) leave the hooks on. Any other non-empty value disables them.

`fleet.toml` is read from the primary clone, so a change takes effect when it lands on the protected branch.

## How it fails

- A guard that raises an error is logged to `<state>/log/hooks.log` and skipped. `fleet doctor` reports logged errors. The same holds when the agent count cannot take its lock within 5 seconds: the call goes ahead uncounted.
- A false refusal of a delete: use a literal absolute path, join `cd` with `&&`, name the entries instead of a bare wildcard, add the directory to `guards.allowed_delete_roots`, or ask the human to run the command.
- A false refusal of a write in the primary clone: do the work in a worktree, or add a pattern to `guards.primary_write_allow`.
- To see what a guard decides without running anything, feed it a hook payload:

```
echo '{"cwd": "'"$PWD"'", "tool_name": "Bash", "tool_input": {"command": "ls build"}}' | fleet hook PreToolUse
```

No output means the call is allowed.
