"""Tell a POSIX shell command that only reads from one that might write (I9 guard).

The I9 guard denies a shell command that names a governed path, because the shell is an
unmediated write channel. A command that provably only reads (`ls`, `cat`, `git log`…) is
let through instead (issue #52): agents list and read the workspace all the time, and a
refusal there only costs them turns.

"Provably" is conservative. A command is read-only when:

- it parses as POSIX words, `#` included as an ordinary character (a comment could hide a
  following line), and holds no command or process substitution, no here-document, no
  background job, and no redirection other than to `/dev/null` or between descriptors;
- the shell expands none of it into words this check does not see: no parameter
  (`${X:-…}`, `$'\x2d…'`) outside single quotes, no unquoted brace (`-{delete,print}`), and
  no glob that starts a word (a file named `-delete` would become an option);
- every simple command of it, through `;`, `&&`, `||`, `|` and newlines, names a known
  reading program by its bare name, with no leading variable assignment (`PATH=…`), and
  that program resolves to an executable the current user cannot modify (so a planted
  `cat` earlier on the `PATH` does not pass), or is a shell builtin;
- the program is used without an option or operand that writes or runs something:
  `sort -o`, `uniq IN OUT`, `find -exec`, `tree -o`, `git -c`, `git diff --ext-diff`…,
  long options abbreviated included (`sort --out=`: getopt_long and Git take any
  unambiguous prefix).

Anything else is not read-only, and the guard keeps denying it. What this cannot see is a
helper the configuration of a reading program runs (a Git `core.fsmonitor` or textconv
driver set in a user-level file): that is the textual guard's documented limit, behind the
core's commit-set check and C6.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from typing import Callable

from .shell_words import mask_quoted

# Shell builtins: no executable is looked up for them.
_BUILTINS = frozenset({"cd", "echo", "false", "pwd", "test", "true", "["})
# Programs that read files or print, and cannot write a file by themselves.
_READERS = frozenset({
    "basename", "cat", "cmp", "cut", "date", "diff", "dirname", "du", "egrep", "fgrep",
    "file", "find", "grep", "head", "id", "jq", "ls", "nl", "readlink", "realpath", "rg",
    "sort", "stat", "tail", "tree", "uniq", "wc", "which", "whoami",
})
# Git subcommands that read the repository.
_GIT_READERS = frozenset({
    "cat-file", "describe", "diff", "for-each-ref", "log", "ls-files", "ls-tree", "rev-list",
    "rev-parse", "show", "show-ref", "status",
})
# Git options that run a program or redirect output, wherever they appear.
_GIT_EXECUTING = ("--ext-diff", "--textconv", "--filters", "--output", "--exec-path",
                  "--config-env", "--upload-pack", "--receive-pack")
_OPERATORS = frozenset({";", "&&", "||", "|"})
# Discarded or merged output. A descriptor number counts only as a whole word: in
# `report2>/dev/null` the `2` is the file's, and only `>/dev/null` is discarded. A target
# ends at a blank, an operator or another redirection (`2>&1>/dev/null`).
_DESCRIPTOR = r"(?:(?<![^\s;&|()])\d+)"
_TARGET_END = r"(?![^\s;&|()<>])"
# `2>&1`, `>&2`, `2>& 1`, `2>&-`: merged or closed, any shell.
_MERGED = rf"{_DESCRIPTOR}?>&\s*(?:\d+|-){_TARGET_END}"
# `2>/dev/null`, `>/dev/null`, `&>/dev/null`: discarded, POSIX only (PowerShell writes a file
# `\dev\null` on the current drive). `/dev/null` only as a whole word: `2>/dev/null/../x`
# names a file.
_DISCARDED = rf"(?:{_DESCRIPTOR}|&)?>>?\s*/dev/null{_TARGET_END}"
_HARMLESS_REDIRECTIONS = {
    False: re.compile(f"{_DISCARDED}|{_MERGED}"),
    True: re.compile(_MERGED),
}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def discard_harmless_redirections(command: str, powershell: bool = False) -> str:
    """`command` without its discarded or merged output (`2>&1`, `2>/dev/null`…): they name
    no file, for this check and for the I9 guard alike. A redirection to a file stays, and
    so does `/dev/null` in PowerShell, where it is a file. Only what the shell reads as an
    operator is discarded: quoted or escaped text (`rm 'report>&1;backup'`) stays whole."""
    masked = mask_quoted(command, powershell)
    pieces, kept = [], 0
    for harmless in _HARMLESS_REDIRECTIONS[powershell].finditer(masked):
        pieces += [command[kept:harmless.start()], " "]
        kept = harmless.end()
    return "".join(pieces) + command[kept:]


def is_read_only(
    command: str,
    which: Callable[[str], str | None] = shutil.which,
    powershell: bool = False,
) -> bool:
    """Whether every part of `command` only reads (see the module docstring)."""
    if any(marker in command for marker in ("$(", "`", "<(", ">(", "<<")) or _expands(command):
        return False
    stripped = discard_harmless_redirections(command, powershell)
    lexer = shlex.shlex(stripped.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes: not provably anything
        return False
    simple: list[str] = []
    for token in (*tokens, ";"):
        if token in _OPERATORS:
            if simple and not _reads(simple, which):
                return False
            simple = []
        elif token and set(token) <= set("();<>|&"):
            return False  # a redirection, a subshell or a background job
        else:
            simple.append(token)
    return True


def _expands(command: str) -> bool:
    """Whether the shell would expand part of `command` into text this check cannot see:
    a parameter, outside single quotes; a brace, unquoted; a glob opening a word, unquoted
    (a lone `[`, the test builtin, is no glob)."""
    quote, escaped, word_start = "", False, True
    for index, char in enumerate(command):
        if escaped:
            escaped, word_start = False, False
        elif quote == "'" or (quote == '"' and char not in '\\$'):
            # A closing quote leaves the word as it was: `""*` still opens with a glob.
            quote, word_start = ("", word_start) if char == quote else (quote, False)
        elif char == "\\":
            escaped = True
        elif char in "${":  # within double quotes, only `$` gets this far
            return True
        elif char in "'\"":
            quote = char
        elif word_start and (
            char in "*?" or (char == "[" and command[index + 1 : index + 2].strip())
        ):
            return True
        else:
            word_start = char.isspace() or char in ";&|()<>"
    return False


def _names_option(word: str, options: tuple[str, ...]) -> bool:
    """Whether `word` gives one of the long `options` (with or without `=value`), or an
    abbreviation of it: getopt_long and Git accept any unambiguous prefix (`--out=x`)."""
    if not word.startswith("--") or word == "--":
        return False
    name = word.partition("=")[0]
    return any(option.startswith(name) or name.startswith(option) for option in options)


def _short_cluster(word: str, letters: str) -> bool:
    """Whether `word` is a cluster of short options holding one of `letters` (`-uo`)."""
    return word.startswith("-") and not word.startswith("--") and any(
        letter in word for letter in letters)


def _reads(words: list[str], which: Callable[[str], str | None]) -> bool:
    program, arguments = words[0], words[1:]
    if _ASSIGNMENT.match(program) or "/" in program:
        return False  # `PATH=… cat`, `/tmp/cat`: which executable runs is not established
    if program in _BUILTINS:
        return True
    if program not in _READERS and program != "git":
        return False
    if not _trusted(program, which):
        return False
    if program == "git":
        return _git_reads(arguments)
    return _reads_with(program, arguments)


def _trusted(program: str, which: Callable[[str], str | None]) -> bool:
    """The executable `program` resolves to, and its folder, are not writable here."""
    located = which(program)
    if not located:
        return False
    real = os.path.realpath(located)
    return not os.access(real, os.W_OK) and not os.access(os.path.dirname(real), os.W_OK)


def _reads_with(program: str, arguments: list[str]) -> bool:
    if program == "find":
        return not any(word in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint",
                                "-fprint0", "-fprintf", "-fls") for word in arguments)
    if program == "sort":
        return not any(
            _names_option(word, ("--output", "--temporary-directory", "--compress-program"))
            or _short_cluster(word, "oT")
            for word in arguments
        )
    if program == "uniq":
        # `uniq [OPTION]... [INPUT [OUTPUT]]`: a second operand is written.
        operands, skip = 0, False
        for word in arguments:
            if skip:
                skip = False
            elif word in ("-f", "-s", "-w"):
                skip = True
            elif not word.startswith("-") or word == "-":
                operands += 1
        return operands <= 1
    if program == "tree":
        return not any(word == "-o" or word.startswith("-o") for word in arguments)
    if program == "file":
        return not any(
            _names_option(word, ("--compile",)) or _short_cluster(word, "C")
            for word in arguments
        )
    if program == "rg":
        return not any(word.startswith("--pre") for word in arguments)
    return True


def _git_reads(arguments: list[str]) -> bool:
    rest = list(arguments)
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option == "-C" and rest:
            rest.pop(0)
        elif option not in ("--no-pager", "-P"):
            return False  # `-c key=value`, `--git-dir`…: the configuration could run a helper
    if not rest:
        return False
    subcommand, options = rest[0], rest[1:]
    if any(_names_option(word, _GIT_EXECUTING) for word in options):
        return False
    if subcommand in _GIT_READERS:
        return True
    if subcommand == "config":
        # `git config <key>` and `--get*` / `--list` read; a value or any other mode writes.
        flags = [word for word in options if word.startswith("-")]
        names = [word for word in options if not word.startswith("-")]
        reading = any(flag.startswith("--get") or flag in ("--list", "-l") for flag in flags)
        scopes = {"--global", "--local", "--system", "--show-origin", "--show-scope"}
        return reading or (len(names) == 1 and set(flags) <= scopes)
    return False


__all__ = ["discard_harmless_redirections", "is_read_only"]
