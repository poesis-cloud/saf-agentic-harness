"""The I9 guard's read-only exemption (issue #52): conservative, POSIX shell only."""

from __future__ import annotations

import pytest

from saf_host_adapter.shell_reads import is_read_only

WS = "/tmp/saf-ws"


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
        "LC_ALL=C sort portfolio/a.md",
        f"git -C {WS} log --oneline -3 && git -C {WS} status --short 2>&1",
        "wc -l portfolio/*.md >/dev/null",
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
    ],
)
def test_a_command_that_might_write_is_not_read_only(command: str) -> None:
    assert not is_read_only(command)
