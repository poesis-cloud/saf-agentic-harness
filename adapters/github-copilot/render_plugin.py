#!/usr/bin/env python3
"""Render the harness PLUGIN (Agent Plugins 1.0) into a folder.

    python adapters/github-copilot/render_plugin.py --dest <folder> [--lock <requirements.lock>]

Adapter spec, Plugin mode — The harness plugin. The shared renderer
(`adapters/plugin_renderer.py`) ships the runtime; this host's plugin holds:

- `plugin.json`, the closed Agent Plugins 1.0 manifest (no component path keys);
- `com.github.copilot/hooks/hooks.json`, the global hooks as shell strings reaching the plugin
  through `PLUGIN_ROOT`, rendered from `hooks.yaml`;
- `bin/`: the shims, the registration, the stable launcher;
- `adapters/github-copilot/`: the adapter, its registrations and its contracts.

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

AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
HOOKS_FILE = Path("com.github.copilot") / "hooks" / "hooks.json"
SESSION_START = "sessionStart"
SESSION_START_TIMEOUT = 300
REGISTER_TIMEOUT = 30

__all__ = ["PLUGIN", "RenderError", "main", "render", "render_hooks"]


def shim_entry(script: str, arguments: Sequence[str], timeout: int) -> dict[str, Any]:
    """One hook entry: shell strings only (no `exec`), the plugin reached through PLUGIN_ROOT."""
    suffix = "".join(f" {argument}" for argument in arguments)
    return {
        "type": "command",
        "bash": f'sh "$PLUGIN_ROOT/bin/{script}.sh"{suffix}',
        "powershell": (
            "powershell -NoProfile -ExecutionPolicy Bypass -File "
            f'"$env:PLUGIN_ROOT\\bin\\{script}.ps1"{suffix}; exit $LASTEXITCODE'
        ),
        "timeoutSec": timeout,
    }


def render_hooks() -> dict[str, Any]:
    """The global hooks: every event of `hooks.yaml` through the shim.

    `sessionStart` has two entries, in order: the shell-only registration, then the shim
    (provisioning and the announce) with a 300 s budget.
    """
    hooks: dict[str, list[dict[str, Any]]] = {}
    for event, settings in plugin_renderer.registered_hooks(ADAPTER_DIR).items():
        if event == SESSION_START:
            hooks[event] = [
                shim_entry("register", (), REGISTER_TIMEOUT),
                shim_entry("saf-hook", (event,), SESSION_START_TIMEOUT),
            ]
        else:
            hooks[event] = [shim_entry("saf-hook", (event,), int(settings["timeoutSec"]))]
    if SESSION_START not in hooks:
        raise RenderError("hooks.yaml registers no sessionStart")
    return {"version": 1, "hooks": hooks}


PLUGIN = HostPlugin(
    adapter_dir=ADAPTER_DIR,
    manifest={"$schema": AGENT_PLUGINS_SCHEMA, **HARNESS_MANIFEST},
    manifest_file=Path("plugin.json"),
    hooks_file=HOOKS_FILE,
    render_hooks=render_hooks,
    adapter_files=(
        "adapter.py",
        "agent-hooks.yaml",
        "hooks.yaml",
        "models.yaml",
        "tools.yaml",
        "README.md",
    ),
    adapter_trees=("github_copilot_adapter", "contracts"),
)


def render(destination: Path, lock: Path | None = None) -> Path:
    """Render the plugin into an empty or absent `destination`; answer the manifest path."""
    return plugin_renderer.render(PLUGIN, destination, lock)


def main(argv: Sequence[str] | None = None) -> int:
    return plugin_renderer.main(PLUGIN, __doc__.splitlines()[0], argv)


if __name__ == "__main__":
    raise SystemExit(main())
