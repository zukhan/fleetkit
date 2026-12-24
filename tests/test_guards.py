import os
import sys
import types

import pytest

import fleetkit
from conftest import commit_file, tool
from conftest import git as conftest_git
from fleetkit import guards


@pytest.fixture
def layout(repo, worktree, tmp_path, monkeypatch):
    """A primary clone, a linked worktree, one temp root and one directory outside everything."""
    commit_file(repo, "src/app.py")
    commit_file(repo, "book.ipynb", "{}\n")
    (repo / "build" / "out").mkdir(parents=True)
    (repo / "notes.txt").write_text("untracked\n")
    wt = worktree("feature")
    scratch = tmp_path / "scratch"
    (scratch / "job").mkdir(parents=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(str(outside), str(scratch / "job" / "link"))
    monkeypatch.setattr(guards, "_temp_roots", lambda: [str(scratch)])
    names = {"@P": str(repo), "@W": str(wt), "@T": os.path.realpath(str(scratch)),
             "@O": os.path.realpath(str(outside))}
    return types.SimpleNamespace(repo=repo, wt=wt, scratch=scratch, outside=outside, names=names)


def fill(text, names):
    for key, value in names.items():
        text = text.replace(key, value)
    return text


@pytest.fixture
def bash(event, layout):
    def _bash(command, cwd="@P"):
        res = guards.on_pre_tool(event("PreToolUse", cwd=fill(cwd, layout.names),
                                       **tool("Bash", command=fill(command, layout.names))))
        return res.deny if res else None
    return _bash


# (command, cwd) pairs. @P primary, @W linked worktree, @T temp root, @O outside every root.
DELETE_ALLOWED = [
    ("rm -rf build/", "@P"),
    ("rm -rf @P/build/out", "@W"),
    ("rm -rf @W", "@P"),                      # a linked worktree root itself
    ("rm -rf @W/src", "@P"),
    ("rm -rf *", "@W"),
    ("rm -rf @T/job", "@P"),
    ("rm -rf @T/job/*", "@P"),
    ("cd @T/job && rm -rf *", "@P"),
    ("(cd @T/job && rm -rf out); ls", "@P"),
    ("bash -c 'rm -rf @T/job'", "@P"),
    ("bash -lc \"cd @T/job && rm -rf out\"", "@P"),
    ("sudo rm -rf @T/job", "@P"),
    ("env FOO=1 command rm -rf @T/job/x", "@P"),
    ("rm -r -f -- @T/a @T/b", "@P"),
    ("rm -rf @T/job 2>/dev/null", "@P"),
    ("rm -rf @T/job/{a,b}", "@P"),
    ("find @T/job -name '*.pyc' -delete", "@P"),
    ("find build -type d -exec rm -rf {} +", "@P"),
    ("git clean -fdx", "@W"),
    ("git -C @W clean -fd", "@P"),
    ("git clean -fdn", "@P"),                 # dry run
    ("git clean -f", "@P"),                   # not recursive
    ("rm -f README.md", "@P"),                # not recursive
    ("rmdir @O", "@P"),
    ("echo 'rm -rf /'", "@P"),                # text, not a command
    ("rm -rf $HOME/../scratch/job/x", "@P"),  # HOME is expanded, then resolved
    ("ls -la && git status", "@P"),
    # named entries at the project root, with or without a wildcard that keeps a literal part
    ("rm -rf build/ dist/ *.egg-info", "@P"),
    ("rm -rf @P/*.egg-info", "@W"),
    ("rm -rf build/*", "@P"),
    ("rm -rf ./build/* ./dist", "@P"),
    ("rm -rf */__pycache__", "@P"),
    ("rm -rf .pytest_cache .mypy_cache", "@P"),
    ("rm -rf .*_cache", "@P"),
    ("rm -rf {build,dist}", "@P"),
    ("rm -rf .", "@P/build"),                 # the whole directory, but strictly inside the project
    ("rm -rf *", "@P/build"),
    ("rm -rf ../build/*", "@P/src"),
    ("rm -rf @T/jo*", "@P"),
    ("rm -rf \\\n  build", "@P"),             # a continuation line
    ("rm \\\n  -rf \\\n  @T/job", "@P"),
    # find with a narrowing test may start at the project root
    ("find . -name '*.pyc' -delete", "@P"),
    ("find . -name '*.orig' -delete", "@P"),
    ("find . -name __pycache__ -exec rm -rf {} +", "@P"),
    ("find . -type d -name __pycache__ -prune -exec rm -rf {} ';'", "@P"),
    ("find . \\( -name '*.pyc' -o -name '*.pyo' \\) -delete", "@P"),
    ("find @P -mtime +30 -name '*.log' -delete", "@W"),
    ("find . -not -path './.git/*' -name '*.orig' -delete", "@P"),
    # a name that is also an entry of .git: allowed when .git is excluded or is not below the start
    ("find . -name logs -not -path './.git/*' -exec rm -rf {} +", "@P"),
    ("find . ! -ipath '*/.GIT/*' -name config -delete", "@P"),
    ("find . -name logs -exec rm -rf {} +", "@W"),          # a worktree's .git is a file
    ("find build -name logs -exec rm -rf {} +", "@P"),
    ("find . -newer stamp -delete", "@P"),
    ("find build -delete", "@P"),             # no test needed strictly inside the project
    ("find . -type f -print", "@P"),          # deletes nothing
    ("git clean -fdx build", "@P"),           # a pathspec is the target
    ("git clean -fd -e keep -- src/", "@P"),
    # parsing: comments, wrappers with option values, heredocs, substitutions, $PWD
    ("# clean up (don't keep artifacts)\nrm -rf build", "@P"),
    ("git status  # check it's clean", "@P"),
    ("rm -rf build#1", "@P"),
    ("timeout 60 rm -rf @T/job", "@P"),
    ("sudo -u root rm -rf @T/job", "@P"),
    ("timeout 60 docker run --rm img rm -rf /data", "@P"),
    ("pushd @T/job && rm -rf out && popd && rm -rf build", "@P"),
    ("echo \"$(ls build)\" `date`", "@P"),
    ("git commit -m 'explain why `rm -rf ~` and $(rm -rf /) are refused'", "@W"),
    ("git commit -m \"explain why \\`rm -rf ~\\` is refused\"", "@W"),
    ("cat > clean.sh <<\\EOF\nrm -rf $BUILD\nEOF", "@P"),
    ("cat > n.md <<'END-OF-MSG'\ndon't rm -rf things\nEND-OF-MSG", "@P"),
    ("ssh host bash <<'EOF'\nrm -rf /var/app/old\nEOF", "@P"),
    ("bash <<'EOF'\ncd @T/job\nrm -rf out\nEOF\nrm -rf build", "@P"),
    ("rm -rf \"$PWD/build\"", "@P"),
    ("rm -rf \"${PWD}/out\"", "@P/build"),
    ("rm -rf \"$(pwd)/build\"", "@P"),
    ("cd @T/job && rm -rf \"$PWD/x\"", "@P"),
]

DELETE_REFUSED = [
    ("rm -rf /", "@P"),
    ("rm -rf --no-preserve-root /", "@P"),
    ("rm -rf /*", "@P"),
    ("rm -rf ~", "@P"),
    ("rm -rf ~/", "@P"),
    ("rm -rf $HOME", "@P"),
    ("rm -rf \"${HOME}/\"", "@P"),
    ("rm -rf ~/Documents", "@P"),
    ("rm -rf .", "@P"),
    ("rm -rf @P", "@W"),
    ("rm -rf *", "@P"),
    ("rm -rf ..", "@P"),                      # an ancestor of the primary
    ("rm -rf .git", "@P"),
    ("rm -rf @P/.git/fleetkit", "@W"),
    ("rm -rf @W/.git", "@P"),
    ("rm -rf @T/job/.git", "@P"),
    ("rm -rf @O", "@P"),
    ("rm --recursive --force @O", "@P"),
    ("rm -fR @O/sub", "@P"),
    ("rm -rf @T", "@P"),                      # the temp root itself
    ("rm -rf @T/job/../../x", "@P"),          # climbs out of the temp root
    ("rm -rf @T/job/link/sub", "@P"),         # a symlink that leads outside
    ("cd @O && rm -rf x", "@P"),
    ("cd @T/job; rm -rf *", "@P"),            # if the cd fails this empties the primary
    ("cd $SOMEWHERE && rm -rf build", "@P"),
    ("rm -rf $TARGET", "@P"),
    ("rm -rf \"$(cat list.txt)\"", "@P"),
    ("rm -rf @T/job/`whoami`", "@P"),
    ("rm -rf {/etc,build}", "@P"),
    ("bash -c 'cd ~ && rm -rf *'", "@P"),
    ("sh -c \"rm -rf $HOME\"", "@P"),
    ("zsh -c 'bash -c \"rm -rf @O\"'", "@P"),
    ("eval \"rm -rf ~\"", "@P"),
    ("sudo rm -rf /usr/local/thing", "@P"),
    ("if true; then rm -rf @O; fi", "@P"),
    ("ls | xargs rm -rf", "@P"),
    ("find ~ -name x -exec rm {} ';'", "@P"),
    ("find @O -type f -delete", "@P"),
    ("git clean -fdx", "@P"),
    ("git clean -d --force", "@P"),
    ("git -C @P clean -xf", "@W"),
    ("rm -rf 'unbalanced", "@P"),             # cannot be parsed
    ("rm -f -r 'unbalanced", "@P"),
    # a continuation line must not hide the target
    ("rm -rf \\\n  ~/Documents", "@P"),
    ("rm -rf build \\\n  ~/Documents", "@P"),
    ("rm \\\n -rf ~/Documents", "@P"),
    ("rm -rf \\\r\n ~/Documents", "@P"),
    ("rm -rf build \\\n  @O \\\n  dist", "@P"),
    # the whole project root, however it is spelled
    ("rm -rf ./", "@P"),
    ("rm -rf ./*", "@P"),
    ("rm -rf @P/*", "@W"),
    ("rm -rf build/..", "@P"),
    ("rm -rf build/../*", "@P"),
    ("rm -rf ../*", "@P/build"),
    ("rm -rf */..", "@P"),
    ("rm -rf */", "@P"),
    ("rm -rf *.*", "@P"),                     # no letter or digit: judged as the whole directory
    ("rm -rf ?*", "@P"),
    ("rm -rf .*", "@P"),                      # can match .git
    ("rm -rf .g*", "@P"),
    ("rm -rf */.git", "@P"),
    ("rm -rf {.git,build}", "@P"),
    ("rm -rf {build,..}", "@P"),
    ("rm -rf ~/proj*", "@P"),                 # entries of the home directory
    ("rm -rf ~/*cache", "@P"),
    ("rm -rf @O/*.tmp", "@P"),
    ("rm -rf ../pro*", "@P"),                 # can match the primary clone itself
    ("rm -rf ../ho*", "@P"),                  # can match the home directory
    ("rm -rf @T/*", "@P"),                    # the whole temp root
    # find: no narrowing test at the root, a test that can match .git, or a start outside
    ("find . -delete", "@P"),
    ("find . -type f -delete", "@P"),
    ("find . -type f -exec rm {} +", "@P"),
    ("find @P -delete", "@W"),
    ("find . -name '*' -delete", "@P"),
    ("find . ! -name keep -delete", "@P"),
    ("find . -not -path './build/*' -delete", "@P"),
    ("find . -name .git -exec rm -rf {} +", "@P"),
    ("find . -path './.git/*' -delete", "@P"),
    ("find . -iname '.GIT' -exec rm -rf {} +", "@P"),   # a test that ignores case
    ("find . -name logs -o -name .git -delete", "@P"),
    ("find .git -name '*.pack' -delete", "@P"),
    # a name test that matches a top-level entry of .git, or a pack file, with .git not excluded
    ("find . -name logs -exec rm -rf {} +", "@P"),
    ("find . -iname 'HOOKS' -exec rm -rf {} +", "@P"),
    ("find . -type f -name 'conf*' -delete", "@P"),
    ("find . -name '*.pack' -delete", "@P"),
    ("find . -name 'pack-*.idx' -delete", "@P"),
    ("find @P -name 'ref?' -exec rm -rf {} +", "@W"),
    ("find . -not -path './build/*' -name logs -exec rm -rf {} +", "@P"),
    ("find . -not -path './.git/*' -name x -o -name logs -exec rm -rf {} +", "@P"),
    ("find ~ -name '*.pyc' -delete", "@P"),
    ("find @O -name '*.pyc' -delete", "@P"),
    ("find .. -name '*.pyc' -delete", "@P"),
    ("find . .. -name x -delete", "@P"),
    ("find ~ \\( -name a -o -name b \\) -delete", "@P"),
    ("find ~ -exec sh -c 'rm -rf \"$1\"' _ {} \\;", "@P"),
    ("git clean -fd .", "@P"),
    ("git clean -fdx build @O", "@P"),
    # parsing: wrappers with option values, substitutions, popd, heredocs, long-option abbreviations
    ("sudo -u root rm -rf /usr/local", "@P"),
    ("nice -n 10 rm -rf /usr/local", "@P"),
    ("env -u FOO rm -rf /usr/local", "@P"),
    ("timeout 60 rm -rf /usr/local", "@P"),
    ("doas rm -rf @O", "@P"),
    ("2>/dev/null rm -rf ~/Documents", "@P"),
    ("echo `rm -rf ~/Documents`", "@P"),
    ("echo \"$(rm -rf ~/Documents)\"", "@P"),
    ("echo \"`rm -rf ~/Documents`\"", "@P"),
    ("X=\"$(cd ~ && rm -rf Documents)\"", "@P"),
    ("pushd @T/job && popd && rm -rf *", "@P"),
    ("popd && rm -rf build", "@P"),           # the directory is unknown
    ("bash -c -- 'rm -rf ~/Documents'", "@P"),
    ("bash <<'X'\nrm -rf ~/Documents\nX", "@P"),
    ("python3 -c \"print(a << b)\"\nrm -rf ~/Documents", "@P"),   # not a heredoc: nothing is hidden
    ("rm --recurs ~/Documents", "@P"),
    ("rm --r --no-p /", "@P"),
    ("rm -rf \"$PWD\"", "@P"),
    ("cd $X && rm -rf \"$PWD/x\"", "@P"),
    ("rm -rf \"$TMPDIR\"", "@P"),
]


def test_destructive_delete_table(bash):
    wrong = ["allowed but refused: %s -> %s" % (c, bash(c, cwd)) for c, cwd in DELETE_ALLOWED if bash(c, cwd)]
    wrong += ["refused but allowed: " + c for c, cwd in DELETE_REFUSED if not bash(c, cwd)]
    assert not wrong, "\n".join(wrong)
    assert len(DELETE_ALLOWED) + len(DELETE_REFUSED) >= 25


def test_unresolvable_delete_says_how_to_proceed(bash):
    for command in ("rm -rf $TARGET", "cd $X && rm -rf out", "ls | xargs rm -rf", "rm -rf 'oops"):
        reason = bash(command)
        assert "cannot be checked" in reason and "literal absolute path" in reason, command
    assert "use `&&`" in bash("cd @T/job; rm -rf *")
    assert "home directory" in bash("rm -rf ~")
    assert ".git" in bash("rm -rf .git")


def test_root_refusal_says_to_name_the_entries(bash):
    for command in ("rm -rf *", "rm -rf .", "find . -delete"):
        reason = bash(command)
        assert "root of the primary clone" in reason and "Name the entries" in reason, command
    assert ".git" in bash("find . -name .git -exec rm -rf {} +")
    reason = bash("find . -name logs -exec rm -rf {} +")
    assert "matches 'logs' inside .git" in reason and "-not -path './.git/*'" in reason
    assert "can match the primary clone" in bash("rm -rf ../pro*")
    assert "unbalanced quote" in bash("rm -rf 'oops")


def test_tmpdir_variable_is_expanded(bash, layout, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(layout.scratch) + "/")
    assert bash("rm -rf \"$TMPDIR/job\" ${TMPDIR}job/x") is None
    assert bash("rm -rf $TMPDIR")              # the temp root itself
    monkeypatch.delenv("TMPDIR")
    assert "cannot be checked" in bash("rm -rf \"$TMPDIR/job\"")


def test_unparseable_command_without_a_delete_is_allowed(bash):
    assert bash("git log --format='%s") is None
    assert bash("echo 'find me") is None


def test_real_temp_directories_are_allowed(event, repo):
    def deny(command):
        res = guards.on_pre_tool(event("PreToolUse", **tool("Bash", command=command)))
        return res.deny if res else None
    assert deny("rm -rf /tmp/fleetkit-test-dir/x") is None
    assert deny("rm -rf /var/tmp/fleetkit-test-dir") is None
    assert deny("rm -rf /tmp")
    assert deny("rm -rf /usr/local/fleetkit-test-dir")


def test_allowed_delete_roots_and_switch(bash, set_config, layout):
    assert bash("rm -rf @O/cache") and bash("rm -rf ~/caches/x")
    set_config('[guards]\nallowed_delete_roots = ["%s", "~/caches"]\n' % layout.outside)
    assert bash("rm -rf @O/cache") is None
    assert bash("rm -rf ~/caches/x") is None
    assert bash("rm -rf @O")          # the root itself is still refused
    assert bash("rm -rf ~")
    set_config("[guards]\ndestructive_delete = false\n")
    assert bash("rm -rf ~") is None


def test_heredoc_body_is_data(bash):
    command = "cat > @T/job/notes <<'EOF'\nit's fine: rm -rf / is only text\nEOF\nrm -rf @T/job/x"
    assert bash(command) is None


# ---------------------------------------------------------------- primary write

def edit(event, tool_name, cwd, **tool_input):
    res = guards.on_pre_tool(event("PreToolUse", cwd=cwd, **tool(tool_name, **tool_input)))
    return res.deny if res else None


def test_primary_write_files(event, layout):
    repo, wt = layout.repo, layout.wt
    reason = edit(event, "Edit", repo, file_path=str(repo / "src" / "app.py"))
    assert "fleet wt new <slug>" in reason and "src/app.py" in reason
    assert edit(event, "Write", repo, file_path="README.md")                    # relative to cwd
    assert edit(event, "MultiEdit", wt, file_path=str(repo / "README.md"))      # cwd does not matter
    assert edit(event, "NotebookEdit", repo, notebook_path=str(repo / "book.ipynb"))
    assert edit(event, "Write", repo, file_path=str(repo / "notes.txt")) is None        # untracked
    assert edit(event, "Write", repo, file_path=str(repo / "new" / "file.py")) is None  # new file
    assert edit(event, "Edit", wt, file_path=str(wt / "src" / "app.py")) is None        # worktree
    assert edit(event, "Edit", repo, file_path=str(layout.outside / "x.py")) is None
    assert edit(event, "Read", repo, file_path=str(repo / "README.md")) is None
    assert edit(event, "Edit", repo) is None                                            # no path


GIT_REFUSED = [
    ("git add README.md", "@P"),
    ("git commit -m x", "@P"),
    ("git checkout feature", "@P"),
    ("git checkout -- README.md", "@P"),
    ("git switch -c other", "@P"),
    ("git stash", "@P"),
    ("git stash pop", "@P"),
    ("git reset --hard", "@P"),
    ("git merge feature", "@P"),
    ("git rebase main", "@P"),
    ("git cherry-pick abc123", "@P"),
    ("git status && git add -A", "@P/src"),
    ("cd @P && git commit -m x", "@W"),
    ("git -C @P add .", "@W"),
    ("bash -c 'git add .'", "@P"),
    ("sudo git commit -am x", "@P"),
    ("GIT_EDITOR=true git commit --amend", "@P"),
]

GIT_ALLOWED = [
    ("git status", "@P"),
    ("git log --oneline -5", "@P"),
    ("git diff HEAD~1", "@P"),
    ("git checkout", "@P"),
    ("git stash list", "@P"),
    ("git branch -a && git worktree list", "@P"),
    ("git add README.md", "@W"),
    ("git commit -m x", "@W/src"),
    ("cd @W && git add . && git commit -m x", "@P"),
    ("cd @W; git add .", "@P"),
    ("git -C @W commit -m x", "@P"),
    ("fleet land integrate feature", "@P"),
    ("fleet wt new other", "@P"),
    ("echo 'git add .'", "@P"),
    ("grep -rn 'git commit' docs", "@P"),
]


def test_primary_write_bash_table(bash):
    wrong = ["allowed but refused: %s -> %s" % (c, bash(c, cwd)) for c, cwd in GIT_ALLOWED if bash(c, cwd)]
    wrong += ["refused but allowed: " + c for c, cwd in GIT_REFUSED if not bash(c, cwd)]
    assert not wrong, "\n".join(wrong)
    reason = bash("git add README.md")
    assert "fleet wt new <slug>" in reason and "git add" in reason


def test_primary_write_before_the_setup_is_committed(event, bash, hook, layout):
    repo = layout.repo
    (repo / "fleet").mkdir()
    (repo / "fleet" / "queue.md").write_text("# Queue\n")
    for reason in (bash("git add fleet.toml fleet"), bash("git commit -m setup"),
                   edit(event, "Edit", repo, file_path=str(repo / "README.md"))):
        assert "fleet init --commit" in reason and "own terminal" in reason and "fleet/" in reason
    assert "fleet wt new" not in bash("git add fleet.toml fleet")
    assert bash("fleet init --commit") is None                    # the way out is not refused
    assert hook("PreToolUse", **tool("Bash", command="fleet init --commit")) is None
    conftest_git(repo, "add", "fleet")
    conftest_git(repo, "commit", "-q", "-m", "ledgers")
    assert "fleet wt new <slug>" in bash("git add README.md")
    assert "fleet init --commit" not in bash("git add README.md")
    conftest_git(repo, "rm", "-q", "--cached", "fleet.toml")
    conftest_git(repo, "commit", "-q", "-m", "untrack")
    reason = bash("git add fleet.toml")
    assert "fleet init --commit" in reason and "fleet.toml" in reason and "fleet wt new" not in reason


@pytest.mark.parametrize("toml", ["[guards]\nprimary_write = false\n", "[project]\nworktrees = false\n"])
def test_primary_write_switches(event, bash, set_config, layout, toml):
    set_config(toml)
    assert edit(event, "Edit", layout.repo, file_path=str(layout.repo / "README.md")) is None
    assert bash("git add README.md") is None
    assert bash("rm -rf ~")  # the other guards stay on


def test_primary_write_allow_patterns(event, set_config, layout):
    set_config('[guards]\nprimary_write_allow = ["src/*"]\n')
    assert edit(event, "Edit", layout.repo, file_path=str(layout.repo / "src" / "app.py")) is None
    assert edit(event, "Edit", layout.repo, file_path=str(layout.repo / "README.md"))


# ---------------------------------------------------------------- protected paths, ask-human

def test_protected_paths(event, bash, set_config, layout, tmp_path):
    vault = tmp_path / "home" / "vault"
    vault.mkdir()
    secret = layout.outside / "secret"
    assert edit(event, "Read", layout.repo, file_path=str(vault / "a.txt")) is None  # off by default
    set_config('[guards]\nprotected_paths = ["~/vault", "%s"]\n' % secret)
    for tool_name, tool_input in [
        ("Read", {"file_path": str(vault / "a.txt")}),
        ("Read", {"file_path": "~/vault/a.txt"}),
        ("Grep", {"pattern": "x", "path": str(vault)}),
        ("Write", {"file_path": str(secret / "new.txt")}),
        ("NotebookEdit", {"notebook_path": str(secret / "n.ipynb")}),
    ]:
        reason = edit(event, tool_name, layout.repo, **tool_input)
        assert reason and "protected path" in reason, (tool_name, tool_input)
    for command in ("cat ~/vault/a.txt", "ls $HOME/vault", "head -1 \"${HOME}/vault/a\"",
                    "ls %s" % vault, "cp @O/secret/x .", "cd ~/vault && ls"):
        assert bash(command), command
    for command in ("cat ~/vaulted/a.txt", "ls ~", "cat @O/secrets.txt", "echo vault"):
        assert bash(command) is None, command
    assert edit(event, "Read", layout.repo, file_path=str(layout.outside / "other.txt")) is None
    assert edit(event, "Read", layout.repo, file_path=str(tmp_path / "home" / "vault2")) is None


def ask(event, repo, session_id="s-lane"):
    res = guards.on_pre_tool(event("PreToolUse", cwd=repo, session_id=session_id,
                                   **tool("AskUserQuestion", questions=[])))
    return res.deny if res else None


def test_ask_human_redirect(event, repo, set_config, monkeypatch):
    assert ask(event, repo) is None  # "allow" is the default
    set_config('[guards]\nask_human = "redirect"\n[ledgers]\ndir = "ops"\n')
    reason = ask(event, repo)
    assert "fleet inbox send" in reason and "ops/decisions.md" in reason
    stub = types.ModuleType("fleetkit.inbox")
    stub.chief = lambda project: {"session_id": "s-chief", "name": "chief"}
    monkeypatch.setitem(sys.modules, "fleetkit.inbox", stub)
    monkeypatch.setattr(fleetkit, "inbox", stub, raising=False)
    assert ask(event, repo, session_id="s-chief") is None  # the chief may ask the human
    assert ask(event, repo, session_id="s-lane")


def test_dispatcher_emits_a_deny(hook, repo):
    out = hook("PreToolUse", **tool("Bash", command="rm -rf ~"))
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny" and "home directory" in spec["permissionDecisionReason"]
    assert hook("PreToolUse", **tool("Bash", command="ls")) is None
