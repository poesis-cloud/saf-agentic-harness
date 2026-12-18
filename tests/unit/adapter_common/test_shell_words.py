"""The words the I9 guard checks: a quote state must never leak past what the shell reads."""

from __future__ import annotations

import pytest

from saf_host_adapter.shell_words import Word, mask_quoted, shell_words, unquote


def _texts(command: str, powershell: bool = False) -> list[str | None]:
    return [None if word is None else word.text for word in shell_words(command, powershell)]


def _redirections(command: str, powershell: bool = False) -> list[str]:
    return [word.text for word in shell_words(command, powershell) if word and word.redirection]


def test_attached_operators_are_cut_and_a_descriptor_is_a_whole_word() -> None:
    assert shell_words("echo ok>a.md report2>b 2>c &>d x&>e >>f 2>>g") == [
        Word("echo", False), Word("ok", False), Word(">a.md", True), Word("report2", False),
        Word(">b", True), Word("2>c", True), Word("&>d", True), Word("x", False),
        Word("&>e", True), Word(">>f", True), Word("2>>g", True),
    ]
    assert _redirections("echo ok 2>&1>/dev/null") == ["2>&1", ">/dev/null"]


@pytest.mark.parametrize(
    "command",
    ["git log --format='%h>%s' -3", 'echo "a>b"', "echo a\\>b", "echo $'a\\'>b'"],
)
def test_a_quoted_or_escaped_angle_bracket_is_text(command: str) -> None:
    assert _redirections(command) == []


@pytest.mark.parametrize(
    "command",
    [
        "echo ok # don't redirect here\necho changed >new.md",
        "echo ok;# don't\necho changed >new.md",
        "echo $'it\\'s' >new.md",
        "cat <<'EOF' >/tmp/x\ndon't\nEOF\necho changed >new.md",
        "cat <<-\"EOF\"\n\tdon't\n\tEOF\necho changed >new.md",
        "git commit -F- <<'EOF' && echo changed >new.md\nDon't stop\nEOF",
        "git commit -m \"$(cat <<'EOF'\nDon't stop\nEOF\n)\" && echo changed >new.md",
    ],
)
def test_no_quote_leaks_past_a_comment_an_ansi_quote_or_a_here_document(command: str) -> None:
    """Live review of #71: the apostrophe of `don't` in a comment made the next line's
    redirection look quoted, so it was never checked."""
    assert _redirections(command)[-1] == ">new.md"


def test_a_comment_holds_no_redirection_and_hash_inside_a_word_is_text() -> None:
    assert _texts("echo ok # x > y.md") == ["echo", "ok"]
    assert _redirections("echo a#b>c.md") == [">c.md"]


def test_a_line_break_outside_quotes_ends_the_command() -> None:
    assert _texts("echo a\necho b") == ["echo", "a", None, "echo", "b"]
    assert _texts("echo 'a\nb'") == ["echo", "'a\nb'"]
    assert _texts("echo a \\\n  b") == ["echo", "a", "b"]
    assert _texts("rm re\\\nport") == ["rm", "re\\\nport"]  # bash joins the two halves
    assert unquote("re\\\nport") == "report"


def test_a_here_document_body_holds_words_but_only_its_substitutions_redirect() -> None:
    """A body may be a script (`python3 - <<'EOF'`): its words are still checked for the
    names they hold, never as redirections. An unquoted body's substitutions run."""
    assert _texts("cat <<'EOF'\n> quoted 'lines\nEOF") == [
        "cat", "<<'EOF'", None, ">", "quoted", "'lines", None, None]
    assert _redirections("cat <<'EOF'\n> quoted > lines\nEOF") == []
    assert _redirections("cat <<EOF\n$(echo hi >new.md) don't\nEOF") == [">new.md"]
    assert _redirections("cat <<<'here' >s.md") == [">s.md"]


def test_a_command_substitution_inside_double_quotes_is_read_as_commands() -> None:
    assert _texts('echo "a $(echo "b" >new.md) c"') == [
        "echo", '"a $(echo', '"b"', ">new.md", ' c"']
    assert _texts('cat "$(pwd)/workspace/x"') == ["cat", '"$(pwd', '/workspace/x"']
    assert _redirections("echo \"`date >new.md`\"") == [">new.md"]


def test_a_process_substitution_is_no_redirection() -> None:
    assert _texts("echo ok > >(cat)") == ["echo", "ok", ">", ">(cat"]
    assert _redirections("echo ok 2>(cat)") == []


def test_a_parameter_expansion_is_one_word_up_to_its_brace() -> None:
    """Seventh review of #71: in `${UNSET:- #}` the `#` is the expansion's text, so the
    `rm report` after it is no comment. Bash reads the quotes, nested expansions and
    substitutions inside; `${x:->new.md}` writes nothing."""
    assert _texts("echo ${UNSET:- #}; rm report>/dev/null") == [
        "echo", "${UNSET:- #}", ";", "rm", "report", ">/dev/null"]
    assert _texts("echo ${x:-'}'} #; rm report") == ["echo", "${x:-'}'}"]
    assert _texts("echo ${x:-${y:-a b}}} ok") == ["echo", "${x:-${y:-a b}}}", "ok"]
    assert _redirections("echo ${x:->new.md}") == []
    assert _redirections("echo ${x:-$(echo ok >new.md)}") == [">new.md"]
    assert _texts("echo ${x:-$'\\''} #") == ["echo", "${x:-$'\\''}"]
    assert _texts("Write-Output ${a #b} ok", powershell=True) == [
        "Write-Output", "${a #b}", "ok"]


@pytest.mark.parametrize(
    "command",
    [
        "(rm report)2>/dev/null",
        "echo $(rm report)2>/dev/null",
        "echo `rm report`2>/dev/null",
        "$( (rm report)2>/dev/null )",
    ],
)
def test_a_closing_paren_ends_the_word_before_it(command: str) -> None:
    """Sixth review of #71: `(rm report)2>/dev/null` deletes `report`, and the `)` of the
    subshell is an operator, so the `2` opens a redirection of its own. Read as one word,
    `report)2` named no file, and the `>/dev/null` left was discarded."""
    words = [word for word in shell_words(command, False) if word]
    assert Word("report", False) in words
    assert Word("2>/dev/null", True) in words


@pytest.mark.parametrize(
    "command",
    [
        "Write-Output ok # don't\nWrite-Output x >new.md",
        "<# don't #> Write-Output x >new.md",
        "Write-Output a<# don't #> >new.md",
        "$t = @'\ndon't\n'@\nWrite-Output x >new.md",
        '$t = @"\ndon"t\n"@\nWrite-Output x >new.md',
        "Write-Output 'it''s' >new.md",
        'Write-Output "a`"b" >new.md',
    ],
)
def test_powershell_comments_here_strings_and_escapes_leak_no_quote(command: str) -> None:
    assert _redirections(command, powershell=True)[-1] == ">new.md"


def test_powershell_has_no_process_substitution_and_a_backslash_is_text() -> None:
    assert _redirections("Write-Output x >(Get-Item y)", powershell=True) == [">(Get-Item"]
    assert _redirections("Write-Output a\\>b", powershell=True) == [">b"]


def test_the_mask_hides_what_is_quoted_or_escaped_and_keeps_the_length() -> None:
    command = "rm 'report>&1;backup' x\\>y $'a\\'b' \"c\\\"d\" e"
    masked = mask_quoted(command)
    assert len(masked) == len(command)
    assert masked.replace("\0", "") == "rm  xy $  e"
    masked = mask_quoted("Write-Output 'it''s' a`>b", powershell=True)
    assert masked.replace("\0", "") == "Write-Output  ab"


def test_a_control_operator_is_a_word_of_its_own() -> None:
    """Third review of #71: `rm report;echo>/dev/null` read `report;echo` as the operand,
    so an existing `report` went unseen."""
    assert _texts("rm report;echo>/dev/null") == ["rm", "report", ";", "echo", ">/dev/null"]
    assert _texts("a&&b||c|d&e|&f;;g") == [
        "a", "&&", "b", "||", "c", "|", "d", "&", "e", "|&", "f", ";;", "g"]
    assert _texts("x&>y 2>&1;z >|w") == ["x", "&>y", "2>&1", ";", "z", ">|w"]


@pytest.mark.parametrize(
    "command", ["echo $((2 > 1))", "(( 2 > 1 ))", "for ((i=0; i>3; i++)); do :; done"]
)
def test_arithmetic_holds_no_redirection(command: str) -> None:
    assert _redirections(command) == []


@pytest.mark.parametrize(
    "command",
    [
        "echo $((1 << 2))\necho ok > new.md",
        "((echo hi) > new.md)",
        'echo "$((echo hi) > new.md)"',
        "echo $(( $(echo 1 > new.md) + 1 ))",
    ],
)
def test_arithmetic_is_only_what_bash_reads_as_arithmetic(command: str) -> None:
    """`<<` in `$((1 << 2))` opens no here-document, and `((echo hi) > x)` is two subshells,
    as bash reads them; a substitution inside arithmetic still runs."""
    assert _redirections(command)[-1] in (">", ">new.md")
    assert "new.md" in [word.text.strip(")") for word in shell_words(command) if word]


@pytest.mark.parametrize(
    "delimiter, closing",
    [('"E\'OF"', "E'OF"), ("$'EOF'", "EOF"), ("\\EOF", "EOF"), ('E"O"F', "EOF"), ("'E\"F'", 'E"F')],
)
def test_a_here_document_delimiter_is_read_after_quote_removal(delimiter: str, closing: str) -> None:
    command = f"cat <<{delimiter}\nbody\n{closing}\necho changed >new.md"
    assert _redirections(command) == [">new.md"]


def test_powershell_separators_are_words_and_its_arithmetic_is_no_bash_arithmetic() -> None:
    assert _texts("Remove-Item report;Write-Output x", powershell=True) == [
        "Remove-Item", "report", ";", "Write-Output", "x"]
    assert _redirections("Write-Output $((1) > 2)", powershell=True) == [">"]


@pytest.mark.parametrize(
    "word, removed",
    [('"1>"', "1>"), ("'a b'", "a b"), ("quarterly\\ report", "quarterly report"),
     ("$'it\\'s'", "it's"), ('"a\\"b"', 'a"b'), ('"a\\b"', "a\\b"), ("E'O'F", "EOF")],
)
def test_quote_removal_is_the_shells(word: str, removed: str) -> None:
    """Fourth review of #71: `>&"1>"` writes the file `1>`; trimming quote and operator
    characters made it `1`, a descriptor."""
    assert unquote(word) == removed


def test_powershell_quote_removal() -> None:
    assert unquote("'it''s'", powershell=True) == "it's"
    assert unquote('"a`"b"', powershell=True) == 'a"b'
    assert unquote('"say ""hi"""', powershell=True) == 'say "hi"'
    assert unquote("a\\b", powershell=True) == "a\\b"
