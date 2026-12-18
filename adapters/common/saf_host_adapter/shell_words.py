"""Read a shell command into the words the I9 guard checks, POSIX shell or PowerShell.

The guard looks for a governed path among the words of a command, and takes the target of
an output redirection for a path always. Splitting on whitespace is not enough for that,
because a quote state that leaks hides every redirection after it. This reader follows:

- quotes and escapes: a `>` inside `'%h>%s'`, `"…"` or `$'…'`, or after an escape (`\\` in
  a POSIX shell, a backtick in PowerShell), is text;
- comments: `#` at the start of a word, outside quotes, runs to the end of the line, and a
  quote inside it opens nothing (`# don't`); PowerShell also has `<# … #>` blocks;
- lines: an unquoted newline ends a command, like `;`;
- here-documents (POSIX): the body of `<<'EOF'` is data and is skipped; the body of
  `<<EOF` is read with its quotes as text, since only its substitutions run;
  PowerShell here-strings (`@'…'@`, `@"…"@`) alike;
- command substitution: `$( … )` and backticks (POSIX), inside double quotes too, hold
  commands whose words are read like any other;
- parameter expansion: `${ … }` is one word up to its `}`, where a blank, `#` or `>` is
  text (`${UNSET:- #}` opens no comment); bash reads its quotes and substitutions;
- attached operators: `ok>x.md` is the word `ok`, then the redirection `>x.md`; a
  descriptor counts only as a whole word (`2>x`), so in `report2>x` the `2` is the file's;
  the `)` closing a subshell or a substitution ends the word before it, so in
  `(rm report)2>x` the operand is `report`;
- process substitution (POSIX): `>(cmd)` is a word, not a redirection.

It reads; it runs and expands nothing. Where it cannot tell, a `>` stays a redirection and
its target is checked: a doubt denies a command, it never lets a write through. Its known
limit is a `case` pattern inside `$( … )`, whose `)` closes the substitution early.
"""

from __future__ import annotations

import re
from typing import NamedTuple


class Word(NamedTuple):
    """A word as written (quotes and escapes kept), and whether it opens with an output
    redirection operator (`>`, `2>>`, `&>`, `>&`…)."""

    text: str
    redirection: bool


# An unquoted one of these starts a new word, where `#` opens a comment.
_POSIX_WORD_STARTS = frozenset(";&|()<>")
_POWERSHELL_WORD_STARTS = frozenset(";&|(){}<>")
_BLANKS = frozenset(" \t\r\f\v")
_DESCRIPTOR = re.compile(r"[0-9]+")
_HEREDOC = re.compile(
    r"<<(?!<)(-?)[ \t]*((?:\$'(?:[^'\\]|\\.)*'|[^\s;&|<>()'\"\\]|\\.|'[^']*'|\"(?:[^\"\\]|\\.)*\")+)"
)
_CONTROL = re.compile(r";;&|;;|;&|&&|\|\||\|&|[;&|]")
_ANSI_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
_COMMAND_CONTEXTS = frozenset({"", "$(", "(", "`"})


class _Reader:
    def __init__(self, command: str, powershell: bool, context: str = "") -> None:
        self.text = command
        self.powershell = powershell
        self.escape = "`" if powershell else "\\"
        self.word_starts = _POWERSHELL_WORD_STARTS if powershell else _POSIX_WORD_STARTS
        self.stack = [context]
        self.words: list[Word | None] = []
        self.start: int | None = None  # where the current word began
        self.redirection = False  # whether the current word opens with a redirection
        self.operator_end = -1  # just past the `>` of the last operator (`>>` is one)
        self.word_start = 0  # where `#` would open a comment
        self.last_plain = -1  # the last character read as itself, unescaped
        self.heredocs: list[tuple[str, bool, bool]] = []  # delimiter, quoted, tabs stripped
        self.arithmetic_ends: list[int] = []  # just past the `))` of each open `((`

    def read(self) -> list[Word | None]:
        index, length = 0, len(self.text)
        while index < length:
            context = self.stack[-1]
            if context in _COMMAND_CONTEXTS:
                index = self._command_char(index)
            else:
                index = self._quoted_char(index, context)
        self._end_word(length)
        return self.words

    # Inside quotes ------------------------------------------------------------------------

    def _quoted_char(self, index: int, context: str) -> int:
        text, char = self.text, self.text[index]
        if context in ("'", "@'"):
            closing = "'" if context == "'" else "\n'@"
            if text.startswith(closing, index):
                self.stack.pop()
                return index + len(closing)
            return index + 1
        if context == "$'":
            if char == "\\":
                return index + 2
            if char == "'":
                self.stack.pop()
            return index + 1
        if context == "((" and index == self.arithmetic_ends[-1] - 2:
            self.stack.pop()
            self.arithmetic_ends.pop()
            return index + 2
        # `"`, `@"` (PowerShell), `<<` (an unquoted here-document body), `((` (arithmetic,
        # where no operator is one of the shell's) and `${` (a parameter expansion, whose
        # blanks, `#` and `>` are its text): only their substitutions run.
        if char == self.escape:
            return index + 2
        closing = {'"': '"', '@"': '\n"@', "${": "}"}.get(context)
        if closing and text.startswith(closing, index):
            self.stack.pop()
            return index + len(closing)
        if context == "${":
            if self.powershell:  # `${…}` is a variable name
                return index + 1
            if char in "'\"":  # bash reads quotes in an expansion: `${x:-'}'}` is `}`
                return self._open_quote(index)
            if text.startswith("${", index):
                self.stack.append("${")
                return index + 2
            self.last_plain = index  # a `$` before `'` opens `$'`
        if text.startswith("$(", index):
            self.stack.append("$(")
            self.word_start = index + 2
            return index + 2
        if char == "`" and not self.powershell:
            self.stack.append("`")
            self.word_start = index + 1
            return index + 1
        return index + 1

    # Outside quotes -----------------------------------------------------------------------

    def _command_char(self, index: int) -> int:
        text, char = self.text, self.text[index]
        if char == self.escape:
            if text.startswith("\n", index + 1):  # a line continuation joins, as in `re\<LF>port`
                if self.start is None:
                    self.word_start = index + 2
                return index + 2
            self._begin(index)
            return index + 2
        if char in _BLANKS or char == "\n":
            self._end_word(index)
            self.word_start = index + 1
            if char == "\n":
                self.words.append(None)
                return self._skip_heredoc_bodies(index + 1)
            return index + 1
        if self.powershell and text.startswith("<#", index):
            self._end_word(index)
            closing = text.find("#>", index + 2)
            self.word_start = len(text) if closing < 0 else closing + 2
            return self.word_start
        if char == "#" and index == self.word_start:
            self._end_word(index)
            newline = text.find("\n", index)
            return len(text) if newline < 0 else newline
        if char in ";&|" and not self._in_redirection(index):  # a control operator: a word
            self._end_word(index)
            operator = _CONTROL.match(text, index).group()
            self.words.append(Word(operator, False))
            self.word_start = index + len(operator)
            return index + len(operator)
        self._begin(index)
        if char in "'\"":
            return self._open_quote(index)
        if char == "`" and not self.powershell:
            if self.stack[-1] == "`":
                self._close_substitution(index)
            else:
                self.stack.append("`")
            return index + 1
        if not self.powershell and (
            text.startswith("$((", index) or (text.startswith("((", index) and index == self.word_start)
        ):
            opening = index + (3 if char == "$" else 2)
            end = _arithmetic_end(text, opening)
            if end is not None:
                self.stack.append("((")
                self.arithmetic_ends.append(end)
                return opening
        if char == "$" and text.startswith("${", index):  # one word up to its `}`
            self.stack.append("${")
            return index + 2
        if char == "$" and text.startswith("$(", index):
            self.stack.append("$(")
            self.word_start = index + 2
            return index + 2
        if char == "(":
            self.stack.append("(")
        elif char == ")" and self.stack[-1] in ("$(", "("):
            self._close_substitution(index)
        elif char == "<" and not self.powershell and text[index - 1 : index] != "<":
            heredoc = _HEREDOC.match(text, index)
            if heredoc is not None:
                delimiter = heredoc.group(2)
                quoted = any(mark in delimiter for mark in "'\"\\")
                self.heredocs.append((_unquote(delimiter), quoted, bool(heredoc.group(1))))
        elif char == ">" and not (not self.powershell and text.startswith("(", index + 1)):
            self._cut_before_operator(index)
        if char in self.word_starts:
            self.word_start = index + 1
        self.last_plain = index
        return index + 1

    def _in_redirection(self, index: int) -> bool:
        """Whether the `&` or `|` at `index` belongs to a redirection (`&>`, `>&`, `>|`)."""
        char = self.text[index]
        return (char == "&" and self.text.startswith(">", index + 1)) or (
            char in "&|" and index == self.operator_end
        )

    def _open_quote(self, index: int) -> int:
        text, char = self.text, self.text[index]
        before = index - 1
        plain_before = before == self.last_plain and before >= 0
        if char == "'" and plain_before and not self.powershell and text[before] == "$":
            self.stack.append("$'")
        elif plain_before and self.powershell and text[before] == "@" and (
            text[index + 1 :].split("\n", 1)[0].strip() == "" and "\n" in text[index:]
        ):
            self.stack.append("@" + char)
            return text.index("\n", index)  # the body opens on the next line
        else:
            self.stack.append(char)
        return index + 1

    def _cut_before_operator(self, index: int) -> None:
        if index == self.operator_end:  # the second `>` of `>>`
            self.operator_end = -1
            return
        self.operator_end = index + 1
        start = index if self.start is None else self.start
        prefix = self.text[start:index]
        if not self.redirection and (_DESCRIPTOR.fullmatch(prefix) or prefix == "&"):
            cut = start
        elif prefix.endswith("&"):
            cut = index - 1
        else:
            cut = index
        if cut > start:
            self.words.append(Word(self.text[start:cut], self.redirection))
        self.start, self.redirection = cut, True

    def _close_substitution(self, index: int) -> None:
        """At the `)` or backtick closing a substitution or a subshell, the word read inside
        ends. Back inside quotes, the rest of the quoted text is a new word. Back among
        commands, what follows is a word of its own: the `)` of a subshell is an operator,
        so `(rm report)2>/dev/null` deletes `report` and sends descriptor 2 away. After
        `$( … )` bash goes on with the word (`$(echo hi)2>x` writes `hi2` to x), and read
        apart, the target is checked all the same."""
        self.stack.pop()
        self._end_word(index)
        # Quoted text goes on; a here-document body outside `$( … )` is data.
        if self.stack[-1] not in _COMMAND_CONTEXTS and self.stack[-1] != "<<":
            self.start = index + 1

    def _skip_heredoc_bodies(self, index: int) -> int:
        """Past the bodies of the here-documents opened on the line just ended."""
        text = self.text
        while self.heredocs:
            delimiter, quoted, tabs = self.heredocs.pop(0)
            body_start = index
            while index < len(text):
                end = text.find("\n", index)
                line_end = len(text) if end < 0 else end
                line = text[index:line_end]
                if (line.lstrip("\t") if tabs else line) == delimiter:
                    break
                index = line_end + 1
            body = text[body_start:min(index, len(text))]
            # The body may be a script fed to an interpreter: each of its words still counts
            # for the names it holds, never as a redirection. Only the substitutions of an
            # unquoted body run as commands.
            self.words.extend(Word(part, False) for part in body.split())
            self.words.append(None)
            if not quoted:
                self.words.extend(_Reader(body, self.powershell, "<<").read())
            end = text.find("\n", index)
            index = len(text) if end < 0 else end + 1
            self.words.append(None)
        self.word_start = index
        return index

    def _begin(self, index: int) -> None:
        if self.start is None:
            self.start = index

    def _end_word(self, index: int) -> None:
        if self.start is not None and index > self.start:
            self.words.append(Word(self.text[self.start:index], self.redirection))
        self.start, self.redirection = None, False


def _arithmetic_end(text: str, start: int) -> int | None:
    """Where the arithmetic opened by `((` or `$((` before `start` ends, just past its `))`,
    or None when bash reads it otherwise: `((echo hi) > x)` is a subshell in a subshell, and
    writes x. Anything quoted or escaped in it is not taken for arithmetic either."""
    depth = 0
    for index in range(start, len(text)):
        char = text[index]
        if char in "'\"`\\\n":
            return None
        if char == "(":
            depth += 1
        elif char == ")":
            if depth:
                depth -= 1
            elif text.startswith("))", index):
                return index + 2
            else:
                return None
    return None


def _unquote(word: str) -> str:
    """A here-document delimiter after the shell's quote removal: `"E'OF"` is `E'OF`,
    `$'EOF'` and `\\EOF` are `EOF`."""
    out, index = [], 0
    while index < len(word):
        char = word[index]
        if char == "\\" and index + 1 < len(word):
            if word[index + 1] != "\n":  # a line continuation is removed whole
                out.append(word[index + 1])
            index += 2
        elif word.startswith("$'", index):
            index += 2
            while index < len(word) and word[index] != "'":
                if word[index] == "\\" and index + 1 < len(word):
                    escaped = word[index + 1]
                    out.append(_ANSI_ESCAPES.get(escaped, "\\" + escaped))
                    index += 2
                else:
                    out.append(word[index])
                    index += 1
            index += 1
        elif char == "'":
            end = word.find("'", index + 1)
            end = len(word) if end < 0 else end
            out.append(word[index + 1 : end])
            index = end + 1
        elif char == '"' or word.startswith('$"', index):
            index += 2 if char == "$" else 1
            while index < len(word) and word[index] != '"':
                if word[index] == "\\" and word[index + 1 : index + 2] in ("$", "`", '"', "\\"):
                    out.append(word[index + 1])
                    index += 2
                else:
                    out.append(word[index])
                    index += 1
            index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def unquote(word: str, powershell: bool = False) -> str:
    """`word` after the shell's quote removal: what a command receives, or what a
    redirection opens (`>&"1>"` writes the file `1>`; `>&"1"` merges into descriptor 1)."""
    if not powershell:
        return _unquote(word)
    out, index, quote = [], 0, ""
    while index < len(word):
        char = word[index]
        if char == "`" and quote != "'" and index + 1 < len(word):
            if word[index + 1] != "\n":  # a line continuation is removed whole
                out.append(word[index + 1])
            index += 2
            continue
        if quote and char == quote:
            if word.startswith(quote * 2, index):  # `''` or `""`: the quote itself
                out.append(quote)
                index += 2
                continue
            quote = ""
        elif not quote and char in "'\"":
            quote = char
        else:
            out.append(char)
        index += 1
    return "".join(out)


def shell_words(command: str, powershell: bool = False) -> list[Word | None]:
    """The words of `command` in order, comments left out, with `None` for each line break
    outside quotes. See the module docstring for what is followed."""
    return _Reader(command, powershell).read()


def mask_quoted(command: str, powershell: bool = False) -> str:
    """`command` with every quoted or escaped character, the quote marks included, replaced
    by a NUL: a pattern searched in the result only matches what the shell reads as an
    operator. The length is kept, so a match's span is the same in `command`."""
    escape = "`" if powershell else "\\"
    masked, quote, index = list(command), "", 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            masked[index] = "\0"
            quote = "" if char == "'" else quote
        elif quote:  # `"` or `$'`
            masked[index] = "\0"
            if char == (escape if quote == '"' else "\\") and index + 1 < len(command):
                masked[index + 1] = "\0"
                index += 1
            elif char == quote[-1]:
                quote = ""
        elif char == escape:
            masked[index] = "\0"
            if index + 1 < len(command):
                masked[index + 1] = "\0"
            index += 1
        elif char in "'\"":
            dollar = not powershell and char == "'" and index > 0 and masked[index - 1] == "$"
            quote = "$'" if dollar else char
            masked[index] = "\0"
        index += 1
    return "".join(masked)


__all__ = ["Word", "mask_quoted", "shell_words", "unquote"]
