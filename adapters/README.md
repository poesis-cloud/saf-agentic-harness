# Environment adapters

Each supported host environment gets one subfolder here. Today there are two:
`github-copilot/`, the GitHub Copilot agent runtime that the Copilot CLI, the Copilot app and
VS Code (Session Target: Copilot) share, and `claude-code/`, the Claude Code runtime. Both run
the shared adapter base `common/saf_host_adapter/` (classification, session tracking, the
sequencing of the harness function commands, report wording); each host folder supplies only
its event names, its decision shapes and its declarative binding. The harness
core stays host-agnostic: it never hardcodes a host's event names, tool names, or payload
keys; every host-specific detail is declared in that adapter's own files. Canonical
harness-core documentation lives in `../def/core/spec.md`; each adapter's own specification
lives in `../def/adapter/<host>/spec.md`.

An adapter answers the host with **structured JSON on stdout, exit 0** (`permissionDecision`,
`modifiedResult`, `additionalContext`); exit 2 is only the hard-failure fallback. No adapter
edits an agent's tool input: an agent's harness request is run by the hook itself and
answered.

`github-copilot/` reaches its hook entry in two ways:

- **Plugin mode:** the rendered harness plugin's hooks are shell strings that run
  `bin/saf-hook.sh` or `bin/saf-hook.ps1` through `PLUGIN_ROOT`. The shim finds Python and runs
  the stdlib-only `launcher.py`, which runs `adapter.py` on the provisioned interpreter
  (`render_plugin.py`, `make plugin`).
- **Developer install:** each rendered hook runs
  `<venv python> adapters/github-copilot/adapter.py hook --event <event> [--agent <slug>]
  --framework-dir <fw>` with an explicit interpreter and the `FRAMEWORK_*` layout in the hook's
  own `env` (`install.py`, `make install-hooks`).

`claude-code/` reaches its hook entry in plugin mode only: the rendered plugin's
`hooks/hooks.json` runs `sh "${CLAUDE_PLUGIN_ROOT}/bin/saf-hook.sh" <Event>`, and the shim runs
the stdlib-only `launcher.py`, which runs `adapter.py` on the provisioned interpreter
(`render_plugin.py`, `make plugin-claude`).

Both hosts' plugins share their plugin layer, so a fix lands once for every host:

- `common/saf_host_adapter/entry.py`, the hook entry: arguments, the end-to-end deadline, the
  adapter build, the fail-closed bootstrap. Each `adapter.py` is one `HostEntry`: its events,
  its adapter and decision shapes, its registrations and its failure rule.
- `common/saf_host_adapter/launcher.py`, the stdlib-only launcher core: the registry,
  workspace resolution, provisioning, the fail-closed scope and the firing's budget. Each
  `plugin/launcher.py` is a thin `Launcher`: its event names, answer shapes, failure rule and
  registry records (Copilot adds version routing and the Local-runtime refusal).
- `plugin_renderer.py`, the build-time plugin renderer: the runtime subset every plugin
  ships. Each `render_plugin.py` is a `HostPlugin`: its manifest and hooks file.

`binding_contract.py` is the shared, harness-core-free validation of every adapter's
`tools.yaml` and `models.yaml` against `../contracts/conf/adapters/`.

## Per-adapter layout

```text
saf-agentic-harness/
  adapters/
    binding_contract.py   # shared binding validation; nothing host-specific inside
    plugin_renderer.py    # shared plugin rendering (build time, never shipped)
    common/
      saf_host_adapter/   # the shared adapter base: core (HostProfile, Adapter), binding,
                          # payload, tracker, runner, reports, layout, paths, invocation,
                          # entry (the hook entry), launcher (the stdlib-only launcher core)
    <env>/
      adapter.py          # the adapter's hook entry: the shared entry for this host
      render_plugin.py    # the host's plugin: manifest and hooks, over plugin_renderer.py
      plugin/             # launcher.py (a thin Launcher), the shims (bin/), the plugin README
      hooks.yaml          # the host hook registration (YAML source of truth; rendered to the host's own hook config)
      tools.yaml          # host tool names, write verbs, payload keys (host-specific, never in the core)
      models.yaml         # model profile slug -> host model id binding
      contracts/          # the adapter's own seam contracts (hook-stdin / hook-stdout)
      README.md           # adapter-specific notes
```

## Adding a new host

1. Create `adapters/<new-env>/hooks.yaml`: register the host's lifecycle events, each entry
   reaching the adapter entry through an explicit interpreter.
2. Create `adapters/<new-env>/tools.yaml`: declare that host's tool names, write verbs, and
   payload keys (see `github-copilot/tools.yaml` for the shape; validated against
   `contracts/conf/adapters/tools.conf.schema.json`).
3. Implement `adapters/<new-env>/adapter.py` and a small host package: a `HostProfile` (the
   host's event names by boundary role, and its `HostDecisions` stdout shapes) over the shared
   `saf_host_adapter.core.Adapter` (see `claude-code/claude_code_adapter/` for a complete
   example, and `../def/adapter/<host>/spec.md` for each binding's design). `adapter.py` is
   one `saf_host_adapter.entry.HostEntry` over that profile. Its only dependency into the
   core is the twelve function commands.
4. For a plugin: `plugin/launcher.py`, a `saf_host_adapter.launcher.Launcher` subclass (event
   names, answer shapes, failure rule, registry records), its shims in `plugin/bin/`, and
   `render_plugin.py`, a `plugin_renderer.HostPlugin` (manifest, hooks file).
5. No change to the harness core: the new adapter folder is the only new surface.
