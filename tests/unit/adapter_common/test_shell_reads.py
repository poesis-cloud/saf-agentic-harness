"""The I9 guard's read-only exemption (issue #52): conservative, POSIX shell only."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from saf_host_adapter import shell_reads
from saf_host_adapter.shell_reads import discard_harmless_redirections, is_read_only

WS = "/tmp/saf-ws"


@pytest.fixture(autouse=True)
def trusted_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every program resolves to an executable the user cannot modify (see the dedicated
    test of that check below, POSIX only)."""
    monkeypatch.setattr(shell_reads, "_trusted", lambda program, which: True)


@pytest.mark.parametrize(
    "command",
    [
        f"ls -la {WS}/portfolio/",
        f"git -C {WS} status --short",
        f"git -C {WS} config user.email",
        "git config --get user.name",
        "git log --format='%h %ci %s' --name-only -8 -- portfolio/",
        "git show HEAD:portfolio/strategic-themes.md",
        f"cat {WS}/.saf/workspace.yaml",
        "find . -path ./.git -prune -o -type f -print | head -100",
        f"ls -la {WS}/portfolio/ 2>/dev/null; cat {WS}/portfolio/x.md",
        "cd portfolio && grep -rn owner . | sort | uniq -c",
        "sort -rn -k2 portfolio/a.md | uniq -c",
        f"git -C {WS} log --oneline -3 && git -C {WS} status --short 2>&1",
        "wc -l portfolio/*.md >/dev/null",
        "grep -n 'owner$' portfolio/a.md",
        "[ -f portfolio/a.md ] && cat portfolio/a.md",
        "git log --format='%h {%s}' -3",
        "sort --reverse portfolio/a.md",
        # Replay of the test plan: a subagent's first look at the workspace.
        "git log --oneline -5 && git ls-files && cat .saf/workspace.yaml 2>/dev/null",
    ],
)
def test_a_command_that_only_reads_is_read_only(command: str) -> None:
    assert is_read_only(command)


@pytest.mark.parametrize(
    "command",
    [
        "echo test > portfolio/notes.md",
        "echo test >> portfolio/notes.md",
        "cat a.md | tee portfolio/b.md",
        "python3 -c \"open('portfolio/notes.md','w').write('x')\"",
        "cd portfolio && cp strategic-themes.md copy.md",
        "sed -i s/a/b/ portfolio/x.md",
        "find portfolio -name '*.md' -delete",
        "find portfolio -exec rm {} ;",
        "sort -o portfolio/x.md portfolio/x.md",
        "git config user.email someone@example.com",
        "git commit -am x",
        "git checkout -- portfolio/x.md",
        "git diff --output=portfolio/x.patch",
        "cat $(echo portfolio/x.md)",
        "cat `echo portfolio/x.md`",
        "cat <<EOF > portfolio/x.md\nx\nEOF",
        "ls portfolio &",
        "(cd portfolio; rm x.md)",
        "ls portfolio >& out.txt",
        "cat 'unbalanced",
        "xargs rm < list.txt",
        "env rm portfolio/x.md",
        # Copilot review of #53: a comment must not hide the next line.
        "cat portfolio/a.md # read\nprintf changed > portfolio/b.md",
        # Which executable runs must be established: no path, no leading assignment.
        "/tmp/cat portfolio/a.md",
        "./cat portfolio/a.md",
        "PATH=/tmp cat portfolio/a.md",
        "LC_ALL=C sort portfolio/a.md",
        # Writing operands and clustered options.
        "uniq portfolio/a.md portfolio/b.md",
        "sort -oportfolio/b.md portfolio/a.md",
        "sort -uo portfolio/b.md portfolio/a.md",
        "sort --compress-program=./writer portfolio/a.md",
        "tree -o portfolio/tree.txt",
        "file -C -m portfolio/magic",
        # Git configuration and helpers that run a program.
        "git -c diff.external=./writer diff --ext-diff -- portfolio/a.md",
        "git --config-env=diff.external=WRITER diff -- portfolio/a.md",
        "git diff --ext-diff -- portfolio/a.md",
        "git log -p --textconv -- portfolio/a.md",
        "git --git-dir=elsewhere log",
        "git -C portfolio checkout -- a.md",
        # Second Copilot review of #53: an expansion builds a word the check never sees...
        "find portfolio -{delete,print}",
        "find portfolio ${X:-'-delete'}",
        "find portfolio $'\\x2ddelete'",
        'cat "$HOME/portfolio/a.md"',
        "find *",
        "cat ''* portfolio/a.md",
        # ... and getopt_long or Git take an abbreviated long option.
        "sort --out=portfolio/b.md portfolio/a.md",
        "sort --comp=./writer portfolio/a.md",
        "file --comp -m portfolio/magic",
        "git diff --ext -- portfolio/a.md",
        "git log -p --out=portfolio/x.patch",
    ],
)
def test_a_command_that_might_write_is_not_read_only(command: str) -> None:
    assert not is_read_only(command)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_an_executable_the_user_can_modify_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot review of #53: a `cat` planted in a folder the user can write (earlier on the
    `PATH`) runs whatever it holds, so it never earns the exemption."""
    monkeypatch.undo()
    planted = tmp_path / "cat"
    planted.write_text("#!/bin/sh\n", encoding="utf-8")
    planted.chmod(0o755)

    assert not is_read_only("cat portfolio/a.md", which=lambda program: str(planted))
    assert is_read_only("cat portfolio/a.md", which=lambda program: "/bin/cat") is (
        not os.access(os.path.realpath("/bin/cat"), os.W_OK)
    )
    assert not is_read_only("cat portfolio/a.md", which=lambda program: None)


@pytest.mark.parametrize(
    "redirection",
    ["2>&1", ">&2", "2>& 1", "2>&-", "12>&1", "2>/dev/null", "2> /dev/null", ">/dev/null",
     ">>/dev/null", "&>/dev/null", "&>>/dev/null"],
)
def test_a_harmless_redirection_is_discarded(redirection: str) -> None:
    """Discarded or merged output names no file: the I9 guard and `is_read_only` share it."""
    command = f"npm test -- --watch=false {redirection} | tail -15"
    assert discard_harmless_redirections(command).split() == [
        "npm", "test", "--", "--watch=false", "|", "tail", "-15"]


@pytest.mark.parametrize(
    "redirection",
    ["2>notes.md", "> notes.md", ">>notes.md", "&>notes.md", "2>/dev/nullx",
     "2>/dev/null/../../notes.md"],
)
def test_a_redirection_to_a_file_is_kept(redirection: str) -> None:
    """A redirection that writes a file stays, `/dev/null` only as a whole word."""
    command = f"npm test {redirection}"
    assert discard_harmless_redirections(command).split() == command.split()


def test_a_descriptor_number_is_only_a_whole_word() -> None:
    """In `report2>/dev/null` the `2` is the file's: only `>/dev/null` is discarded."""
    assert discard_harmless_redirections("rm report2>/dev/null").split() == ["rm", "report2"]
    assert discard_harmless_redirections("ls out1>&2").split() == ["ls", "out1"]


def test_powershell_keeps_dev_null_as_the_file_it_is() -> None:
    """PowerShell writes `>/dev/null` to `\\dev\\null` on the current drive; it merges
    descriptors like a POSIX shell."""
    command = "Write-Output x >/dev/null 2>&1"
    assert discard_harmless_redirections(command, powershell=True).split() == [
        "Write-Output", "x", ">/dev/null"]
    assert not is_read_only("ls x >/dev/null", powershell=True)


@pytest.mark.parametrize(
    "command",
    ["rm 'report>&1;backup'", 'rm "a 2>/dev/null"', "echo a\\>/dev/null", "rm $'x>&2'"],
)
def test_quoted_or_escaped_text_is_never_discarded(command: str) -> None:
    """Second review of #71: `rm 'report>&1;backup'` names one file; dropping `>&1` from
    inside the quotes made the guard check two names that do not exist."""
    assert discard_harmless_redirections(command) == command


def test_a_target_ends_at_the_next_redirection() -> None:
    """`2>&1>/dev/null` merges stderr into the terminal and discards stdout: no file."""
    assert discard_harmless_redirections("echo ok 2>&1>/dev/null").split() == ["echo", "ok"]
    assert is_read_only("ls portfolio 2>&1>/dev/null")
    assert discard_harmless_redirections("ls 2>&1x").split() == ["ls", "2>&1x"]
