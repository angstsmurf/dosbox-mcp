# AGENT.md — orientation for AI agents working on dosbox-mcp

This is a **living document**. Update it whenever your understanding
of the project changes, or when you add/move/rename a major piece.
Future you (and other agents) rely on it as a starting point — keep
it accurate.

## What this is

`dosbox-mcp` is an MCP (Model Context Protocol) server that exposes a
DOSBox-X emulator instance to an LLM agent for automation, reverse
engineering, regression harnesses, etc.

It wraps a single upstream:
[`lokkju/dosbox-x-remotedebug`](https://github.com/lokkju/dosbox-x-remotedebug),
a fork of DOSBox-X that adds two TCP servers — a GDB Remote Serial
Protocol stub (port 2159 by default) and a QEMU Machine Protocol
(QMP) server (port 4444). This MCP turns those two transports into a
single, typed, ~22-tool surface the LLM can drive directly.

End-user docs are in `README.md`. The companion skill at
`skills/dosbox/SKILL.md` is the operational guide (workflow patterns,
memory map, footguns) the agent reads while *using* the tools.

## Architecture in one diagram

```
LLM tool call ──► MCP (this project) ──► dosbox_debug.py ──► TCP ──► dosbox-x
                  (FastMCP, stdio)        (lokkju's lib)            (lokkju's fork)
                                                                     │
                                                                     │ guest x86 + DOS
                                                                     ▼
                                                                   IBM PC clone
```

**Two transports, one MCP**:
- **GDB stub (RSP, port 2159)** — register/memory access, breakpoints,
  step/continue, async interrupt. Used for `dosbox_read_memory`,
  `dosbox_read_registers`, `dosbox_set_breakpoint`, `dosbox_step`,
  `dosbox_break`, `dosbox_screen` (which reads VGA at 0xB8000), …
- **QMP (line-delimited JSON, port 4444)** — keyboard injection,
  mouse, save/load state, screen capture, emulator control. Used for
  `dosbox_type`, `dosbox_press_key`, `dosbox_savestate`,
  `dosbox_loadstate`.

Some operations could go through either transport. The choices in
`tools.py` reflect what the lokkju lib exposes most directly. Don't
reach across — if a tool already uses `gdb`, leave it on `gdb`.

## Source layout

```
dosbox-mcp/
  pyproject.toml             - package metadata, mcp dep, console-script entry
  install.py                 - re-entrant Claude Code installer (skill + MCP entry)
  README.md                  - user-facing docs
  AGENT.md                   - this file
  dosbox_mcp/
    __init__.py              - package marker, version
    __main__.py              - allows `python -m dosbox_mcp`
    server.py                - FastMCP construction, tool registration, signal handlers
    state.py                 - DosboxState: process + connection lifecycle
    tools.py                 - 22 tool functions (the LLM-visible surface)
  tests/
    smoke_mcp.py             - end-to-end smoke for spawn mode (RSP + QMP)
    smoke_attach.py          - end-to-end smoke for attach mode
    smoke_conf.py            - end-to-end smoke for per-task conf_path
  skills/
    dosbox/
      SKILL.md               - operational guide for *using* the tools well
```

The key files in priority order, when navigating:

1. **`tools.py`** — the LLM-visible API. Read this first to see what's
   exposed and what isn't.
2. **`state.py`** — connection and process lifecycle. Where most
   subtle bugs live (spawn-vs-attach, conf precedence, dropped
   sockets, etc.).
3. **`server.py`** — almost trivial: FastMCP boilerplate, `add_tool`
   loop, signal handling. Rarely changes.
4. **`install.py`** — installer for Claude Code (skill symlink +
   `~/.claude.json` mcpServers entry, idempotent, two scopes
   (local/user)). Self-contained — has no run-time interaction with
   the rest of the package.

## Conventions worth knowing

### Tool functions never raise

Every tool in `tools.py` returns a JSON-serialisable dict. Errors are
encoded as `{"ok": false, "error": "<message>", ...}` via the
`_err()` helper; success is `{"ok": true, ...}` via `_ok()`. The LLM
sees a structured payload and can reason about it; we don't surface
Python tracebacks.

When adding a tool:

```python
def dosbox_thing(arg: str) -> dict:
    """One-line summary. Body explains the LLM-visible behaviour."""
    try:
        result = get_state().gdb().something(arg)
    except GDBError as e:
        return _err(f"gdb something failed: {e}")
    return _ok(result=result)
```

Don't forget to append the function to `ALL_TOOLS` at the bottom of
`tools.py` — that's what `server.py` iterates over to register them.

### Addresses on the wire are linear

The GDB stub presents EIP and breakpoint addresses as **linear**
(post-segmentation) values. Real-mode `(CS << 4) + IP`, prot-mode
descriptor base + offset. Tools accept addresses as hex *strings*
(e.g. `"0xb8000"`) so they round-trip JSON cleanly; the
`_parse_addr()` helper handles the parse. Memory bytes use hex on the
wire too — bytes don't survive a JSON-base64-roundtrip well in
practice and the LLM finds hex easier to reason about.

### State is module-level and singleton

`state.py` exposes a single `DosboxState` instance (`_state`,
returned by `get_state()`). Tools all share it. There is no
multi-instance support. If you ever add it (multiple emulators in
one MCP), you'll need to revisit every `get_state().X` call.

### Lifecycle modes: spawn vs attach

Two distinct modes:

- **Spawn mode**: `dosbox_start` (or any tool, lazily) spawns
  DOSBox-X via `subprocess.Popen`, manages the lifecycle, kills it on
  `dosbox_stop`. The default and most common.
- **Attach mode**: `dosbox_attach` connects to a DOSBox-X you started
  yourself (e.g. with the SDL window visible). `_externally_managed`
  is set; `dosbox_stop` becomes "disconnect only", `dosbox_restart`
  refuses.

Many edge cases collapse to "is `_externally_managed` true?" — keep
that check in mind whenever you touch lifecycle code.

### conf composition

When the MCP spawns DOSBox-X, it composes a temp conf containing:
1. The base conf (with mounts, autoexec, machine type, etc.).
2. A `[dosbox]` block enabling the gdbserver and qmpserver. This
   block is appended last and wins for repeated keys.

The base conf is chosen by `_compose_conf(override)` with this
precedence:

1. `override` arg (per-call from `dosbox_start(conf_path=...)`).
2. `self.base_conf` (`$DOSBOX_X_CONF` env var).
3. None — DOSBox-X starts with built-in defaults only.

`_active_conf` tracks what's currently loaded so:
- `start()` with the same conf is a no-op.
- `start()` with a different conf raises (caller must `stop`/`restart`).
- `restart()` with no arg keeps the current one.
- `dosbox_status` reports `active_conf` so the agent can observe.

> **DOSBox-X bypass note**: passing any `-conf` flag (which we
> always do) makes DOSBox-X skip its global user config
> (`~/.config/dosbox-x/dosbox-x.conf` etc.) — see
> `src/gui/sdlmain.cpp:8237` in lokkju's tree. If you want it loaded,
> the conf you point at must include it (or be it).

## External dependencies

| Dep                     | What                                           | How included                                    |
|-------------------------|------------------------------------------------|-------------------------------------------------|
| `mcp` (Anthropic SDK)   | FastMCP server, MCP types                      | PyPI (`pyproject.toml`)                          |
| `dosbox_debug.py`       | lokkju's GDB+QMP Python client                 | path-imported via `$DOSBOX_DEBUG_PY_DIR`        |
| DOSBox-X binary         | the actual emulator                            | spawned via `$DOSBOX_X_BIN` (or `dosbox_attach`) |

The path-imported `dosbox_debug.py` is a deliberate decision (vs
vendoring or rewriting): we get bug fixes for free as lokkju
iterates, and we avoid drift. The trade-off is a hard requirement on
the source-checkout layout. Do not vendor it without a discussion.

`state.py` imports `GDBClient`, `QMPClient`, `GDBError`, `QMPError`
from `dosbox_debug`. If lokkju refactors that module's public API, we
will need a corresponding update.

## Testing

Three smoke suites under `tests/`. Each spawns the MCP as a
subprocess and drives it over stdio with the official MCP client SDK
— exactly the same transport Claude Code uses, so what passes here
passes there.

```sh
# Spawn-mode end-to-end (boots DOSBox-X, types DIR, asserts AUTOEXEC):
DOSBOX_X_BIN=... DOSBOX_DEBUG_PY_DIR=... uv run tests/smoke_mcp.py

# Attach-mode end-to-end:
DOSBOX_X_BIN=... DOSBOX_DEBUG_PY_DIR=... uv run tests/smoke_attach.py

# Per-task conf_path swap:
DOSBOX_X_BIN=... DOSBOX_DEBUG_PY_DIR=... uv run tests/smoke_conf.py
```

When adding a new tool or changing state-machine behaviour, the
typical move is to extend the matching smoke (or add a new one).
Tests are stdlib + the `mcp` dep — keep it that way.

There is **no CI** yet. If you set one up, target a Linux runner
(DOSBox-X is Linux-only here) and arrange the same env vars.

## Where to put things

| New thing                        | Goes in                                                                             |
|----------------------------------|-------------------------------------------------------------------------------------|
| New tool                         | `tools.py` + append to `ALL_TOOLS`                                                  |
| New process/connection concern   | `state.py` (consider whether it belongs in `start`, `attach`, `_compose_conf`, etc.) |
| New install behaviour            | `install.py` (single-file by design; keep it that way)                              |
| New smoke test                   | `tests/` + matching env-var-driven invocation                                       |
| User-facing docs                 | `README.md`                                                                         |
| Operational/RE guidance for LLM  | `skills/dosbox/SKILL.md`                                                            |
| Architectural decisions          | this file (`AGENT.md`)                                                              |

## Workflow

- **Track user-visible changes.** A `CHANGELOG.md` does not yet exist
  in this project; if/when it's added, every new tool, behaviour
  change, or breaking flag goes in `[Unreleased]` Keep-a-Changelog
  format. New tools and arg additions count as user-visible.
- **Update this file when your understanding grows.** New
  architectural detail, surprising behaviour, an external dep added or
  removed — append to the relevant section.
- **Update `README.md` and `SKILL.md` when user-facing behaviour
  changes.** README is for setup and reference; SKILL is for
  operational patterns the LLM consults during use.
- **Don't introduce style churn.** This codebase is small; matching
  the existing style is easier than imposing a new one.

## Pointers

- **Upstream emulator + remote-debug fork**:
  <https://github.com/lokkju/dosbox-x-remotedebug>. Particularly
  `docs/REMOTEDEBUG.md` for the protocol-level GDB+QMP detail and
  `tests/integration/dosbox_debug.py` for the Python client we rely on.
- **DOSBox-X upstream**: <https://github.com/joncampbell123/dosbox-x>
  and <https://dosbox-x.com/wiki> for emulator behaviour proper (CPU
  types, video modes, save-state semantics, conf reference).
- **Claude Code MCP docs**: <https://code.claude.com/docs/en/mcp.md>
  for scope semantics (`local`/`project`/`user`), the `claude mcp`
  CLI, and the `~/.claude.json` layout the installer writes to.
- **MCP SDK docs**: <https://modelcontextprotocol.io/> — `FastMCP`
  is what `server.py` builds on.
- **GDB Remote Serial Protocol** reference (in case you need to
  understand wire-level behaviour):
  <https://sourceware.org/gdb/current/onlinedocs/gdb.html/Remote-Protocol.html>.
- **For deep RE work**, pair this MCP with **Ghidra**: Ghidra's
  Debugger module speaks gdb-remote, so it can attach to the same
  port-2159 listener this MCP is already wrapping. The LLM gets static
  disassembly + decompilation alongside live state.
