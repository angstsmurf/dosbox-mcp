---
name: dosbox
description: Use this when driving DOSBox-X via the dosbox-mcp tools for reverse engineering, automation, or any task where the agent is sending keystrokes, reading the screen, inspecting CPU state, or setting breakpoints in a DOS guest. Covers the address convention, useful memory layout, common workflow patterns, and known footguns.
---

# Driving DOSBox-X via dosbox-mcp

This skill is the operational companion to the `dosbox-mcp` server.
The MCP exposes the atomic verbs (`dosbox_type`, `dosbox_screen`,
`dosbox_set_breakpoint`, ...); this skill explains *how to use them
well* for reverse-engineering and automation work.

The MCP itself is documented at the `dosbox-mcp` repo. The underlying
GDB stub + QMP server live in
<https://github.com/lokkju/dosbox-x-remotedebug>; refer to its
`docs/REMOTEDEBUG.md` for protocol-level detail.

## Always remember: addresses are *linear*

The MCP exposes a flat 32-bit address space. There are **no
segment:offset pairs** at the tool surface.

- **Real mode:** linear = `(CS << 4) + IP`. With `CS=0x1000`, `IP=0x100`,
  the linear address is `0x10100`. The `eip` register the MCP returns
  is *already linearised* — so `dosbox_set_breakpoint(hex(eip))`
  always means "halt right where execution is now".
- **Protected mode:** linear = descriptor base + offset.

Any time the agent computes an address from raw segment data (e.g.
reading a far pointer out of memory), it must apply this conversion
itself before passing it to the MCP.

## Quickstart workflow

The minimum useful round-trip:

1. `dosbox_start` (or `dosbox_attach` if a DOSBox-X is already
   running). This brings up the listener but DOS itself is still
   booting.
2. `dosbox_wait_for_text(needle="Z:\\", timeout_s=15)` — block until
   the prompt has rendered. Without this, screen reads return
   half-rendered or empty buffers.
3. Now the guest is interactive. Use `dosbox_type` / `dosbox_screen` /
   `dosbox_read_memory` etc.

**Always wait for an explicit ready signal** (the prompt, a banner, a
specific screen substring). Listener-up does not mean DOS-ready.

## Useful memory addresses

The DOS guest's memory map is constant enough across boots that
hard-coded probes are reliable. Linear addresses below.

| Range                         | Contents                                                                                         |
|-------------------------------|--------------------------------------------------------------------------------------------------|
| `0x00000` – `0x003FF`         | Real-mode interrupt vector table. 256 × 4-byte (offset:segment) entries. INT N at `4*N`.          |
| `0x00400` – `0x004FF`         | BIOS Data Area (BDA). Critical fields below.                                                     |
| `0x00500` – `0x005FF`         | Application Communication Area. Safe to use as scratch RAM in tests.                             |
| `0x00600` – `0x9FFFF`         | Conventional RAM. `dosbox_read_memory` / `dosbox_write_memory` work freely.                      |
| `0xA0000` – `0xAFFFF`         | VGA mode 13h (320×200×256). Each byte is one pixel.                                              |
| `0xB0000` – `0xB7FFF`         | MDA / Hercules text page.                                                                        |
| `0xB8000` – `0xB8F9F`         | **Color text page**: 80×25 cells, 2 bytes each (char + attribute). `dosbox_screen` reads this.    |
| `0xC0000` – `0xCFFFF`         | Video BIOS extensions.                                                                           |
| `0xF0000` – `0xFFFFF`         | System BIOS ROM. Reset vector at `0xFFFF0`.                                                      |
| `0x100000`+                   | Extended memory (XMS), HMA at `0x100000` – `0x10FFEF`.                                           |

### BIOS Data Area (BDA) fields worth knowing

| Linear   | Size | What                                            |
|----------|------|-------------------------------------------------|
| `0x0410` | 2    | Equipment word (installed devices)              |
| `0x0413` | 2    | Conventional memory size in KiB                 |
| `0x041A` | 2    | Keyboard buffer head (offset within `0x041E`)   |
| `0x041C` | 2    | Keyboard buffer tail                            |
| `0x041E` | 32   | Keyboard buffer ring (16 × 2-byte entries)      |
| `0x0449` | 1    | Current video mode                              |
| `0x044A` | 2    | Text columns                                    |
| `0x046C` | 4    | Tick counter (incremented at 18.2 Hz by INT 8)  |
| `0x0470` | 1    | 24-hour rollover flag                           |

For example, polling the tick counter is a quick way to verify the
guest is making forward progress:

```
dosbox_read_memory(address="0x46c", length=4)
# wait a beat
dosbox_read_memory(address="0x46c", length=4)
# the second value should be larger
```

### DOS internals

| Linear        | What                                                                  |
|---------------|-----------------------------------------------------------------------|
| Variable      | DOS list-of-lists / SYSVARS via INT 21h AH=52h                         |
| Per-process   | PSP (Program Segment Prefix) at the start of the process's segment     |
| `PSP+0x80`    | Command-line tail length, then bytes. Useful when a child process is launched. |

When you load a `.COM` program, its entry point is at offset `0x100`
inside its allocated segment (right after the 256-byte PSP). After a
`load + dir`-style workflow, the easiest way to find this in linear
form is to read `cs` after the program has started executing:
`dosbox_read_registers()` returns the linearised `eip` directly.

## Workflow patterns

### Pattern: run a DOS command and capture its output

```
dosbox_wait_for_text(needle="Z:\\", timeout_s=15)
dosbox_reset_input()                          # discard any pending typing
dosbox_type(text="dir\n")
# Wait for the prompt to come back as a "command finished" signal,
# then snapshot:
dosbox_wait_for_text(needle="Z:\\>", timeout_s=10)
dosbox_screen()                               # full 80x25 frame
```

For longer-running output, poll `dosbox_screen()` until the prompt
reappears or the screen stops changing.

### Pattern: break at a function and inspect arguments

```
# Linear address resolved from your static analysis (Ghidra, IDA, hand
# disassembly, ...). Suppose it's 0x10100.
dosbox_set_breakpoint(address="0x10100")
dosbox_continue()
# You now wait — the next halt will be at the bp. Poll dosbox_status
# or read regs (which only succeed when halted) to confirm.
dosbox_read_registers()
# Inspect the cdecl-style stack args:
regs = dosbox_read_registers()["registers"]
dosbox_read_memory(address=hex(regs["esp"] + 4), length=16)
```

### Pattern: step through a tight section

```
dosbox_set_breakpoint(address="0x10100")     # first instruction of interest
dosbox_continue()
# halted here
for _ in range(20):
    dosbox_step()
    regs = dosbox_read_registers()["registers"]
    # log eip, look at memory near it, watch a flag, etc.
```

### Pattern: snapshot before a destructive action, roll back to retry

```
dosbox_savestate(slot=10)
# do something risky, e.g. format a virtual drive
dosbox_loadstate(slot=10)                    # everything back exactly
```

Save-states capture full hardware state — CPU regs, memory, video,
disk-image contents, mounted-drive cache state. They are the easiest
way to make an interactive RE session reproducible.

### Pattern: switch machine type between tasks (per-task conf swap)

Some target programs need a specific DOSBox-X machine type or memory
size — settings that can only be changed at boot, via the conf file.
Both ``dosbox_start`` and ``dosbox_restart`` accept ``conf_path``:

```
# Task A: an old XT-class game that needs CGA + 286
dosbox_restart(conf_path="/path/to/xt_286.conf")
# … run task A …

# Task B: a 32-bit DPMI program that needs SVGA + 16 MB memsize
dosbox_restart(conf_path="/path/to/svga_p1.conf")
# … run task B …
```

``dosbox_status`` reports the active conf as ``active_conf``. Calling
``dosbox_start(conf_path=X)`` while DOSBox-X is already running with a
*different* conf is refused with a clear error — the agent must
``dosbox_stop`` then ``dosbox_start``, or use ``dosbox_restart`` to
swap. Calling with the *same* conf is a safe no-op.

For the *runtime-changeable* knobs, prefer typing DOS commands at the
prompt — no conf swap is needed:

| What | How                                              |
|------|--------------------------------------------------|
| Add a drive   | ``dosbox_type("MOUNT C: /host/path\n")`` |
| Change cycles | ``dosbox_type("CONFIG -set \"cpu cycles=fixed 50000\"\n")`` |
| Change scaler | ``dosbox_type("CONFIG -set \"render scaler=normal2x\"\n")`` |
| Set kbd       | ``dosbox_type("KEYB us\n")``             |

Settings that **require** a conf swap: ``machine=``, ``memsize=``,
soundblaster IRQ/DMA, ``keyboardlayout=`` (the at-boot version),
``cputype=``.

### Pattern: live-patch a byte and observe behaviour

```
# Read what's there:
old = dosbox_read_memory(address="0x10100", length=1)["hex"]
# NOP it (single-byte 0x90):
dosbox_write_memory(address="0x10100", hex_data="90")
dosbox_continue()
# observe...
# restore:
dosbox_write_memory(address="0x10100", hex_data=old)
```

The write goes through DOSBox's own `mem_writeb_checked` — which means
the dynrec JIT cache for that page is invalidated automatically. No
manual cache-flush required.

### Pattern: send a special key

`dosbox_type` handles most printable text, including common
punctuation. For non-printable / function / modifier keys, use
`dosbox_press_key`:

| Key            | `dosbox_press_key` argument             |
|----------------|-----------------------------------------|
| Enter          | `"ret"`                                 |
| Escape         | `"esc"`                                 |
| Tab            | `"tab"`                                 |
| Space          | `"spc"`                                 |
| Function keys  | `"f1"` … `"f12"`                        |
| Arrows         | `"up"`, `"down"`, `"left"`, `"right"`   |
| Home/End       | `"home"`, `"end"`                       |
| Page Up/Down   | `"pgup"`, `"pgdn"`                      |

Ctrl-C from gdb-style "halt the running program" is `dosbox_break`,
**not** a keystroke.

## Footguns

- **Sticky input buffer.** If `dosbox_type` was used and the resulting
  command is incomplete (no `\n`) or got rejected, the next `\n`
  commits whatever was already typed. Always start an interactive
  session with `dosbox_reset_input` (or `dosbox_restart`) if unsure of
  state.
- **Listener-up ≠ DOS-ready.** `dosbox_start` returns when the TCP
  listener is open, well before BIOS/DOS finishes booting. Always
  `dosbox_wait_for_text("Z:\\", timeout_s=15)` (or another expected
  ready signal) afterwards.
- **`dosbox_break` halts the *whole* guest.** While halted, no DOS
  timer ticks, no keyboard polling. Don't leave it halted across
  long pauses if downstream code expects timer or BIOS events.
- **Dynrec slowdown while breakpoints are armed.** The GDB stub forces
  the dynrec JIT down to the interpretive core whenever any
  breakpoint is set or `dosbox_step` is in flight. Performance recovers
  after `dosbox_clear_breakpoint` clears the last one.
- **Single-step is per-instruction, not per-statement.** A C-level
  source line typically maps to several x86 instructions; a single
  `dosbox_step` gets you only one.
- **Linear addresses inside segmented memory accesses.** When reading
  a far pointer out of guest RAM (segment word + offset word), the
  agent must compute `(seg << 4) + off` before passing it to
  `dosbox_read_memory`. The MCP doesn't know what kind of pointer was
  encoded.
- **Multiple connections aren't supported.** Don't run two MCP
  instances against the same DOSBox-X. The GDB stub only services one
  client at a time and behaviour is undefined under contention.

## Spawn vs attach: when to pick which

- **Spawn mode (`dosbox_start`)**: best for headless / scripted runs.
  The MCP owns the lifecycle — `dosbox_restart` gives a clean reset
  whenever needed. Default unless you have a reason otherwise.
- **Attach mode (`dosbox_attach`)**: best when:
  - You want the SDL window visible (you're watching the guest play
    out manually while the agent drives some of it).
  - You want to use the curses debugger TUI alongside the MCP — they
    don't conflict for read-only inspection.
  - You started DOSBox-X with a complex interactive workflow that you
    don't want the MCP to disrupt by killing/restarting.

  In attach mode, `dosbox_stop` and `dosbox_detach` only close the
  MCP's connections; they don't kill the DOSBox-X process.

## When to escalate beyond this skill

For protocol-level questions ("what RSP packets does the stub support
exactly?", "how does QMP encode mouse events?"), read the source of
truth: <https://github.com/lokkju/dosbox-x-remotedebug>, particularly
`docs/REMOTEDEBUG.md` and the integration tests under
`tests/integration/`.

For DOSBox-X behaviour proper (CPU types, video modes, save-state
semantics), the upstream is <https://github.com/joncampbell123/dosbox-x>
and its <https://dosbox-x.com/wiki>.

For deep RE work, pair this MCP with **Ghidra**: Ghidra's Debugger
module speaks gdb-remote, so it can attach to the same `gdbserver`
listener this MCP wraps. You then get static disassembly +
decompilation alongside live state, with the MCP available for
keystroke/screen automation.
