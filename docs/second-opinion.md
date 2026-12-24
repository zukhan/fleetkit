# Second opinion (`fleet ask`)

`fleet ask` sends a question, a review or a build job to a second model through that model's command-line tool.

## Why a second model

The author of a change reads it with the plan already in mind, so the author's context hides the gaps. A second model that gets only the artifact and a fixed prompt reads it cold. Reviews here are blind by construction: a fresh process, a throwaway checkout, and nothing about what the author concluded.

## Jobs

```
fleet ask consult "<question>" [--file F ...] [--out PATH]
fleet ask review-spec <spec file> [--round N] [--force-round] [--json]
fleet ask review-code [--base <ref>] [--head <ref>] [--spec <file>] [--round N] [--force-round] [--json] [-- <path> ...]
fleet ask verify <review file> [--base <ref>] [--head <ref>] [--json] [-- <path> ...]
fleet ask build --prompt <brief file> [--workdir <dir>]
```

- **consult** asks a free-form question, read-only, in the current worktree. Each `--file` is inlined (cut at 100,000 bytes). The answer is printed and saved under `<state>/consults/`. `--out` writes a second copy.
- **review-spec** sends the fixed template plus the spec text. Nothing else is sent.
- **review-code** sends `git diff <merge-base>..<head>` with a stat summary. The base defaults to the protected branch and the head to `HEAD` of the current worktree. Uncommitted changes are not reviewed. `--spec` adds the spec as context. Paths after `--` narrow the diff.
- **verify** is a short re-check. It sends the findings from a saved review and the current diff, and asks whether each blocking finding is fixed. It does not count against the round budget.
- **build** runs the second model with write access in a worktree and prints its final message, then `git status --short` and `git diff --stat`. It never commits. It refuses to run in the primary clone when `project.worktrees` is true. When builder mode is `claude` it prints one line saying so and continues.

Examples:

```
fleet ask consult "Should retries live in the client or the queue?" --file docs/queue.md
fleet ask review-spec docs/specs/export.md
fleet ask review-code --spec docs/specs/export.md
fleet ask review-code --round 2 -- src/export
fleet ask verify .git/fleetkit/reviews/review-code-20250101T120000Z-r2.md
fleet ask build --prompt briefs/export-step-1.md
```

The three review jobs run in a detached worktree of `<head>` under `<state>/reviews/tmp/`, removed afterwards. The reviewer sees the exact committed tree, not the author's uncommitted files. Whether it can write anything is decided by the sandbox described below.

## Verdict contract and exit codes

The review templates demand a first line `VERDICT: APPROVE` or `VERDICT: CHANGES_REQUESTED`, then one list item per finding: `- BLOCKING | location | paragraph` or `- NOTE | location | paragraph`. A finding is BLOCKING only if shipping it would lose data, break users, or be wrong in a way a later change cannot cheaply fix.

The parser accepts any case, markdown bold or headings, leading whitespace, and a verdict anywhere in the first 10 non-blank lines. It does not guess, and it only ever moves a verdict away from approve. Rules:

- No verdict line in the first 10 non-blank lines, or two that disagree: unparseable (exit 4). A reply that only sounds positive is not an approval.
- `CHANGES_REQUESTED` stands as written, however the findings are spelled and even when none could be counted. It is never turned into an approval.
- `APPROVE` with at least one counted BLOCKING finding becomes `CHANGES_REQUESTED`. The verdict line then ends with the reason in brackets.

A finding is counted when a line starts with `BLOCKING`, `BLOCKER` or `NOTE` as a label: in capitals, inside markup such as `**Blocking**` or `[blocker]`, or followed by `:` or `|`. A list marker, number or heading mark before it is ignored. A sentence that merely starts with the word, a bare heading with nothing after it, and `BLOCKING: none` are not counted. The counts are for the reader. Only the two rules above change the exit code.

| Exit | Meaning |
|---|---|
| 0 | approve, or success for `consult` and `build` |
| 2 | changes requested |
| 3 | refused before anything was sent (bad input, round budget, usage error, tool not installed) |
| 4 | the tool failed, timed out, said nothing, or the reply was unparseable |

A usage error exits 3 here, not 2, so that 2 always means "changes requested".

Each review is saved to `<state>/reviews/<job>-<utc timestamp>-r<round>.md` with a header (job, base, head, round, verdict, counts, the command with the prompt left out). The command prints the path and the verdict line. Read the file for the findings. `--json` prints one object instead, with the keys `job`, `round`, `verdict`, `blocking`, `notes`, `why`, `path`, `exit` and `dryrun`.

## Round budget

`--round N` records which round this is. When N is greater than `second.max_rounds` (default 2) the command refuses: more rounds rarely converge, so decide the remaining findings yourself and record the decision. `--force-round` overrides.

## Presets and custom commands

`second.preset` picks a built-in command:

- `codex` runs `codex exec -C <workdir> --skip-git-repo-check --ephemeral --color never -o <reply file>`, with `-s read-only` or `-s workspace-write`. Under the outer sandbox it runs with `-s danger-full-access`, because its own sandbox cannot nest inside another one. The outer sandbox is then the only limit on it.
- `claude` runs `claude -p --no-session-persistence`, with `--permission-mode plan` (read-only) or `--permission-mode acceptEdits` (build). In a build it can edit files, but its shell commands follow the project's own permission settings.

The prompt always goes in on stdin. A `[second.presets.<name>]` table adds a preset. Its keys:

| Key | Meaning |
|---|---|
| `argv` | the command, as a list; placeholders as below |
| `model`, `effort` | fragments added when `second.models` or `second.efforts` names one for the job |
| `read-only`, `write` | the fragment that selects the tool's own access mode |
| `wrapped` | replaces `read-only` or `write` under the outer sandbox, for a tool whose own sandbox cannot nest |
| `state` | the one directory the tool must write under the outer sandbox, absolute or `~/...` |
| `state_env` | an environment variable that, when set, names that directory instead |
| `sealed` | names inside the state directory that stay read-only, because the tool loads or runs them in a later session |

The `codex` preset sets `state = "~/.codex"`, `state_env = "CODEX_HOME"`, and seals `config.toml`, `managed_config.toml`, `hooks.json`, `hooks`, `plugins`, `skills`, `prompts`, `rules`, `automations`, `shell_snapshots`, `AGENTS.md` and `AGENTS.override.md`. The `claude` preset has no state directory: under the outer sandbox it answers without writing `~/.claude` or `~/.claude.json`. If your version of the tool cannot, add `"~/.claude"` to `second.sandbox_writable`. The risk of doing so: files in that directory are loaded by your other sessions, and only the names on the sealed list below stay read-only.

`second.command`, when not empty, replaces the preset. It is split like a shell command line. Placeholders: `{prompt_file}`, `{reply_file}`, `{workdir}`, `{model}`, `{effort}`, `{mode}` (`read-only` or `write`). The reply is the contents of `{reply_file}` if the tool wrote it, otherwise standard output. A custom command has no state directory and no `wrapped` form: list what it must write in `second.sandbox_writable`, and if its own sandbox cannot nest, turn that off in the template yourself.

```toml
[second]
command = 'mytool run --cwd {workdir} --access {mode} --input {prompt_file}'
```

## Config keys

| Key | Default | Meaning |
|---|---|---|
| `second.preset` | `"codex"` | built-in command to use |
| `second.command` | `""` | custom command template; replaces the preset |
| `second.presets` | `{}` | your own presets, as `[second.presets.<name>]` tables |
| `second.sandbox` | `"auto"` | `auto` wraps the command in `sandbox-exec` on macOS and in nothing elsewhere; `off` never wraps it |
| `second.sandbox_writable` | `[]` | extra directories the sandboxed tool may write, absolute or `~/...`; the sealed list stays read-only inside them |
| `second.timeout_minutes` | `30` | stop the tool's process group after this long (exit 4) |
| `second.max_input_bytes` | `400000` | largest spec, diff or whole prompt that is sent |
| `second.max_rounds` | `2` | round budget |
| `second.models` | `{}` | model per job, for example `review-code = "<model>"`; empty means the tool's default |
| `second.efforts` | `{}` | reasoning effort per job |
| `second.prompts_dir` | `""` | directory in the primary clone whose `<job>.md` files replace the shipped templates |
| `second.autosave_agent_types` | `[]` | subagent types (patterns allowed) whose final message is saved under `consults/` when they stop |
| `second.retain_days` | `30` | `fleet prune` deletes older review and consult files |

fleetkit ships no model names. Set them in `second.models` if you want something other than the tool's default.

## Sandbox and its limits

The outer sandbox exists on macOS only. With `second.sandbox = "auto"` the command is wrapped there in `sandbox-exec`. The profile allows everything, denies all file writes, and then applies these rules in order, a later one winning over an earlier one:

1. Writable: `/tmp` and the system temp directory, the preset's state directory (`~/.codex`, or `$CODEX_HOME`, for the `codex` preset), and each `second.sandbox_writable` entry.
2. Not writable: the primary clone and its git directory, even when the project sits under a temp directory.
3. The working directory: not writable for consult, review and verify. Writable for `build`, except its `.git` entry.
4. Writable: the job's own directory, `<state>/reviews/jobs/<job>-<random>/`, which holds the prompt and the reply file and is removed afterwards.
5. Not writable, whatever was listed above: the sealed list. Under the home directory that is `.claude/settings.json`, `.claude/settings.local.json`, `.claude/hooks`, `.claude/plugins`, `.claude/commands`, `.claude/agents`, `.claude/skills`, `.claude/rules`, `.claude/shell-snapshots`, `.claude/CLAUDE.md`, `.claude/keybindings.json`, `.claude.json`, `.gitconfig`, `.config/git`, and the preset's `sealed` names inside its state directory. A later session, shell or git command would load or run these.
6. Not readable and not writable: every path in `guards.protected_paths`. A relative entry is denied under both the primary clone and the working directory.

Nothing else under the home directory is writable. That includes `~/.claude`, `~/.config`, `~/.cache` and `~/Library/Caches` unless you list them.

A file under `guards.protected_paths` is also refused as a `--file`, spec, brief or review input.

After a `build`, `git status` and `git diff --stat` run in the build directory inside the same sandbox, read-only, with the file-system monitor, hooks, pager, external diff and text conversion programs turned off. If the directory's `.git` entry or git config changed during the build, git is not run there and the command says so.

What it does not protect against:

- **Linux and Windows have no outer sandbox.** There the job runs with only the tool's own read-only or write flag, after one warning line. The same holds with `second.sandbox = "off"`. None of the rules above apply, and `guards.protected_paths` are not sealed from the second model.
- **It is a guard rail on files, not containment.** The profile starts from "allow everything". Starting other programs, talking to other apps and the network are not restricted.
- **The network is open.** Whatever the second model reads, it can send to its provider or elsewhere. The sandbox keeps protected paths unread; it does not keep the rest of the repository private.
- **Reads are otherwise unrestricted.** Anything this user can read outside `guards.protected_paths` is readable, including the tool's own sign-in files.
- **Writable places stay writable.** Other people's files and other checkouts under the temp directories, and everything in the tool's state directory that is not on its sealed list, can be changed. The sealed lists are fixed names: a file that a newer tool version starts to load is not covered until it is added.
- **What a build writes, you may run.** A build can write any file in its directory, such as a test, a script or a build file. Read the diff before you run anything from it.
- **Glob patterns** in `guards.protected_paths` (`*`, `?`, `[`) cannot be expressed in a sandbox profile and are skipped. List directories to have them sealed.
- **A committed copy.** The diff and the review checkout contain whatever is committed, protected or not.
- **How it was checked.** A test runs real `sandbox-exec` with this profile against a stand-in home and temp directory and tries each kind of write. No live `codex` job is part of that check. If `codex` fails under the profile because a sealed name such as `shell_snapshots` must be written, that shows as exit 4, not as a wider profile.

## Dry run

With `FLEETKIT_DRYRUN=1` nothing is executed. The command writes the argv, working directory, sandbox profile and prompt to `<state>/reviews/dryrun-<n>.json` and behaves as if the tool had replied with the contents of `FLEETKIT_DRYRUN_REPLY` (default: an approve verdict). Use it to see exactly what would be sent. The test suite runs through this seam.

A dry run of a review still saves a review file. So that it never reads as a real approval, its header carries `dryrun: yes, no model was asked`, the printed verdict line ends with `[dry run: no model was asked]`, and the `--json` object has `"dryrun": true`.

## How it fails

- Tool not on `PATH`, unknown preset, unreadable or empty input, empty diff, input over `second.max_input_bytes`: exit 3, nothing sent. For a large diff, split the change or narrow it with `-- <path>`.
- A `second.sandbox_writable` entry that is not absolute or `~/...`, or a path the profile cannot hold (a quote, a backslash or a control character): exit 3, nothing sent.
- Tool exits non-zero, times out or prints nothing: exit 4 with the tail of its error output.
- `sandbox-exec` itself fails, for example when `fleet ask` runs inside another sandbox: exit 4, and the message names the sandbox wrapper, not the tool. The tool is never started without the wrapper as a fallback.
- Timeout, Ctrl-C or a termination signal: the tool's whole process group is asked to stop, and killed after 3 seconds. The tool does not outlive the command.
- Reply without a usable verdict line: exit 4. The reply is still saved; read it and decide.
- A crash can leave a checkout under `reviews/tmp/` or a job directory under `reviews/jobs/`. `fleet prune` removes leftovers older than twice the timeout, and review and consult files older than `second.retain_days`.
