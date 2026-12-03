"""Tell a POSIX shell command that only reads from one that might write (I9 guard).

The I9 guard denies a shell command that names a governed path, because the shell is an
unmediated write channel. A command that provably only reads (`ls`, `cat`, `git log`…) is
let through instead (issue #52): agents list and read the workspace all the time, and a
refusal there only costs them turns.

"Provably" is conservative. A command is read-only when it parses, holds no command or
process substitution, no here-document, no background job, no redirection other than to
`/dev/null` or between descriptors, and every simple command of it, through `;`, `&&`,
`||` and `|`, is a known reading program used without a writing option. Anything else is
not read-only, so the guard keeps denying it.
"""

from __future__ import annotations

import re
import shlex

# Programs that read files or print, and cannot write a file by themselves.
_READERS = frozenset({
    "basename", "cat", "cd", "cmp", "cut", "date", "diff", "dirname", "du", "echo", "egrep",
    "false", "fgrep", "file", "grep", "head", "id", "jq", "ls", "nl", "pwd",
    "readlink", "realpath", "rg", "sort", "stat", "tail", "test", "tree", "true", "uniq", "wc",
    "which", "whoami", "[",
})
# Options that make an otherwise reading program write, run, or follow a command.
_WRITING_OPTIONS = {
    "find": ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0",
             "-fprintf", "-fls"),
    "sort": ("-o", "--output"),
    "rg": ("--pre",),
    "diff": ("--output",),
}
# Git subcommands that only read the repository.
_GIT_READERS = frozenset({
    "blame", "cat-file", "describe", "diff", "for-each-ref", "grep", "log", "ls-files",
    "ls-tree", "rev-list", "rev-parse", "shortlog", "show", "show-ref", "status",
})
# Git options taking a value as the next word, before the subcommand.
_GIT_VALUED_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_OPERATORS = frozenset({";", "&&", "||", "|"})
# `2>/dev/null`, `>/dev/null`, `&>/dev/null`, `2>&1`, `>&2`: discarded or merged output.
_HARMLESS_REDIRECTIONS = re.compile(r"(?:\d*|&)>>?\s*/dev/null\b|\d*>&\d")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def is_read_only(command: str) -> bool:
    """Whether every part of `command` only reads (see the module docstring)."""
    if any(marker in command for marker in ("$(", "`", "<(", ">(", "<<")):
        return False
    stripped = _HARMLESS_REDIRECTIONS.sub(" ", command)
    lexer = shlex.shlex(stripped.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes: not provably anything
        return False
    simple: list[str] = []
    for token in (*tokens, ";"):
        if token in _OPERATORS:
            if simple and not _reads(simple):
                return False
            simple = []
        elif token and set(token) <= set("();<>|&"):
            return False  # a redirection, a subshell or a background job
        else:
            simple.append(token)
    return True


def _reads(words: list[str]) -> bool:
    while words and _ASSIGNMENT.match(words[0]):
        words = words[1:]  # `LC_ALL=C sort`: the assignment only scopes the command
    if not words:
        return True
    program = words[0].rsplit("/", 1)[-1]
    if program == "git":
        return _git_reads(words[1:])
    if program == "find":
        return not any(word in _WRITING_OPTIONS["find"] for word in words[1:])
    if program not in _READERS:
        return False
    writing = _WRITING_OPTIONS.get(program, ())
    return not any(word == option or word.startswith(option + "=")
                   for word in words[1:] for option in writing)


def _git_reads(words: list[str]) -> bool:
    rest = list(words)
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option in _GIT_VALUED_OPTIONS and rest:
            rest.pop(0)
    if not rest:
        return False
    subcommand, arguments = rest[0], rest[1:]
    if any(word == "--output" or word.startswith("--output=") for word in arguments):
        return False
    if subcommand in _GIT_READERS:
        return True
    if subcommand == "config":
        # `git config <key>` and `--get*` / `--list` read; a value or any other mode writes.
        flags = [word for word in arguments if word.startswith("-")]
        names = [word for word in arguments if not word.startswith("-")]
        reading = any(flag.startswith("--get") or flag in ("--list", "-l") for flag in flags)
        scopes = {"--global", "--local", "--system", "--show-origin", "--show-scope"}
        return reading or (len(names) == 1 and set(flags) <= scopes)
    return False


__all__ = ["is_read_only"]
