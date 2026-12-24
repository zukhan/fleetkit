"""Guards against common accidents, checked on PreToolUse.

Order: protected paths, destructive delete, primary-clone write, ask-human
redirect. The first refusal wins. These stop mistakes by a cooperating model;
they are not a security boundary (see docs/guards.md).

Everything here fails open except one case: a Bash command that contains a
recursive delete whose target cannot be worked out is refused.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import tempfile
from typing import Iterator, List, Optional, Tuple

from . import gitcmd
from .hookio import Event, Result

FILE_KEYS = ("file_path", "path", "notebook_path")
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
# Prefix commands, each with the one-letter options of it that take a separate value.
WRAPPERS = {"sudo": "ughpCDRTU", "doas": "uC", "env": "uCS", "nice": "n", "ionice": "cnp",
            "timeout": "sk", "stdbuf": "ioe", "caffeinate": "tw", "time": "of", "exec": "a",
            "command": "", "nohup": "", "builtin": ""}
KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{"}
SHELLS = {"bash", "sh", "zsh", "dash"}
GIT_WRITES = {"add", "commit", "checkout", "switch", "stash", "reset", "merge", "rebase",
              "cherry-pick"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
FIND_NAMES = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex",
              "-iregex", "-lname", "-ilname"}
FIND_OTHER = {"-newer", "-anewer", "-cnewer", "-mtime", "-mmin", "-atime", "-amin", "-ctime",
              "-cmin", "-size", "-empty", "-user", "-group", "-perm", "-inum", "-samefile", "-links"}
GLOB = set("*?[")
OUTSIDE = ("it is outside this project, its worktrees, the temp directories and "
           "guards.allowed_delete_roots")
# Placeholders used between _prepare and _plain: a quoted or escaped word, and a backtick
# or dollar sign that the shell would not expand.
MARK, TICK, DOLLAR = "\x01", "\x02", "\x03"
_INERT = {"`": TICK, "$": DOLLAR}
MAX_DEPTH = 3  # how many layers of `bash -c` are unwrapped

_SEPS = set(";&|()")
_HOME_VAR = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")
_TILDE = re.compile(r"(?<![\w/.~$-])~(?=/|\s|$|['\":;)&|])")
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_PWD_VAR = re.compile(r"\$\{PWD\}|\$PWD(?![A-Za-z0-9_])|\$\(pwd\)|`pwd`")
_TMP_VAR = re.compile(r"\$\{TMPDIR\}|\$TMPDIR(?![A-Za-z0-9_])")
_HEREDOC = re.compile(r"<<-?\s*(?:(['\"])(.+?)\1|\\?([^\s'\"<>|;&()]+))")
_SHELL_FED = re.compile(r"(?:^|[;&|(])\s*(?:\S*/)?(?:bash|sh|zsh|dash)\b[^;&|]*<<")
_SHELL_C = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_INTERESTING = re.compile(r"\b(rm|find|git|xargs)\b")
_RECURSIVE = re.compile(r"\brm\b[^;&|]*?\s-(-r|[A-Za-z]*[rR])|\s-delete\b"
                        r"|-exec(dir)?\s+\S*\brm\b|\bgit\b.*\bclean\b")
_BRACE_ESCAPE = re.compile(r"\{[^{},]*\.\.[^{},]*\}|[{,]~")  # a sequence, or a ~ the guard cannot place
_BRACE = re.compile(r"\{([^{}]*,[^{}]*)\}")
_WILD = re.compile(r"\[[^\]]*\]|[*?]")
_RM_WORD = re.compile(r"\brm\b")

Part = Tuple[str, List[str], List[Optional[str]]]  # command word, arguments, possible cwds


# ---------------------------------------------------------------- paths

def _home() -> str:
    return os.path.expanduser("~")


def _expand(text: str, cwd: Optional[str] = None) -> str:
    """Expand a leading ``~``, ``$HOME``, ``$TMPDIR`` and, when ``cwd`` is known, ``$PWD``. Nothing else."""
    home, tmp = _home(), os.environ.get("TMPDIR")
    if text == "~" or text.startswith("~/"):
        text = home + text[1:]
    text = _HOME_VAR.sub(lambda _m: home, text)
    if tmp:
        text = _TMP_VAR.sub(lambda _m: tmp, text)
    return _PWD_VAR.sub(lambda _m: cwd, text) if cwd else text


def _real(path) -> str:
    return os.path.realpath(str(path))


def _inside(path: str, root: str) -> bool:
    """True when ``path`` is strictly inside ``root``."""
    return path != root and path.startswith(root.rstrip("/") + "/")


def _join(cwd: Optional[str], path: str) -> Optional[str]:
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(cwd, path)) if cwd else None


def _uniq(items) -> list:
    return list(dict.fromkeys(items))


def _temp_roots() -> List[str]:
    return ["/tmp", "/private/tmp", "/var/tmp", os.environ.get("TMPDIR") or "/tmp",
            tempfile.gettempdir()]


# ---------------------------------------------------------------- shell parsing

def _strip_heredocs(text: str) -> str:
    """Drop heredoc bodies: they are data, and their quotes would confuse the tokenizer.

    A body stays when its end line is missing (then the ``<<`` was not a heredoc and nothing
    may be hidden) and when it is fed to a shell (then it is a script, kept as a group).
    """
    out, lines, i = [], text.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in _HEREDOC.finditer(line.replace("<<<", "")):
            end = (m.group(2) or m.group(3)).replace("\\", "")
            j = next((k for k in range(i, len(lines)) if lines[k].lstrip("\t") == end), None)
            if j is None:
                break
            if _SHELL_FED.search(line):
                out.extend(["("] + lines[i:j] + [")"])
            i = j + 1
    return "\n".join(out)


def _prepare(text: str) -> str:
    """Rewrite the text so the tokenizer keeps what the quoting meant.

    Joins backslash-newline continuations, drops comments, puts MARK in every quoted or
    escaped word (so a quoted ``;`` or an escaped ``(`` is not taken for a separator), hides
    each ``$`` and backtick the shell would not expand, and makes unquoted backticks a group.
    """
    for ch in (MARK, TICK, DOLLAR):
        text = text.replace(ch, "")
    out, quote, start, ticks, i = [], "", True, 0, 0
    while i < len(text):
        c, nxt = text[i], text[i + 1:i + 2]
        i += 1
        if quote == "'":
            quote = "" if c == "'" else quote
            out.append(_INERT.get(c, c))
        elif c == "\\" and nxt:
            i += 1
            if nxt == "\n":
                continue
            out.append(("" if quote else MARK) + (_INERT[nxt] if nxt in _INERT else c + nxt))
        elif quote:
            quote = "" if c == '"' else quote
            out.append(c)
        elif c in "'\"":
            quote = c
            out.append(MARK + c)
        elif c == "#" and start:
            while i < len(text) and text[i] != "\n":
                i += 1
        elif c == "`":
            ticks += 1
            out.append("` ( " if ticks % 2 else " ) `")
        else:
            out.append(c)
        start = not quote and c in " \t\n;&|()"
    return "".join(out)


def _plain(tok: str) -> str:
    return tok.replace(MARK, "").replace(TICK, "`").replace(DOLLAR, "$")


def _tokenize(text: str) -> List[str]:
    """Shell words, with separators and redirections as their own tokens. ValueError if unbalanced.

    Words still carry the placeholders of ``_prepare``; ``_command`` removes them.
    """
    text = _prepare(_strip_heredocs(text.replace("\r\n", "\n")))
    lex = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _is_redirect(tok: str) -> bool:
    return bool(tok) and set(tok) <= set("<>&") and ("<" in tok or ">" in tok)


def _command(seg: List[str]) -> Tuple[str, List[str]]:
    """(command word, arguments) of one simple command.

    Redirections are dropped. ``VAR=x``, shell keywords and prefix commands such as
    ``sudo -u root`` or ``timeout 60`` are skipped, with the values their options take.
    """
    words, i = [], 0
    while i < len(seg):
        if _is_redirect(seg[i]):
            i += 2
            continue
        if not (seg[i].isdigit() and i + 1 < len(seg) and _is_redirect(seg[i + 1])):
            words.append(_plain(seg[i]))
        i += 1
    i, values, skip = 0, None, 0
    while i < len(words):
        tok = words[i]
        name = os.path.basename(tok)
        if skip:
            skip -= 1
        elif name in WRAPPERS:
            values, skip = WRAPPERS[name], 0
            positional = name == "timeout"  # its first plain argument is the duration
        elif tok in KEYWORDS or _ASSIGN.match(tok):
            pass
        elif values is not None and tok.startswith("-"):
            skip = 1 if len(tok) == 2 and tok[1] in values else 0
        elif values is not None and positional:
            positional = False
        else:
            break
        i += 1
    return (os.path.basename(words[i]), words[i + 1:]) if i < len(words) else ("", [])


def _substitution(tok: str) -> str:
    """The commands inside ``$( )`` or backticks in one quoted word, or ''."""
    found = []
    a, b = tok.find("$("), tok.rfind(")")
    if a >= 0:
        found.append(tok[a + 2:b] if b > a else tok[a + 2:])
    a, b = tok.find("`"), tok.rfind("`")
    if 0 <= a < b:
        found.append(tok[a + 1:b])
    return _plain(" ; ".join(found))


def _cd(arg: str, cwds: List[Optional[str]]) -> List[Optional[str]]:
    out = []
    for cwd in cwds:
        text = _expand(arg, cwd)
        unknown = text == "-" or "$" in text or "`" in text or text.startswith("~")
        out.append(None if unknown else _join(cwd, text))
    return _uniq(out)


def _parts(text: str, cwds: List[Optional[str]], depth: int = 0) -> Iterator[Part]:
    """Every simple command in ``text`` with the directories it may run in.

    Splits on ``;``, ``&&``, ``||``, ``|`` and newlines, follows ``cd``, ``pushd`` and
    ``popd``, restores the directory after a ``( ... )`` group, and looks inside
    ``bash -c '...'``, ``eval``, backticks and a quoted ``$( ... )``.
    The last entry of the cwd list is the directory if every ``cd`` so far worked;
    earlier entries are where the command runs if a ``cd`` joined with ``;`` failed.
    """
    stack: List[List[Optional[str]]] = []
    pushed: List[List[Optional[str]]] = []
    seg: List[str] = []
    for tok in _tokenize(text) + [";"]:
        if not (tok and set(tok) <= _SEPS):
            seg.append(tok)
            continue
        word, args = _command(seg)
        scripts = [_substitution(t) for t in seg if "$(" in t or "`" in t]
        seg = []
        if word:
            yield word, args, cwds
        if word in SHELLS:  # the script is the first plain argument after -c
            k = next((k for k, a in enumerate(args) if _SHELL_C.match(a)), None)
            if k is not None:
                scripts.append(next((a for a in args[k + 1:] if not a.startswith("-")), ""))
        elif word == "eval":
            scripts.append(" ".join(args))
        for script in scripts if depth < MAX_DEPTH else []:
            for part in _parts(script, cwds, depth + 1):
                yield part
        if word in ("cd", "pushd"):
            if word == "pushd":
                pushed.append(cwds)
            dest = [a for a in args if a == "-" or not a.startswith("-")]
            nxt = _cd(dest[0] if dest else "~", cwds)
            cwds = nxt if tok.startswith("&&") else [c for c in cwds if c not in nxt] + nxt
        elif word == "popd":
            cwds = pushed.pop() if pushed else [None]
        for ch in tok:
            if ch == "(":
                stack.append(cwds)
            elif ch == ")" and stack:
                cwds = stack.pop()


def _git(args: List[str], cwds: List[Optional[str]]) -> Tuple[str, List[str], List[Optional[str]]]:
    """(subcommand, its arguments, cwds after ``-C``) for a git argument list."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            cwds = _cd(args[i + 1], cwds)
            i += 2
        elif args[i] in ("-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        else:
            i += 1
    return (args[i] if i < len(args) else ""), args[i + 1:], cwds


# ---------------------------------------------------------------- destructive delete

def _long(flag: str, name: str) -> bool:
    """True when ``flag`` is the long option ``name`` or an abbreviation of it."""
    return len(flag) > 2 and flag.startswith("--") and name.startswith(flag)


def _rm(args: List[str]) -> Tuple[bool, List[str], List[str]]:
    """(recursive, targets, flags) for an rm argument list."""
    flags, targets, end = [], [], False
    for a in args:
        if not end and a == "--":
            end = True
        elif not end and a.startswith("-") and len(a) > 1:
            flags.append(a)
        else:
            targets.append(a)
    recursive = any(_long(f, "--recursive") or (not f.startswith("--") and set(f) & set("rR"))
                    for f in flags)
    return recursive, targets, flags


def _literal(pattern: str) -> bool:
    """True when a wildcard pattern keeps a letter or digit, so it cannot match every name."""
    return bool(re.search(r"[A-Za-z0-9]", _WILD.sub("", pattern)))


def _find_mode(expr: List[str]) -> str:
    """How a find expression deletes: '' not at all, 'all' with no narrowing test,
    'narrow' with one, 'git' when a test can match a .git directory or its contents."""
    deletes = "-delete" in expr
    for i, a in enumerate(expr[:-1]):
        if a in FIND_EXEC:
            cmd = os.path.basename(expr[i + 1])
            deletes = deletes or cmd == "rm" or (
                cmd in SHELLS and bool(_RM_WORD.search(" ".join(expr[i + 2:]))))
    if not deletes:
        return ""
    mode = "all"
    for i, a in enumerate(expr):
        if i and expr[i - 1] in ("!", "-not"):  # a negated test does not narrow
            continue
        if a in FIND_NAMES and i + 1 < len(expr):
            pattern = expr[i + 1].lower() if a.startswith("-i") else expr[i + 1]
            if fnmatch.fnmatchcase(".git", pattern) or (a not in ("-name", "-iname")
                                                        and ".git" in pattern):
                return "git"
            mode = "narrow" if _literal(pattern) else mode
        elif a in FIND_OTHER or a.startswith("-newer"):
            mode = "narrow"
    return mode


Name = Tuple[str, bool]  # a find -name pattern, and whether the test ignores case
_PATHS = ("-path", "-ipath", "-wholename", "-iwholename")


def _find_names(expr: List[str], starts: List[str]) -> List[Name]:
    """The name tests of a find that can reach into ``.git``.

    Empty when a negated path test (``-not -path './.git/*'``) keeps the whole find out of it.
    An ``-o`` makes the reach of that test unclear, so the exclusion is then not trusted.
    """
    names, excluded = [], False
    for i, a in enumerate(expr[:-1]):
        negated = i > 0 and expr[i - 1] in ("!", "-not")
        pattern = expr[i + 1].lower() if a.startswith("-i") else expr[i + 1]
        if negated and a in _PATHS:
            excluded = excluded or all(
                fnmatch.fnmatchcase(s.rstrip("/") + "/.git/HEAD", pattern)
                and fnmatch.fnmatchcase(s + "/.git/HEAD", pattern) for s in starts)
        elif not negated and a in ("-name", "-iname"):
            names.append((pattern, a == "-iname"))
    if excluded and not {"-o", "-or", ","} & set(expr):
        return []
    return names


def _git_dir_match(start: str, names: List[Name]) -> Optional[str]:
    """Why a find with these name tests must not start at ``start``, or None.

    Refused when ``start`` holds a ``.git`` directory and a test matches one of its top-level
    entries or a pack file. A worktree's ``.git`` is a file, and find does not follow it.
    """
    git_dir = os.path.join(start, ".git")
    try:
        entries = os.listdir(git_dir)
    except OSError:
        return None
    try:
        entries += os.listdir(os.path.join(git_dir, "objects", "pack"))
    except OSError:
        pass
    for pattern, nocase in names:
        for entry in entries + ["pack-0.pack", "pack-0.idx"]:
            if fnmatch.fnmatchcase(entry.lower() if nocase else entry, pattern):
                return ("its name test '%s' matches '%s' inside .git, and find goes into .git; "
                        "add `-not -path './.git/*'` to keep it out" % (pattern, entry))
    return None


# shown, target, cwds, find mode, find name tests
Delete = Tuple[str, Optional[str], List[Optional[str]], str, List[Name]]


def _deletes(part: Part) -> List[Delete]:
    """Recursive deletes in one simple command.

    A target of None means the command deletes recursively but does not name what.
    """
    word, args, cwds = part
    if word == "xargs":
        names = [os.path.basename(a) for a in args]
        if "rm" in names and _rm(args[names.index("rm") + 1:])[0]:
            return [("xargs rm", None, cwds, "", [])]
    elif word == "rm":
        recursive, targets, flags = _rm(args)
        if any(_long(f, "--no-preserve-root") for f in flags):
            return [("rm --no-preserve-root", "/", cwds, "", [])]
        if recursive:
            return [(t, t, cwds, "", []) for t in targets]
    elif word == "find":
        i, starts = 0, []
        while i < len(args) and args[i] in ("-H", "-L", "-P", "-E", "-X", "-s", "-x", "-d"):
            i += 1
        while i < len(args) and not args[i].startswith("-") and args[i] not in ("!", "(", ")"):
            starts.append(args[i])
            i += 1
        mode = _find_mode(args[i:])
        if mode:
            names = _find_names(args[i:], starts or ["."])
            return [("find " + s, s, cwds, mode, names) for s in starts or ["."]]
    elif word == "git":
        sub, rest, local = _git(args, cwds)
        short = "".join(o[1:] for o in rest if o.startswith("-") and not o.startswith("--"))
        if (sub == "clean" and ("f" in short or "--force" in rest) and set(short) & set("dxX")
                and "n" not in short and "--dry-run" not in rest):
            paths = [o for k, o in enumerate(rest)
                     if not o.startswith("-") and rest[k - 1:k] not in (["-e"], ["--exclude"])]
            shown = " ".join(["git", "clean"] + rest)
            return [(shown, p, local, "", []) for p in paths or ["."]]
    return []


class _Roots:
    """Where a recursive delete may land. Built only once a delete has been seen."""

    def __init__(self, project):
        self.primary = _real(project.primary)
        self.home = _real(_home())
        linked = [_real(w["path"]) for w in gitcmd.worktrees(project.primary)]
        self.linked = [w for w in linked if w != self.primary]
        extra = [os.path.join(self.primary, _expand(str(r)))
                 for r in project.cfg.get("guards.allowed_delete_roots", []) or [] if r]
        self.extra = [r for r in _uniq(_real(p) for p in _temp_roots() + extra)
                      if r not in ("/", self.home)]

    def problem(self, path: str, narrowed: bool = False) -> Optional[str]:
        """Why ``path`` must not be deleted recursively, or None when it may be.

        ``narrowed`` is a find with a narrowing test: it may start at the primary root.
        """
        real = _real(path)
        if real == "/":
            return "it is the filesystem root"
        if real == self.home:
            return "it is your home directory"
        if ".git" in path.split("/") or ".git" in real.split("/"):
            return "it is, or is inside, a .git directory"
        if real == self.primary:
            return None if narrowed else "it is the root of the primary clone"
        if _inside(self.primary, real):
            return "it contains the primary clone"
        if _inside(real, self.primary):
            return None
        if any(real == w or _inside(real, w) for w in self.linked):
            return None
        if any(_inside(real, r) for r in self.extra):
            return None
        return OUTSIDE

    def pattern_problem(self, base: str, comps: List[str]) -> Optional[str]:
        """Why the entries under ``base`` that match the wildcard path ``comps`` must not be
        deleted, or None. The pattern does not take the whole of ``base``."""
        real = _real(base)
        if ".git" in base.split("/") + real.split("/") or any(
                c.startswith(".") and fnmatch.fnmatchcase(".git", c) for c in comps):
            return "it is inside, or can match, a .git directory"
        for top, what in ((self.home, "your home directory"), (self.primary, "the primary clone")):
            below = top[len(real.rstrip("/")) + 1:].split("/") if _inside(top, real) else []
            if len(comps) <= len(below) and all(fnmatch.fnmatchcase(b.lower(), c.lower())
                                                for b, c in zip(below, comps)):
                return "it can match %s or a directory that contains it" % what
        if (real == self.primary or _inside(real, self.primary)
                or any(real == r or _inside(real, r) for r in self.linked + self.extra)):
            return None
        return OUTSIDE


def _braces(text: str) -> List[str]:
    """Every word a ``{a,b}`` list stands for."""
    m = _BRACE.search(text)
    if not m:
        return [text]
    return [w for alt in m.group(1).split(",")
            for w in _braces(text[:m.start()] + alt + text[m.end():])]


def _unresolved(shown: str, why: str) -> str:
    return ("fleetkit guard: refused a recursive delete because '%s' cannot be checked (%s). "
            "Run it again with a literal absolute path for each target, and join any `cd` to "
            "the delete with `&&`." % (shown, why))


def _refused(shown: str, why: str, at: str, cwds: List[Optional[str]]) -> str:
    hint = " A `cd` before it is joined with `;` and may fail: use `&&`." if len(cwds) > 1 else ""
    if "root of the primary clone" in why:
        advice = ("Name the entries to delete instead (`rm -rf build dist *.egg-info`), or give "
                  "`find` a `-name` test.")
    else:
        advice = "If this one is needed, ask the human to run it."
    return ("fleetkit guard: refused a recursive delete of '%s': %s (resolved to %s).%s Recursive "
            "deletes are allowed for named entries inside this project, its worktrees, the temp "
            "directories and guards.allowed_delete_roots. %s" % (shown, why, at, hint, advice))


def _target_problem(shown: str, target: Optional[str], cwds: List[Optional[str]],
                    roots: _Roots, mode: str = "", names: List[Name] = ()) -> Optional[str]:
    if target is None:
        return _unresolved(shown, "the command does not name what it deletes")
    for cwd in cwds:
        text = _expand(target, cwd)
        if ("$" in text or "`" in text or text.startswith("~") or _BRACE_ESCAPE.search(text)
                or text.count(",") > 12):
            return _unresolved(shown, "it uses a variable, a command substitution or a brace list "
                                      "the guard does not expand")
        for word in _braces(text):
            path = _join(cwd, word)
            if path is None:
                return _unresolved(shown, "it is relative to a directory the guard cannot work out")
            parts = path.split("/")
            first = next((k for k, part in enumerate(parts) if GLOB & set(part)), None)
            at = path if first is None else ("/".join(parts[:first]) or "/")
            if mode == "git":
                why = "one of its tests can match a .git directory or what is inside one"
            elif first is None:
                why = (roots.problem(path, narrowed=(mode == "narrow"))
                       or _git_dir_match(path, names))
            elif first == len(parts) - 1 and not _literal(parts[first]):
                why = roots.problem(at)  # a bare wildcard takes the whole directory
            else:
                why = roots.pattern_problem(at, parts[first:])
            if why:
                return _refused(shown, why, at, cwds)
    return None


def _delete_problem(project, parts: List[Part]) -> Optional[str]:
    found = [d for part in parts for d in _deletes(part)]
    if not found:
        return None
    roots = _Roots(project)
    for shown, target, cwds, mode, names in found:
        problem = _target_problem(shown, target, cwds, roots, mode, names)
        if problem:
            return problem
    return None


# ---------------------------------------------------------------- primary write

def _primary_on(cfg) -> bool:
    return bool(cfg.get("guards.primary_write", True)) and bool(cfg.get("project.worktrees", True))


def _setup_hint(project) -> str:
    """One sentence for the state just after ``fleet init``, when a worktree cannot help; else ''."""
    primary = str(project.primary)
    ledgers = str(project.cfg.get("ledgers.dir", "fleet")).strip("/") or "fleet"
    missing = []
    if os.path.exists(os.path.join(primary, "fleet.toml")) and not gitcmd.is_tracked(primary, "fleet.toml"):
        missing.append("fleet.toml")
    if os.path.isdir(os.path.join(primary, ledgers)) and not gitcmd.run(
            ["ls-files", "--", ledgers], primary)[1].strip():
        missing.append(ledgers + "/")
    if not missing:
        return ""
    many = len(missing) > 1
    return ("%s %s not committed yet, so a new worktree would not have %s: run "
            "`fleet init --commit`, or ask the person to commit %s in their own terminal."
            % (" and ".join(missing), "are" if many else "is", "them" if many else "it",
               "them" if many else "it"))


def _primary_git_problem(project, parts: List[Part]) -> Optional[str]:
    for word, args, cwds in parts:
        if word != "git":  # `fleet ...` is exempt: the landing command moves the branch itself
            continue
        sub, rest, local = _git(args, cwds)
        if sub not in GIT_WRITES or (sub == "checkout" and not rest) \
                or (sub == "stash" and rest[:1] and rest[0] in ("list", "show")):
            continue
        cwd = local[-1] if local else None
        if cwd and project.is_primary(cwd):
            advice = _setup_hint(project) or (
                "Run `fleet wt new <slug>`, do the work in that worktree, and land it with "
                "`fleet land integrate <slug>`.")
            return ("fleetkit guard: `git %s` in the primary clone (%s) is refused. The primary "
                    "stays on the protected branch with a clean tree so that landings work. %s"
                    % (sub, cwd, advice))
    return None


def _primary_file_problem(ev: Event) -> Optional[str]:
    value = ev.tool_input.get("file_path") or ev.tool_input.get("notebook_path")
    if not value or not _primary_on(ev.cfg):
        return None
    project = ev.project
    path = os.path.normpath(os.path.join(str(ev.cwd), _expand(str(value))))
    path = os.path.join(_real(os.path.dirname(path)), os.path.basename(path))
    primary = _real(project.primary)
    if not _inside(path, primary) or not project.is_primary(os.path.dirname(path)):
        return None
    rel = os.path.relpath(path, primary)
    allow = ev.cfg.get("guards.primary_write_allow", []) or []
    if any(fnmatch.fnmatch(rel, str(pattern)) for pattern in allow):
        return None
    if not gitcmd.is_tracked(primary, rel):
        return None
    hint = _setup_hint(project)
    return ("fleetkit guard: '%s' is a tracked file in the primary clone (%s). The primary stays "
            "clean so that landings work. %sRun `fleet wt new <slug>` and edit the file's copy in "
            "that worktree. Untracked files in the primary stay writable."
            % (rel, primary, hint + " After that: " if hint else ""))


# ---------------------------------------------------------------- the other checks

def _protected_problem(ev: Event) -> Optional[str]:
    raws = [str(p) for p in ev.cfg.get("guards.protected_paths", []) or [] if p]
    if not raws:
        return None
    home = _home()
    command = str(ev.tool_input.get("command") or "") if ev.tool_name == "Bash" else ""
    expanded = _TILDE.sub(lambda _m: home, _HOME_VAR.sub(lambda _m: home, command))
    values = [ev.tool_input.get(k) for k in FILE_KEYS]
    paths = [_real(os.path.join(str(ev.cwd), _expand(v))) for v in values if isinstance(v, str) and v]
    for raw in raws:
        plain = os.path.normpath(os.path.join(str(ev.project.primary), _expand(raw)))
        real = _real(plain)
        hit = any(p == real or _inside(p, real) for p in paths)
        for needle in ({raw.rstrip("/") or "/", plain, real} if command else ()):
            pattern = r"(?<![\w.~-])" + re.escape(needle) + r"(?![\w.-])"
            hit = hit or bool(re.search(pattern, command) or re.search(pattern, expanded))
        if hit:
            return ("fleetkit guard: '%s' is a protected path (guards.protected_paths in "
                    "fleet.toml). Do not read, write or list it. If the task needs something "
                    "from it, ask the human to fetch it." % raw)
    return None


def _is_chief(ev: Event) -> bool:
    try:
        from . import inbox
        chief = inbox.chief(ev.project) or {}
    except Exception:
        return False
    return bool(ev.session_id) and chief.get("session_id") == ev.session_id


def _ask_human_problem(ev: Event) -> Optional[str]:
    if ev.cfg.get("guards.ask_human", "allow") != "redirect" or _is_chief(ev):
        return None
    decisions = "%s/decisions.md" % str(ev.cfg.get("ledgers.dir", "fleet")).rstrip("/")
    return ("fleetkit guard: AskUserQuestion is redirected in this project "
            "(guards.ask_human = \"redirect\"), because nobody may be waiting at this terminal. "
            "Send the question, the options and your recommendation to the chief with "
            "`fleet inbox send \"...\"`. Add one row to %s in your worktree with the decision "
            "you are proceeding on, then carry on. The chief answers only to overrule it."
            % decisions)


def _bash_problem(ev: Event) -> Optional[str]:
    cfg = ev.cfg
    command = str(ev.tool_input.get("command") or "")
    delete_on = bool(cfg.get("guards.destructive_delete", True))
    write_on = _primary_on(cfg)
    if not (delete_on or write_on) or not _INTERESTING.search(command):
        return None
    try:
        parts = list(_parts(command, [_real(ev.cwd)]))
    except ValueError:  # unbalanced quotes: the one fail-closed path
        if delete_on and _RECURSIVE.search(command):
            return _unresolved(command.strip()[:80], "the command's quoting could not be parsed: "
                                                     "look for an unbalanced quote")
        return None
    problem = _delete_problem(ev.project, parts) if delete_on else None
    if not problem and write_on:
        problem = _primary_git_problem(ev.project, parts)
    return problem


def on_pre_tool(ev: Event) -> Optional[Result]:
    problem = _protected_problem(ev)
    if not problem:
        if ev.tool_name == "Bash":
            problem = _bash_problem(ev)
        elif ev.tool_name in WRITE_TOOLS:
            problem = _primary_file_problem(ev)
        elif ev.tool_name == "AskUserQuestion":
            problem = _ask_human_problem(ev)
    return Result(deny=problem) if problem else None
