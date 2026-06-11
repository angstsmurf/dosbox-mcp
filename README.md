# dosbox-mcp

An MCP (Model Context Protocol) server that exposes a DOSBox-X
emulator instance to an LLM agent — for automation, reverse-engineering
workflows, regression harnesses, anything where you'd rather have a
program drive DOS than a person.

It is a thin wrapper over [`lokkju/dosbox-x-remotedebug`][lokkju], a
fork of DOSBox-X that adds a GDB remote-serial-protocol stub and a
QEMU Machine Protocol (QMP) automation server. This MCP turns the two
of those into a clean, typed tool surface.

[lokkju]: https://github.com/lokkju/dosbox-x-remotedebug

## What you get

25 tools, grouped:

| Group       | Tools                                                                       |
|-------------|-----------------------------------------------------------------------------|
| Lifecycle   | `dosbox_status`, `dosbox_start`, `dosbox_attach`, `dosbox_detach`, `dosbox_stop`, `dosbox_restart` |
| Input       | `dosbox_type`, `dosbox_press_key`, `dosbox_press_combo`, `dosbox_reset_input` |
| Screen      | `dosbox_screen`, `dosbox_screenshot`, `dosbox_wait_for_text`                |
| Memory      | `dosbox_read_memory`, `dosbox_write_memory`                                 |
| Registers   | `dosbox_read_registers`, `dosbox_write_register`                            |
| Disassembly | `dosbox_disassemble`                                                        |
| Execution   | `dosbox_break`, `dosbox_continue`, `dosbox_step`, `dosbox_set_breakpoint`, `dosbox_clear_breakpoint` |
| Save state  | `dosbox_savestate`, `dosbox_loadstate`                                      |

`dosbox_screen` reads the 80×25 text page (mode 3) — fast, returns
plain ASCII. `dosbox_screenshot` captures a PNG of the actual
framebuffer — works in any video mode, including graphical
installers and games. Use the latter when the guest isn't in text
mode.

`dosbox_press_combo(["ctrl", "f5"])` and similar handle modifier
combinations: keys are pressed in order, held, then released in
reverse. `dosbox_press_key` is the single-key shortcut.

`dosbox_start` and `dosbox_restart` accept `visible: bool` (default
`False`). Headless is the right default for automation; pass
`visible=True` when you want a real SDL window — useful for
watching an installer run in real time, demoing a session, or
debugging the agent's prompts. Visible mode requires `$DISPLAY` (or
`$WAYLAND_DISPLAY`) to be set; without one, DOSBox-X fails to init
video.

`dosbox_start` and `dosbox_restart` accept an optional `conf_path` so
the agent can swap base configs per task — useful for switching machine
type, memory size, mounts, or autoexec between RE targets without
re-installing the MCP. See the **Configuration** section below for what
the conf does and how it interacts with `$DOSBOX_X_CONF`.

Two operating modes:

- **Spawn-on-demand** (`dosbox_start`, the default): the MCP launches
  DOSBox-X itself the first time any tool is called, kills it cleanly
  on exit. Best for headless / CI-style runs.
- **Attach to existing** (`dosbox_attach`): connects to a DOSBox-X
  process you started yourself. Best when you want the SDL window
  visible or the curses debugger in use alongside the MCP — the
  process lifecycle stays yours.

## Prerequisites

1. **A working `dosbox-x-remotedebug` build.** Clone
   <https://github.com/lokkju/dosbox-x-remotedebug>, install its
   build deps, and run:

   ```sh
   ./build-debug --enable-remotedebug \
                 --disable-libfluidsynth --disable-mt32
   ```

   The resulting `src/dosbox-x` is the binary the MCP will spawn or
   attach to.

2. **Python 3.11+** and **`uv`** (<https://docs.astral.sh/uv/>) on
   `$PATH`. The MCP uses `uv run` for its launcher and dependency
   management.

## Configuration (env vars)

| Variable               | Required                    | Meaning                                                                                                                    |
|------------------------|-----------------------------|----------------------------------------------------------------------------------------------------------------------------|
| `DOSBOX_X_BIN`         | yes (for spawn mode)        | Path to the `dosbox-x` binary you built above.                                                                             |
| `DOSBOX_DEBUG_PY_DIR`  | yes                         | Directory containing `dosbox_debug.py` from the `dosbox-x-remotedebug` checkout. Usually its `tests/integration/`.         |
| `DOSBOX_X_CONF`        | optional                    | Base `dosbox.conf` (mounts, `[autoexec]`, `machine=`, etc.). The MCP appends a `[dosbox]` block enabling the two servers.  |

Attach mode (`dosbox_attach`) doesn't need `DOSBOX_X_BIN` — it just
connects to the ports you point it at.

## Wiring into Claude Code

The bundled installer registers the MCP server in `~/.claude.json` and
symlinks the companion skill into `~/.claude/skills/dosbox/`. By
default it uses **local scope** (the same default as `claude mcp add`):
the MCP becomes available only when Claude Code is running inside the
project directory you ran the installer from. From your project
directory:

```sh
cd /path/to/your/RE/project
uv run /path/to/dosbox-mcp/install.py
```

To make it available everywhere instead, use **user scope**:

```sh
uv run install.py --scope user
```

To attach a local-scope entry to a different directory than `$PWD`:

```sh
uv run install.py --project-dir /path/to/your/project
```

The installer auto-detects the `dosbox-x-remotedebug` checkout in
common locations (sibling, `~`, `~/code/`, `~/src/`, `~/projects/`,
`~/dev/`) and asks you to confirm. To skip the prompt, point at it
explicitly, or operate non-interactively:

```sh
uv run install.py --yes                                       # accept auto-detected path
uv run install.py --remotedebug-dir /path/to/dosbox-x-remotedebug
uv run install.py --conf /path/to/your/dosbox.conf            # also set DOSBOX_X_CONF
uv run install.py --dry-run                                   # preview, change nothing
uv run install.py --uninstall                                 # remove from current scope
uv run install.py --uninstall --scope user                    # remove from user scope
```

The installer is **re-entrant** — running it again with the same flags
reports "already up to date". Local- and user-scope installs are
independent: you can have both, or just one. All other keys in
`~/.claude.json` (project history, other entries, settings) are
preserved verbatim.

After it runs, restart Claude Code. The 24 `dosbox_*` tools become
available. Verify with `claude mcp list`:

- For a local-scope install: run from inside the project directory.
- For a user-scope install: run from anywhere.

Either should print `dosbox: ... - ✓ Connected`.

### Manual install (if you'd rather)

The Claude-recommended way is the CLI, which writes to the right place
automatically:

```sh
claude mcp add --scope user dosbox \
    --env DOSBOX_X_BIN=/path/to/dosbox-x-remotedebug/src/dosbox-x \
    --env DOSBOX_DEBUG_PY_DIR=/path/to/dosbox-x-remotedebug/tests/integration \
    -- uv run --directory /path/to/your/clone/of/dosbox-mcp dosbox-mcp

ln -s "$(pwd)/skills/dosbox" ~/.claude/skills/dosbox
```

Or, equivalently, edit `~/.claude.json` directly (note: this is the
top-level `~/.claude.json`, **not** `~/.claude/settings.json` — the
latter is for permissions/hooks and its `mcpServers` block is ignored
by the MCP client):

```json
{
  "mcpServers": {
    "dosbox": {
      "command": "uv",
      "args": [
        "run",
        "--directory", "/path/to/your/clone/of/dosbox-mcp",
        "dosbox-mcp"
      ],
      "env": {
        "DOSBOX_X_BIN": "/path/to/your/dosbox-x-remotedebug/src/dosbox-x",
        "DOSBOX_DEBUG_PY_DIR": "/path/to/your/dosbox-x-remotedebug/tests/integration"
      }
    }
  }
}
```

## Configuration: how the DOSBox-X conf is chosen

When the MCP spawns DOSBox-X, it builds a temporary conf file that
DOSBox-X is launched with via `-conf`. That temporary file is the
concatenation of:

1. A **base conf** (the one with mounts, autoexec, machine type, etc.).
2. A `[dosbox]` block this MCP appends, enabling the gdbserver and
   qmpserver on the configured ports. This block always wins because
   DOSBox-X resolves repeated `[dosbox]` sections last-takes-effect.

The base conf is chosen by this precedence, highest first:

1. **`conf_path` argument** to `dosbox_start` or `dosbox_restart` (per-call).
2. **`$DOSBOX_X_CONF`** env var on the MCP server (set at install time
   via `--conf`, or hand-edited in `~/.claude.json`).
3. **None** — DOSBox-X starts with built-in compiled defaults plus our
   `[dosbox]` block. Bare emulator: just the built-in `Z:\` shell drive,
   no user mounts, no autoexec.

> ⚠️ Because the MCP always passes `-conf`, DOSBox-X's normal global
> config (`~/.config/dosbox-x/dosbox-x.conf` etc.) is **bypassed**. If
> you want it loaded, point at it explicitly with `--conf` or pass it
> via `dosbox_start(conf_path=...)`.

### What you can change at boot vs. at runtime

Some DOSBox-X settings are bound at boot and immutable for the
session — they need a conf swap and a fresh `dosbox_start` /
`dosbox_restart`:

- `machine =` (CPU/video class: 286/386/486/pentium/svga_s3/ega/...)
- `memsize =`
- Sound-card identity (sb16/sbpro/etc.) and IRQ/DMA wiring
- `keyboardlayout =`
- A few other low-level board details

Other settings can be changed at runtime by typing DOS commands via
`dosbox_type` (the agent does not need conf swaps for these):

- `MOUNT C: /host/path` — add or change drives.
- `CYCLES`, `CONFIG -set "cpu cycles=..."` — adjust performance.
- `CONFIG -set "render scaler=..."` — change the scaler.
- `KEYB <code>` — change keyboard layout from inside DOS.

### Per-task conf swap (the LLM workflow)

```
dosbox_stop                                       # if currently running
dosbox_start(conf_path="/path/to/target_A.conf")  # boot for task A
# ... task A ...
dosbox_restart(conf_path="/path/to/target_B.conf")  # swap to task B
```

`dosbox_restart` with no argument keeps the currently-active conf
(useful for clearing a dirty input buffer or rolling back to a pristine
boot of the same target).

## Address convention

All addresses are **linear** (post-segmentation):

- Real mode: `(CS << 4) + IP`. Example: with `CS=0x1000, IP=0x100`,
  the linear address is `0x10100`.
- Protected mode: descriptor base + offset.

The reported `eip` register also follows this convention — so
`dosbox_set_breakpoint("0x10100")` halts when the linearised PC hits
that address. The same convention is used by the underlying GDB stub
(documented in `dosbox-x-remotedebug`'s `docs/REMOTEDEBUG.md`).

## Quick smoke tests

Two self-contained scripts under `tests/`:

```sh
# Spawn-on-demand path (boots DOSBox-X, runs DIR, asserts AUTOEXEC):
DOSBOX_X_BIN=/path/to/dosbox-x \
DOSBOX_DEBUG_PY_DIR=/path/to/dosbox-x-remotedebug/tests/integration \
  uv run tests/smoke_mcp.py

# Attach path (starts DOSBox-X yourself, drives via the MCP):
DOSBOX_X_BIN=/path/to/dosbox-x \
DOSBOX_DEBUG_PY_DIR=/path/to/dosbox-x-remotedebug/tests/integration \
  uv run tests/smoke_attach.py
```

Both spawn the MCP server as a subprocess and drive it over stdio with
the official MCP client SDK — same transport Claude Code uses.

## Layout

```
dosbox-mcp/
  pyproject.toml             - package metadata, mcp dep, console-script entry
  README.md                  - this file
  install.py                 - re-entrant Claude Code installer (skill + MCP entry)
  dosbox_mcp/
    __init__.py
    __main__.py              - allows `python -m dosbox_mcp`
    server.py                - FastMCP server, tool registration, signal handling
    state.py                 - DosboxState: spawn/attach DOSBox-X, manage clients
    tools.py                 - the 24 tool wrappers
  tests/
    smoke_mcp.py             - end-to-end smoke for spawn mode
    smoke_attach.py          - end-to-end smoke for attach mode
  skills/
    dosbox/
      SKILL.md               - companion skill (RE patterns, memory map, footguns)
```

## Companion skill

`skills/dosbox/SKILL.md` is a Claude Code skill that complements the
MCP. It documents *how* to use the tools well — the address-convention
reminder, BIOS-data-area cheatsheet, RE-flavoured workflow patterns,
footguns. The bundled `install.py` symlinks it into
`~/.claude/skills/dosbox/`; to activate it manually instead, see the
"Manual install" section above.

## Known gotchas

- **Listener-up ≠ DOS-ready.** The TCP listeners come up within ~1 s
  of process start; DOS itself takes a few more seconds to reach the
  prompt. Always `dosbox_wait_for_text("Z:\\", timeout_s=15)` (or
  similar) after `dosbox_start` before assuming the guest is
  interactive.
- **Sticky input buffer.** If keys are sent without an Enter (or DOS
  rejects a command), the next interaction's `\n` will commit
  whatever's pending. Use `dosbox_reset_input` to clear, or
  `dosbox_restart` to fully reset.
- **No automatic reconnect.** If the DOSBox-X process crashes between
  tool calls, the next tool call will surface the error and the agent
  has to call `dosbox_restart` (spawn mode) or
  `dosbox_attach` (attach mode) again.
- **Linux only.** Inherited from `dosbox-x-remotedebug`'s POSIX-socket
  implementation.
- **Single-instance.** One MCP server, one DOSBox-X. Two MCP instances
  on the same ports will collide.

## What this is not

- **Not a static-analysis platform.** Pair with Ghidra for that —
  Ghidra speaks gdb-remote, so its Debugger module can attach to the
  same `gdbserver` listener this MCP wraps and you get listing /
  decompilation views over live state.
- **Not a wrapper around vanilla DOSBox 0.74-3.** Different fork.
  Vanilla DOSBox has no remote-debug interface upstream.
- **Not a port of the upstream `joncampbell123/dosbox-x`.** That fork
  does not have the GDB stub or QMP server. Use lokkju's branch.
