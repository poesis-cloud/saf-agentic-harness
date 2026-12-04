"""Render a host's harness PLUGIN into a folder — the part every host shares.

Each host's `render_plugin.py` is a `HostPlugin`: its manifest file and fields, its rendered
hooks file, and its adapter files. Everything else is the same for every host (adapter spec,
Plugin mode — The harness plugin), and the output holds no machine path:

- the manifest, with the harness `version`;
- the host's hooks file, rendered from the adapter's `hooks.yaml`;
- `VERSION`, `requirements.lock`, `launcher.py`, `bin/` (the host's shims), `README.md`;
- the runtime subset: `harness.py`, `src/`, `contracts/`, `adapters/<host>/`,
  `adapters/common/` (the shared adapter base and launcher core),
  `adapters/binding_contract.py`, `LICENSE`, `NOTICE`.

Without `--lock`, the lock is generated with
`uv pip compile --universal --generate-hashes requirements.txt` (uv must be on PATH).

This module is build-time only: it is never shipped in a plugin.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

ADAPTERS_DIR = Path(__file__).resolve().parent
REPO_ROOT = ADAPTERS_DIR.parent

# The harness plugin's manifest fields, the same for every host.
HARNESS_MANIFEST: Mapping[str, Any] = {
    "name": "poesis-saf-agentic-harness",
    "description": (
        "Deterministic governance - regulation - supervision - coordination of agentic "
        "organization: workflow orchestration; step, model, skill, instruction resolution; "
        "artifact transaction and versioning; logging; agent authorization."
    ),
    "author": {"name": "Poesis SAS", "email": "clement.cazaud@poesis.cloud"},
    "homepage": "https://docs.poesis.cloud/saf/",
    "repository": "https://github.com/poesis-cloud/saf-agentic-harness",
    "license": "Apache-2.0",
    "keywords": [
        "harness",
        "organization",
        "governance",
        "regulation",
        "supervision",
        "coordination",
        "orchestration",
        "workflow",
        "agent",
        "skill",
        "instruction",
        "artifact",
        "template",
    ],
}
RUNTIME_FILES = ("harness.py", "LICENSE", "NOTICE")
RUNTIME_TREES = ("src", "contracts")
_IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")


class RenderError(RuntimeError):
    """The plugin cannot be rendered."""


@dataclass(frozen=True)
class HostPlugin:
    """What one host's harness plugin holds beyond the shared runtime."""

    adapter_dir: Path
    manifest: Mapping[str, Any]  # every manifest field but `version`
    manifest_file: Path  # where the host reads the manifest, from the plugin root
    hooks_file: Path  # where the host reads the hooks, from the plugin root
    # The rendered hooks file, from the adapter's `hooks.yaml` registrations.
    render_hooks: Callable[[], Mapping[str, Any]]
    adapter_files: Sequence[str]
    adapter_trees: Sequence[str]

    @property
    def plugin_sources(self) -> Path:
        """`launcher.py`, `README.md` and `bin/`, shipped at the plugin root."""
        return self.adapter_dir / "plugin"


def read_version() -> str:
    return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()


def registered_hooks(adapter_dir: Path) -> Mapping[str, Mapping[str, Any]]:
    """The adapter's `hooks.yaml` registrations: event -> settings (`timeoutSec`)."""
    source = yaml.safe_load((adapter_dir / "hooks.yaml").read_text(encoding="utf-8"))
    return (source or {}).get("hooks", {})


def generate_lock(destination: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        raise RenderError("uv is not on PATH: pass --lock, or install uv to generate the lock")
    completed = subprocess.run(
        [uv, "pip", "compile", "--quiet", "--no-header", "--universal", "--generate-hashes",
         "--python-version", "3.10", str(REPO_ROOT / "requirements.txt"),
         "-o", str(destination)],
        capture_output=True, text=True,
    )
    if completed.returncode != 0:
        raise RenderError(f"uv pip compile failed: {completed.stderr.strip()}")


def render(host: HostPlugin, destination: Path, lock: Path | None = None) -> Path:
    """Render the plugin into an empty or absent `destination`; answer the manifest path."""
    if destination.exists() and any(destination.iterdir()):
        raise RenderError(f"{destination} is not empty")
    version = read_version()
    with tempfile.TemporaryDirectory(prefix=f"saf-{host.adapter_dir.name}-plugin-") as staging_name:
        staging = Path(staging_name) / "plugin"
        staging.mkdir()
        _write_json(staging / host.manifest_file, {**host.manifest, "version": version})
        _write_json(staging / host.hooks_file, host.render_hooks())
        (staging / "VERSION").write_text(version + "\n", encoding="utf-8")
        if lock is not None:
            shutil.copy2(lock, staging / "requirements.lock")
        else:
            generate_lock(staging / "requirements.lock")
        shutil.copy2(host.plugin_sources / "launcher.py", staging / "launcher.py")
        shutil.copy2(host.plugin_sources / "README.md", staging / "README.md")
        shutil.copytree(host.plugin_sources / "bin", staging / "bin", ignore=_IGNORED)
        for name in RUNTIME_FILES:
            shutil.copy2(REPO_ROOT / name, staging / name)
        for name in RUNTIME_TREES:
            shutil.copytree(REPO_ROOT / name, staging / name, ignore=_IGNORED)
        adapters = staging / "adapters"
        adapter = adapters / host.adapter_dir.name
        adapter.mkdir(parents=True)
        shutil.copy2(ADAPTERS_DIR / "binding_contract.py", adapters)
        shutil.copytree(ADAPTERS_DIR / "common", adapters / "common", ignore=_IGNORED)
        for name in host.adapter_files:
            shutil.copy2(host.adapter_dir / name, adapter / name)
        for name in host.adapter_trees:
            shutil.copytree(host.adapter_dir / name, adapter / name, ignore=_IGNORED)
        destination.mkdir(parents=True, exist_ok=True)
        for entry in staging.iterdir():
            shutil.move(str(entry), destination / entry.name)
    return destination / host.manifest_file


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(host: HostPlugin, description: str, argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="render_plugin.py", description=description)
    parser.add_argument("--dest", required=True, type=Path, help="the folder to render into")
    parser.add_argument("--lock", type=Path, help="a hash-locked requirements.lock to ship")
    arguments = parser.parse_args(argv)
    try:
        manifest = render(host, arguments.dest, arguments.lock)
    except (RenderError, OSError) as failure:
        print(f"render_plugin.py: {failure}", file=sys.stderr)
        return 1
    print(manifest)
    return 0


__all__ = [
    "HARNESS_MANIFEST",
    "HostPlugin",
    "RenderError",
    "generate_lock",
    "main",
    "read_version",
    "registered_hooks",
    "render",
]
