#!/usr/bin/env python3
"""Render the harness PLUGIN for Claude Code into a folder.

    python adapters/claude-code/render_plugin.py --dest <folder> [--lock <requirements.lock>]

Adapter spec (claude-code), Plugin mode — The harness plugin. The shared renderer
(`adapters/plugin_renderer.py`) ships the runtime; this host's plugin holds:

- `.claude-plugin/plugin.json`, the Claude Code plugin manifest;
- `hooks/hooks.json`, the global hooks as shell strings reaching the plugin through
  `${CLAUDE_PLUGIN_ROOT}`, rendered from `hooks.yaml`;
- `bin/saf-hook.sh`, the shim;
- `adapters/claude-code/`: the adapter, its registration and its contracts.

Without `--lock`, the lock is generated with
`uv pip compile --universal --generate-hashes requirements.txt` (uv must be on PATH).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Sequence

ADAPTER_DIR = Path(__file__).resolve().parent
if str(ADAPTER_DIR.parent) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR.parent))

import plugin_renderer  # noqa: E402
from plugin_renderer import HARNESS_MANIFEST, HostPlugin, RenderError  # noqa: E402

MANIFEST_FILE = Path(".claude-plugin") / "plugin.json"
HOOKS_FILE = Path("hooks") / "hooks.json"
SESSION_START = "SessionStart"
# Tool events take a matcher; `*` matches every tool (the adapter classifies them itself).
TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})

__all__ = ["PLUGIN", "RenderError", "TOOL_EVENTS", "main", "render", "render_hooks"]


def shim_entry(event: str, timeout: int) -> dict[str, Any]:
    """One hook entry: the shim, reached through `${CLAUDE_PLUGIN_ROOT}` (quoted: a plugin
    cache path may hold spaces)."""
    return {
        "type": "command",
        "command": f'sh "${{CLAUDE_PLUGIN_ROOT}}/bin/saf-hook.sh" {event}',
        "timeout": timeout,
    }


def render_hooks() -> dict[str, Any]:
    """Every event of `hooks.yaml` through the shim, with its registered timeout."""
    hooks: dict[str, list[dict[str, Any]]] = {}
    for event, settings in plugin_renderer.registered_hooks(ADAPTER_DIR).items():
        group: dict[str, Any] = {"hooks": [shim_entry(event, int(settings["timeoutSec"]))]}
        if event in TOOL_EVENTS:
            group = {"matcher": "*", **group}
        hooks[event] = [group]
    if SESSION_START not in hooks:
        raise RenderError("hooks.yaml registers no SessionStart")
    return {"hooks": hooks}


PLUGIN = HostPlugin(
    adapter_dir=ADAPTER_DIR,
    manifest=HARNESS_MANIFEST,
    manifest_file=MANIFEST_FILE,
    hooks_file=HOOKS_FILE,
    render_hooks=render_hooks,
    adapter_files=("adapter.py", "hooks.yaml", "models.yaml", "tools.yaml", "README.md"),
    adapter_trees=("claude_code_adapter", "contracts"),
)


def render(destination: Path, lock: Path | None = None) -> Path:
    """Render the plugin into an empty or absent `destination`; answer the manifest path."""
    return plugin_renderer.render(PLUGIN, destination, lock)


def main(argv: Sequence[str] | None = None) -> int:
    return plugin_renderer.main(PLUGIN, __doc__.splitlines()[0], argv)


if __name__ == "__main__":
    raise SystemExit(main())
