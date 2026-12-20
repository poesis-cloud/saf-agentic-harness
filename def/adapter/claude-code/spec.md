# Adapter — `claude-code`

The host binding for the **Claude Code** agent runtime: the `claude` CLI and the surfaces that
run it.

This document is the adapter's canonical specification. It binds the runtime's **hooks** to
the boundaries of [`../../core/spec.md`](../../core/spec.md) (Boundary Normalization). H0–H7
name those boundaries as bound in [Hook → boundary binding](#hook--boundary-binding). The
harness function contracts are the core's and are not restated here.

**Shared adapter base.** The gating logic — classification through `tools.yaml`, session
tracking, sequencing the function commands, rendering reports into decisions — is the shared
base [`adapters/common/saf_host_adapter`](../../../adapters/common/saf_host_adapter), which the
[`github-copilot`](../github-copilot/spec.md) adapter runs too. Its behavior is specified there
(sections *Adapter architecture*, *Session identity*, *The hooks*); this document states only
what Claude Code binds differently. Where it says nothing, the Copilot specification applies
as written, with this runtime's event and field names.

## Sources

| Host fact | Source |
| --- | --- |
| Hook events, input/output fields, settings and plugin formats | [Claude Code hooks reference](https://code.claude.com/docs/en/hooks), [plugins reference](https://code.claude.com/docs/en/plugins-reference) |
| **Actual** payload shapes, tool names, subagent identity, decision effects (authoritative where they differ from the docs) | Payloads captured on Claude Code **2.1.323** (Linux, `claude -p`, plugins loaded with `--plugin-dir`): [`tests/functional/adapter_claude_code/fixtures/claude-code-linux-2.1.323.jsonl`](../../../tests/functional/adapter_claude_code/fixtures/claude-code-linux-2.1.323.jsonl) |

## Host facts the design rests on

1. **Config.** A plugin's hooks are `hooks/hooks.json`:
   `{"hooks": {"<Event>": [{"matcher"?: "<tool pattern>", "hooks": [{"type": "command",
   "command": "...", "timeout": <seconds>}]}]}}`. A command runs through the shell, with the
   session's folder as its working directory and the plugin's root in `CLAUDE_PLUGIN_ROOT`, its
   persistent data folder in `CLAUDE_PLUGIN_DATA`.
2. **Every payload is snake_case** and carries `session_id` (the conversation), `cwd`,
   `transcript_path` and `hook_event_name`. Tool events carry `tool_name`, `tool_input` (an
   object) and `tool_use_id`, the same on a call's pre- and post-tool events; `PostToolUse`
   adds `tool_response`.
3. **Subagents.** Every event fired inside a subagent carries the conversation's `session_id`
   **and** that subagent's own `agent_id` and `agent_type`. `SubagentStart`/`SubagentStop` carry
   the subagent's `agent_id`/`agent_type` but **no dispatcher id**, also for a subagent a
   subagent dispatched (nested dispatch works). Observed order at a step's return:
   `SubagentStop`, then the dispatcher's `PostToolUse` of the dispatch, whose `tool_response`
   names the returned `agentId`.
4. **The selected agent is observed.** The main thread's events carry the conversation's
   selected agent as `agent_type` (`claude --agent <name>`, or the `agent` setting),
   `UserPromptSubmit` included. Plugin agents are namespaced `<plugin>:<agent>`, in `agent_type`
   and in the dispatch's `subagent_type`. Hooks declared in a plugin agent's frontmatter did
   **not** fire (2.1.323), for the main agent or a subagent.
5. **Output.** Stdout is ONE JSON object (exit 0). Event-specific fields sit in
   `hookSpecificOutput`, with `hookEventName` naming the event. `PreToolUse` decides through
   `permissionDecision` and `permissionDecisionReason`; the reason reaches the model verbatim
   (observed). `SessionStart`, `UserPromptSubmit`, `SubagentStart` and `PostToolUse` take
   `additionalContext`, which reaches the model (observed). A `PostToolUse`
   `decision: "block"` shows its `reason` to the model next to the result; a built-in tool's
   result cannot be replaced. `systemMessage` is shown to the user.
6. **Context size.** An `additionalContext` over ~10,000 characters is stored in a file, and the
   model receives only a preview and the file's path (observed, 48 KB).
7. **Failure semantics.** Only **exit 2** blocks (`PreToolUse`: the call is denied with stderr
   as the reason). Exit 1, a crash and a **timeout** are non-blocking errors: the call
   proceeds — they **fail open** (observed). Exit 2 at `Stop`/`SubagentStop` makes the agent
   continue, and at `UserPromptSubmit` erases the prompt. Any other plugin's or user's
   `Stop`/`SubagentStop` hook can therefore **veto a stop**: the agent keeps working after its
   stop event fired. Hooks run in parallel, so no hook knows at the stop whether it stands.
8. **Tools.** Files: `Read`, `Write` (`file_path`, `content`; creates missing folders, overwrites
   an existing file), `Edit` (`file_path`, `old_string`, `new_string`), `NotebookEdit`
   (`notebook_path`). Shell: `Bash` (`command`, `description`), on every OS. Search: `Grep`,
   `Glob`. Dispatch: `Agent` (`subagent_type`, `description`, `prompt`, optional `model`,
   `run_in_background`). Also `Skill`, `AskUserQuestion` and MCP tools.
9. **Dispatch mode.** A dispatch without `run_in_background` runs in the background
   (`tool_response.status: "async_launched"`, observed on 2.1.323 and 2.1.331); with
   `run_in_background: false` it runs synchronously. A value Claude Code cannot read as a
   boolean is dropped before the hook: an interactive session's model sent the string
   `"false"`, the hook saw no argument, and the agent ran in the background. With
   `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` (environment or settings `env`), every subagent
   runs in the foreground, and the hook sees the variable.
10. **Models.** The `Agent` tool's `model` accepts only the aliases `sonnet`, `opus`, `haiku`,
    `fable` (observed: anything else is a validation error); each alias runs the account's
    current model of that family.

## Hook → boundary binding

| Runtime event | Boundary | Harness function(s) | Decision on stdout |
| --- | --- | --- | --- |
| `SessionStart` | — (announce) | none | `additionalContext`: framework root, workspace, the harness command lines. Stateless. |
| `UserPromptSubmit` (main thread, `agent_type` set) | **H0** session-started + context | `start-session` (turn), `resolve-workflow-instructions`, `resolve-workflow-skills` | `additionalContext` = hint + workflow context |
| `SubagentStart` | **H1** step-started | `start-session` (step, parent = the correlated dispatcher), `resolve-step-instructions`, `resolve-step-skills` | `additionalContext` = hint + step context |
| `PreToolUse` · `Agent` | **H2** step-starting | `check-step-preconditions` | deny on fail; deny unless `run_in_background: false`; deny a framework agent that is not the resolved step's actor, and a second dispatch of one resolution |
| `PreToolUse` · `Write`/`Edit`/`MultiEdit`/`NotebookEdit` | **H3** write-starting | `check-step-authorization` per target | deny unless the target is allowed |
| `PreToolUse` · `Bash` naming `harness.py` | **H4** agent harness request (hook-executed) | `resolve-step` / `resolve-step-model` | deny whose reason is `SAFe agentic harness RESULT (<fn>): …` + the report |
| `PreToolUse` · other `Bash` | I9 shell guard | none | deny when the command names the workspace or `logs/`, unless it provably only reads |
| `PostToolUse` · write tool | **H5** write-ended | `check-step-artifact` | `decision: block` + reason + retry directive on revert or error |
| `PostToolUse` / `PostToolUseFailure` · `Agent` | **H6** step-ended | `check-step-postconditions` (dispatcher's session) | `additionalContext` on fail |
| `PostToolUse` · any (first one only, if H0 context never landed) | H0 fallback | `resolve-*-instructions/skills` | `additionalContext` with load directives |
| `SubagentStop` | **H7** worker stopped (marked; ended at its dispatch's return) | none | none |
| `Stop` | **H7** turn stopped (marked; ended at the next prompt) | none | none |
| `PostToolUse` / `PostToolUseFailure` · `Agent`, naming the returned subagent | **H7** worker session ended, then H6 | `end-session` (step) | as H6 |
| `UserPromptSubmit` after a stopped turn | **H7** turn session ended, then H0 | `end-session` (the turn) | as H0 |
| `SessionEnd` | **H7** closure | `end-session` for the conversation and every descendant | none |

The adapter never edits an agent's command (no `updatedInput`) and never emits `allow`.

## Session identity

- **Host session id.** `tools.yaml` reads `agent_id` first, then `session_id`
  (`hostSessionKeys`): inside a subagent the host session is the subagent; on the main thread
  it is the conversation. The conversation itself is `hostRootSessionKeys: [session_id]`.
- **Turn session (H0):** `<session_id>-t<prompt_id>`, opened at `UserPromptSubmit` for the agent
  the payload names (`hostTurnAgentKeys: [agent_type]`, namespace stripped). No agent-scoped
  hook is needed (host fact 4): a conversation with no selected agent, or whose agent is not a
  framework agent (`start-session` answers `not-applicable`), stays ungoverned. The turn is
  recorded unregistered before anything can fail: the entry holds it at a main-thread
  `UserPromptSubmit` naming an agent, before its configuration and binding load, and H0
  writes it again before `start-session` runs. A prompt hook that fails or is cut short (exit
  1 or a timeout, which the host does not block on) leaves the orchestrator fail closed until
  its next prompt, never ungoverned.
- **Stops are not ends (host fact 7).** A stop only marks the session *stopped*
  (`defer_stop_closure`); the session stays governed, so an agent whose stop another hook vetoed
  keeps working under the harness. It ends when its end is certain: a worker at its dispatch's
  return (the returned `agentId`, or, for a return that names none such as a failed dispatch,
  the subagent that claimed that dispatch at its start), right before H6 evaluates the step, so
  the worker session has ended at step-ended (core function 10). A claim attributes a call only
  when it was the one pending dispatch of its agent: subagents of concurrent dispatches of one
  agent may start in any order, so none of those calls is attributed. A return that cannot be
  attributed either way evaluates nothing (the step stays in flight) and tells the agent why. A
  turn ends at the conversation's next prompt, which then opens a new turn; every session at
  `SessionEnd`.
- **A framework agent selected on its own is governed (deliberate difference from Copilot).**
  `start-session` admits any agent of the framework's access control list as a root session,
  not only workflow orchestrators. On Copilot only orchestrators carry the H0 hooks, so a
  specialist selected there is ungoverned and writes freely. Here the same specialist opens a
  governed turn: it can read and converse, and every write to the workspace is denied, since
  no step instance is in flight (core function 8). Workspace writes stay the steps' alone. The
  adapter does not filter H0 by the framework's orchestrators: it would have to read the
  framework's configuration, which an adapter never does.
- **Worker session (H1):** the subagent's `agent_id`.
- **Dispatcher correlation (H1).** `SubagentStart` names no dispatcher (host fact 3), so the
  shared core runs with `correlate_dispatches`: every dispatch a `PreToolUse` lets through is
  recorded as *pending* under the conversation (dispatcher host id, `subagent_type`,
  `tool_use_id`). A pending dispatch is dropped at that dispatch's post-tool event (whatever the
  dispatching session is, governed or not), at the end of the conversation's turn (`Stop`), and
  when it is older than 5 minutes (a subagent starts within seconds of its dispatch: an older
  one was never started). A `SubagentStart` claims the oldest pending dispatch of its
  `agent_type`:
  - none, in a conversation without a turn record → the conversation is ungoverned, and so is
    the subagent (see *Ungoverned sessions in a SAF workspace*);
  - none, in a governed conversation → the subagent cannot be attributed: its dispatch expired
    (for example a call held more than 5 minutes for the user's approval), or was never seen.
    It is **unattributed**: gated as unregistered (fail closed: its writes and dispatches are
    denied), never ungoverned. The same holds for a subagent whose `SubagentStart` hook failed
    or timed out (the host does not block on it): H1 records an outcome for every subagent it
    attributes (`workers/`), writing a governed subagent's record before anything else can
    fail, and a subagent of a governed conversation without a record is unattributed at its
    `PreToolUse` unless H1 recorded it ungoverned (not applicable, or dispatched by an
    ungoverned agent);
  - a dispatch of an ungoverned agent → the subagent is ungoverned too, and recorded so;
  - pending dispatches of that agent from **several** dispatchers → the subagent cannot be
    attributed: it is recorded **unregistered** under the conversation (fail closed: its writes
    and dispatches are denied);
  - otherwise the claimed dispatcher is the parent, and is remembered for that subagent's
    `SubagentStop` (which names no dispatcher either), where it arms H6's ignored-return marker.

  An ambiguous start claims no pending dispatch, so the dispatches that made it ambiguous stay
  pending until their own returns (or the 5-minute expiry). Meanwhile every new start of the
  same agent is ambiguous too and refused. This is fail closed: no step is evaluated early (a
  dispatch still pending at its return, whose result names no subagent, evaluates nothing),
  and the orchestrator re-resolves once the concurrent dispatches have returned. A start may
  claim the entry of an older dispatch of the same agent that never starts; the later
  dispatch's entry then stays pending until its return, which names its subagent and is
  decided by that identity (H6), not taken for a dispatch that never started.
- **Records** live in the adapter's state folder: `SAF_HARNESS_STATE_DIR`, else
  `$CLAUDE_PLUGIN_DATA/state` in plugin mode, else
  `$XDG_STATE_HOME/saf-agentic-harness/claude-code` (`%LOCALAPPDATA%` on Windows). Stamping and
  unregistered sessions behave as on Copilot.
- **Ungoverned sessions in a SAF workspace (deliberate difference from Copilot).** A session the
  harness holds no record for (no agent selected, a non-framework agent, a subagent an
  ungoverned agent dispatched or H1 found not applicable) runs no harness function, and may
  read the workspace and write elsewhere. It may not write the workspace: a write tool
  targeting it (by its path, or through a symbolic link resolved on disk), or a shell command
  that does not provably only read and either runs in the workspace (where a bare name such as
  `> new.md` lands in it) or names it, is denied with the remedy (select an orchestrator
  agent). Workspace writes stay the steps' alone. Such a session's write in an attached code
  repository is not denied: function 8 never decides it (core spec, function 8, invariant 9:
  a known limit of this version).

## Binding specifics

- **H2.** `syncDispatchFlagKeys: [run_in_background]`: a governed dispatch is denied unless the
  argument is present and `false` (host fact 9), and the denial names what arrived. A missing
  argument passes only when the session sets `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` (in its
  environment or a settings `env` entry, which the hook inherits): every subagent then runs in
  the foreground.
- **H3.** `Write` is an **upsert tool** (`upsertTools`): its action is `update` when the target
  exists and `create` otherwise, per target, at the pre-tool boundary. The sample precedes the
  artifact-lock claim of `check-step-authorization`, so another step instance may promote
  (create or delete) the target in between: once the authorization holds the lock, the action
  is sampled again, and a changed action is authorized too (both must allow). The
  missing-folder adaptation of the shared core is harmless here (`Write` creates folders
  itself).
- **Writes into an attached code repository.** The adapter passes a target outside the
  workspace as its absolute path, joined to `cwd` and never normalized (a `..` after a
  symbolic link is the file system's), and `check-step-authorization` decides (core spec,
  function 8, invariant 9). Claude Code itself writes outside the session's folder only in a folder the
  session was given (`--add-dir`, or `permissions.additionalDirectories` in the workspace's
  `.claude/settings.json`): the harness neither grants nor checks that permission. H5 sends
  such a target to `check-step-artifact` with the others; the harness leaves it out of the
  set (function 9, invariant 6).
- **H2 holds the dispatch to the resolved step.** The adapter keeps the step `resolve-step`
  last answered the session (H4): its actor, and a resolution id. While a step is in flight,
  a framework agent (`<plugin>:<agent>`) dispatched must be that actor, and one dispatch of a
  resolution runs at a time (an exclusive claim, so two concurrent firings cannot both pass;
  the dispatch's return, whatever its outcome, gives the claim back, since a step it left in
  flight gets no new resolution). A new step resolution moves the hold; `no-next-step` lifts
  it, and an error answer (`step-in-flight` included) leaves it. A built-in helper (no
  plugin namespace) is not a step dispatch and is not held. H1 still refuses any extra worker
  (fail closed); H2 spares the run that worker.
- **I9 read-only commands.** The shell guard lets through a command that provably only reads,
  even when it names a governed path: it parses (`#` taken literally, so a comment cannot hide
  a line), holds no substitution, here-document, background job, or redirection other than to
  `/dev/null`, no expansion that would build a word unseen (a parameter outside single quotes,
  an unquoted brace, a glob opening a word), and each simple command of it is a reading
  program named by its bare name, with
  no leading assignment, that resolves to an executable the user cannot modify (`ls`, `cat`,
  `grep`, `find` without `-exec`/`-delete`, `git status`/`log`/`show`/`diff` without `-c`,
  `--ext-diff` or `--textconv`, `git config <key>`…), used without a writing option or operand
  (`sort -o`, `uniq IN OUT`, `tree -o`), abbreviated long options included (`sort --out=`).
  Anything else is still denied. A helper that a reading
  program's own configuration runs (a Git `core.fsmonitor` or textconv driver set in a
  user-level file) is beyond a textual guard, as before: the commit-set check and C6 remain.
- **H4.** The request line is parsed with POSIX quoting on every OS (`Bash`). Model-authored
  attribution is denied, as on Copilot. A `resolve-step-model` result also names the host model
  `models.yaml` binds the resolved profile to when it differs from the slug: "dispatch the
  resolved profile '<slug>' with the model '<alias>'".
- **H6.** The dispatch's result names the subagent that returned and its status
  (`dispatchResultKeys: [tool_response]`, `dispatchResultAgentKeys: [agentId]`,
  `dispatchResultStatusKeys: [status]`). H1 records, for every started subagent, what it decided
  (registered as this dispatcher's worker, refused, ambiguous, not applicable, ungoverned). A
  return concludes the step only when its subagent was registered as **this** dispatcher's
  worker; any other returned subagent — refused, ambiguous, not a framework agent, or never
  seen — leaves the step in flight for its bound worker (core function 10). A return with status `async_launched`
  (`asyncDispatchStatuses`) evaluates nothing and tells the orchestrator to re-resolve once the
  subagent ends. A return that names no subagent (a failed dispatch) is attributed through the
  dispatch its subagent claimed at start, when that claim was certain (see *Stops are not
  ends*); otherwise it evaluates nothing and tells the orchestrator why. The event-order
  markers of the Copilot binding are not used.
- **H5.** The write already ran and Claude Code cannot replace a built-in tool's result, so a
  reverted or unvalidated write answers `decision: block` with the `WRITE REJECTED` /
  `WRITE OUTCOME UNKNOWN` text as `reason`, and the retry directive as `additionalContext`.
- **Context size.** Every `additionalContext` is bounded at 10,000 bytes (host fact 6): H0/H1
  inline instruction bodies when they fit, else render them as load directives; a context that
  fits neither is not injected (and not marked injected, so the H0 fallback delivers it); a
  post-tool context is truncated.

## Fail-closed entry

`adapter.py hook --event <Event>` answers as the Copilot entry does (both are the shared entry,
`saf_host_adapter.entry`, given each host's failure rule), with one difference forced by host
fact 7: a bootstrap failure exits **2 at `PreToolUse` only**, and **1** at every other
event. Exit 2 elsewhere would trap a stopping agent or erase the user's prompt, and the gating
event already denies every tool call of a session whose bootstrap is broken. The launcher and
the shim follow the same rule:

- an adapter that cannot even load (a broken runtime: an import fails) exits 2 at `PreToolUse`
  and 1 elsewhere, before any hook handling;
- the launcher relays the adapter's answer only when the adapter exited 0 with an empty stdout
  or ONE JSON object (anything else Claude Code would read as plain text and let the call run).
  Any other outcome — a non-zero exit, a signal, unreadable output — becomes a structured `deny`
  at `PreToolUse`, a `systemMessage` warning at `SessionStart`, and exit 1 elsewhere.

## Model binding

[`models.yaml`](../../../adapters/claude-code/models.yaml) maps every profile slug of the
framework catalogue to an alias the `Agent` tool accepts (host fact 10). Several slugs may share
an alias (`claude-opus-5.5` and the retired `claude-opus-4.8` slugs all route to `opus`): the
profile still drives the harness's choice, and the alias runs the account's current model of that
family. Every hook load refuses a catalogue that names a slug `models.yaml` does not bind, as on
Copilot.

## Plugin mode

The harness ships as its own Claude Code plugin, **`poesis-saf-agentic-harness`**, beside the
framework's Claude Code plugin; [`render_plugin.py`](../../../adapters/claude-code/render_plugin.py)
renders it (`make plugin-claude`):

| Path | Content |
| --- | --- |
| `.claude-plugin/plugin.json` | the manifest: `name`, the harness `version`, `description`, `author`, `homepage`, `repository`, `license`, `keywords` |
| `hooks/hooks.json` | every event of `hooks.yaml`, `sh "${CLAUDE_PLUGIN_ROOT}/bin/saf-hook.sh" <Event>`, with its timeout; tool events take `matcher: "*"` |
| `VERSION`, `requirements.lock`, `launcher.py`, `bin/saf-hook.sh` | as on Copilot; `launcher.py` is this host's part over the shared launcher core |
| `harness.py`, `src/`, `contracts/`, `adapters/claude-code/`, `adapters/common/`, `adapters/binding_contract.py` | the harness runtime |

- **The shim** finds Python ≥ 3.10 (`SAF_HARNESS_PYTHON`, `python3`, `python`) and runs
  `launcher.py <Event>`. Without one it decides in shell: it records an orchestrator's intent
  at `UserPromptSubmit`, exits 2 at a governed `PreToolUse`, and warns at `SessionStart`.
- **The launcher** (stdlib only; this host's part over the launcher core every host's plugin
  shares, `adapters/common/saf_host_adapter/launcher.py`) records the conversation's
  **intent** at an orchestrator's
  `UserPromptSubmit` (its `agent_type` namespace names a registered framework), resolves the
  workspace from the committed `.saf/workspace.yaml` and the framework root from the registry,
  provisions the runtime in `CLAUDE_PLUGIN_DATA` at `SessionStart` only, and applies the
  Copilot plugin mode's *Fail-closed scope* with this host's shapes: a structured `deny` at
  `PreToolUse`, a `systemMessage` warning at `SessionStart`. An orchestrator selected in a
  folder that is not a SAF workspace of its framework gets the `UserPromptSubmit` context "this
  folder is not a SAF workspace; ask me to initialise it". It keeps the firing inside one
  budget, as on Copilot: counted from its start against the `timeout` of the event's entry in
  `hooks/hooks.json`, Git calls, provisioning and the adapter get only the time left, the
  adapter counts its deadline from `--started-at` and, asked to stop, stops a running harness
  command's tree, and a governed firing out of time is a structured `deny` at `PreToolUse`, a
  `systemMessage` warning at `SessionStart`, and exit 1 elsewhere.
- **The registry** is the per-user SAF registry of the Copilot plugin mode, at the same place
  for every reader and writer: `SAF_AGENTIC_REGISTRY_DIR`, else `%LOCALAPPDATA%\saf-agentic\registry`
  on Windows — where Claude Code runs the hooks through Git Bash, so the shell scripts convert
  that path with `cygpath` — else `$XDG_STATE_HOME/saf-agentic/registry`. The framework
  plugin's `SessionStart` writes `hosts/claude-code/frameworks/<name>/root` — keyed by host, so
  a Copilot and a Claude Code install of the same framework never overwrite each other. The
  harness plugin needs no registry entry of its own: no framework hook calls it (no
  agent-scoped hooks, host fact 4), so neither the stable launcher nor version routing applies.
  The intent records (`intents/<session_id>`) are shared with Copilot's (session ids are unique).
  Hosts do not order two plugins' `SessionStart` hooks: a framework not registered yet is
  silent at `SessionStart` and denies at a governed `PreToolUse` ("start a new session").
- **`SessionEnd` closes detached.** Claude Code gives `SessionEnd` hooks a short budget on
  exit and cancels the hook past it, while the closure takes about 2 s. The launcher starts
  the adapter for `SessionEnd` in a process of its own (its own session on POSIX, a detached
  process on Windows) and answers at once; the closure outlives the hook and writes its
  diagnostics to `<state>/claude-code/session-end.log`. It is the one firing the hook's
  budget does not bound (the shared launcher core's `detached_events`): the adapter's own
  deadline does. No such cancellation was observed on the Copilot runtime, whose closure stays
  inline.

## Limited or unsupported boundaries, and their fallbacks

| Boundary / guarantee | Limitation in this runtime | Fallback |
| --- | --- | --- |
| Hook timeout and crashes | A timed-out or crashing hook fails open (host fact 7). | Generous timeouts on gating events; every harness call is stopped at a deadline inside the timeout (25 %, at least 5 s), counted from the firing's start, and becomes a denial; the launcher bounds its Git calls and the adapter by the same budget and denies before the timeout; every failure path of the entry, launcher and shim exits 2 at `PreToolUse`. |
| Shell writes (I9) | `Bash` is an unmediated write channel. | As on Copilot: the textual guard (which lets provably read-only commands through), and the core's commit-set check and C6 backstop. |
| H4 result channel | The answer reaches the model as a hook denial. | As on Copilot: the `RESULT` prefix and the injected hint. |
| Dispatcher correlation | The dispatcher of a started subagent is inferred, not observed. | Exact for every non-concurrent dispatch; concurrent dispatches of the same agent by several dispatchers refuse the subagent (fail closed). |
| Background dispatch | A dispatch may run in the background unless told otherwise. | `run_in_background: false` required; the framework's binding prose says so. |
| H5 result | A built-in tool's result cannot be replaced. | `decision: block` puts the rejection next to the result; the harness has already reverted the write. |
| Model fidelity | Only family aliases are accepted at dispatch. | `models.yaml` binds slugs to aliases; the RESULT names the alias. |
| Human gate in `claude -p` | A non-interactive run cannot hold a human gate. | Run a framework that needs a human gate interactively. |
| Agent-scoped hooks | Not fired for plugin agents (2.1.323). | Not used: H0 reads the observed `agent_type`. |
| Windows | Not verified. | Hooks run through `sh`; the harness request line is parsed with POSIX quoting. |
