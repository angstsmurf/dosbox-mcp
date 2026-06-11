"""MCP tool functions exposed to the LLM.

Each function is a thin wrapper over the GDBClient / QMPClient in
dosbox_debug.py, plus a couple of higher-level helpers
(`wait_for_text`, `reset_input`) that don't have direct equivalents in
the underlying client.

Conventions:
- Addresses are passed as hex strings (e.g. "0xb8000") so they survive
  JSON serialisation cleanly. They are linear addresses; see the
  address-convention note in the README.
- Memory data is hex on the wire too (the LLM rarely wants raw bytes,
  and base64 round-trips less cleanly than hex).
- Exceptions become structured error replies. Tools never raise.
"""
from __future__ import annotations

import time
from typing import Any

from .state import DosboxNotConfigured, GDBError, QMPError, get_state

try:
    import capstone  # type: ignore
except ImportError:  # pragma: no cover - exercised only without the dep
    capstone = None


# Mapping from x86 register names (as the LLM is likely to use them) to
# the integer indices the lokkju GDBClient expects.
_REG_INDEX = {
    "eax": 0, "ecx": 1, "edx": 2, "ebx": 3,
    "esp": 4, "ebp": 5, "esi": 6, "edi": 7,
    "eip": 8, "eflags": 9,
    "cs": 10, "ss": 11, "ds": 12, "es": 13, "fs": 14, "gs": 15,
}


def _ok(**fields: Any) -> dict:
    return {"ok": True, **fields}


def _err(message: str, **fields: Any) -> dict:
    return {"ok": False, "error": message, **fields}


def _parse_addr(s: str) -> int:
    """Accept "0xb8000", "B8000", "0o17", "100", etc."""
    s = s.strip()
    return int(s, 0) if s.lower().startswith(("0x", "0o", "0b")) else int(s, 16)


def _parse_conf_path(s: str | None):
    """Resolve a conf path string. Returns None if the input is None.

    Raises FileNotFoundError (with a clear message) if the path
    doesn't exist — surface that to the LLM so it can fix the path
    rather than spawn DOSBox-X with a bad conf reference.
    """
    if s is None:
        return None
    import pathlib
    p = pathlib.Path(s).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"conf_path {p} does not exist")
    return p


# ============================================================ lifecycle

def dosbox_status() -> dict:
    """Return the current state of the DOSBox-X process and clients.

    Use this any time you're not sure whether DOSBox-X is running, or
    after errors to decide whether to ``dosbox_restart``.
    """
    return _ok(**get_state().status())


def dosbox_start(gdb_port: int = 2159, qmp_port: int = 4444,
                 host: str = "127.0.0.1",
                 conf_path: str | None = None,
                 visible: bool = False) -> dict:
    """Spawn DOSBox-X with the remote-debug servers enabled.

    Reads the binary path from $DOSBOX_X_BIN. The base conf used by
    DOSBox-X is, in order of precedence: ``conf_path`` argument >
    $DOSBOX_X_CONF env var > none. The MCP appends a [dosbox] block
    enabling gdbserver/qmpserver to whichever base it picks.

    Use ``conf_path`` to switch machine type / memsize / drives /
    autoexec on a per-task basis. Settings that are bound at boot
    (machine=, memsize=, video card, soundblaster IRQ/DMA, KEYB
    layout, etc.) can only be changed via a conf swap; mounts and
    cycle counts can also be changed at the prompt with DOS
    commands.

    ``visible`` (default False) controls whether DOSBox-X opens an
    SDL window. False = headless (SDL_VIDEODRIVER=dummy), the right
    default for automation. True opens a real window so a human can
    watch the guest run. Visible mode requires a display (e.g.
    ``$DISPLAY`` set on Linux); without one DOSBox-X will fail to
    init video. Either way, ``dosbox_screenshot`` works regardless.

    No-op if a managed instance is already running with the SAME
    parameters (conf + visible). If something differs, errors — use
    ``dosbox_restart`` to switch, or ``dosbox_stop`` then
    ``dosbox_start`` again. Errors if attached to an
    externally-managed instance — call ``dosbox_detach`` first.
    """
    try:
        cp = _parse_conf_path(conf_path)
    except FileNotFoundError as e:
        return _err(str(e))
    try:
        get_state().start(gdb_port=gdb_port, qmp_port=qmp_port, host=host,
                          conf_path=cp, visible=visible)
    except DosboxNotConfigured as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"start failed: {e}")
    return _ok(**get_state().status())


def dosbox_attach(host: str = "127.0.0.1",
                  gdb_port: int = 2159, qmp_port: int = 4444,
                  timeout_s: float = 5.0) -> dict:
    """Connect to a DOSBox-X instance you started yourself.

    Use this instead of ``dosbox_start`` when you have DOSBox-X
    already running (e.g. with the SDL window visible, or under the
    interactive curses debugger) and you want the MCP to drive it
    without taking over its lifecycle.

    The DOSBox-X process must be configured with gdbserver=true and
    qmpserver=true on the given ports.

    ``dosbox_stop`` will only disconnect, not kill the process. Use
    ``dosbox_detach`` for the same effect.
    """
    try:
        get_state().attach(host=host, gdb_port=gdb_port, qmp_port=qmp_port,
                           timeout_s=timeout_s)
    except Exception as e:
        return _err(f"attach failed: {e}")
    return _ok(**get_state().status())


def dosbox_detach() -> dict:
    """Drop client connections to an externally-managed instance,
    leaving the DOSBox-X process running.

    No-op if not currently attached. After detach, the next tool call
    will spawn its own DOSBox-X (unless you ``dosbox_attach`` again).
    """
    get_state().detach()
    return _ok()


def dosbox_stop() -> dict:
    """End the current session.

    For a spawned instance: kills the DOSBox-X process.
    For an attached (externally-managed) instance: just closes our
    client connections; the process keeps running.
    """
    get_state().stop()
    return _ok()


def dosbox_restart(conf_path: str | None = None,
                   visible: bool | None = None) -> dict:
    """Kill DOSBox-X and start a fresh process.

    Useful when the DOS prompt has accumulated junk input from earlier
    interactions, to roll back to a clean state without using
    save-states, to switch base conf between tasks, or to flip
    visibility on/off.

    ``conf_path`` (optional): swap to a different conf on restart.
    None means "keep the conf that was active before this restart,
    falling back to $DOSBOX_X_CONF if no instance was running."

    ``visible`` (optional): toggle window visibility on restart. None
    means "keep the current visibility, defaulting to False
    (headless) if no instance was running." Pass True to bring up an
    SDL window for the new spawn, False to go back to headless.

    Errors if currently attached to an externally-managed instance.
    """
    try:
        cp = _parse_conf_path(conf_path)
    except FileNotFoundError as e:
        return _err(str(e))
    try:
        get_state().restart(conf_path=cp, visible=visible)
    except Exception as e:
        return _err(f"restart failed: {e}")
    return _ok(**get_state().status())


# ================================================================ input

def dosbox_type(text: str, delay_ms: int = 50) -> dict:
    """Type a literal string at the keyboard. Use \\n for Enter.

    Special characters (digits, punctuation, shifted symbols, \\t) are
    handled. Don't expect this to type Unicode beyond the base US-ASCII
    range — DOS doesn't.
    """
    try:
        get_state().qmp().type_text(text, delay=delay_ms / 1000.0)
    except QMPError as e:
        return _err(f"qmp type_text failed: {e}")
    return _ok(typed=text)


def dosbox_press_key(key: str, hold_ms: int = 100) -> dict:
    """Send a single named keypress.

    Examples: "a", "ret" (Enter), "esc", "spc", "tab",
    "f1".."f12", "up", "down", "left", "right", "home", "end".

    For modifier combinations (Ctrl+F5, Alt+Enter, …) use
    ``dosbox_press_combo`` instead. For sending the GDB-level Ctrl-C
    that halts the guest CPU (not a guest-keyboard Ctrl+C),
    use ``dosbox_break``.
    """
    try:
        get_state().qmp().key_press(key, hold_time=hold_ms / 1000.0)
    except QMPError as e:
        return _err(f"qmp key_press failed: {e}")
    return _ok(key=key)


def dosbox_press_combo(keys: list[str], hold_ms: int = 100) -> dict:
    """Press multiple keys simultaneously (modifier combinations).

    Each name in ``keys`` is pressed *down* in the given order, then
    held for ``hold_ms``, then released in reverse order. For
    standard combos put modifiers first:

        dosbox_press_combo(["ctrl", "f5"])         # screenshot
        dosbox_press_combo(["alt", "ret"])         # toggle fullscreen
        dosbox_press_combo(["ctrl", "alt", "del"]) # warm reboot
        dosbox_press_combo(["ctrl", "c"])          # guest-side Ctrl+C
                                                   # (input to the running
                                                   # DOS program; NOT the
                                                   # CPU-halt — for that
                                                   # use dosbox_break)

    Key names match ``dosbox_press_key``: ``ctrl``, ``alt``, ``shift``,
    ``ret``, ``esc``, ``f1``..``f12``, etc., plus single letters.
    """
    if not keys:
        return _err("keys must be a non-empty list")
    qmp = get_state().qmp()
    pressed: list[str] = []
    try:
        for k in keys:
            qmp.key_down(k)
            pressed.append(k)
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        for k in reversed(pressed):
            qmp.key_up(k)
        pressed.clear()
    except QMPError as e:
        # Best-effort cleanup: release any keys we managed to press
        # before the failure, so the keyboard isn't left with stuck
        # modifiers.
        for k in reversed(pressed):
            try:
                qmp.key_up(k)
            except QMPError:
                pass
        return _err(f"qmp combo failed: {e}")
    return _ok(combo=keys)


def dosbox_reset_input() -> dict:
    """Clear any half-typed line at the DOS prompt.

    Sends Esc then Enter, so whatever was typed is discarded and the
    user gets a fresh prompt. Use this at the start of an interaction
    if you're not sure the prompt is in a clean state.
    """
    try:
        qmp = get_state().qmp()
        qmp.key_press("esc", hold_time=0.05)
        qmp.key_press("ret", hold_time=0.05)
    except QMPError as e:
        return _err(f"qmp reset_input failed: {e}")
    return _ok()


# =================================================== screen / waiting

def dosbox_screenshot(path: str | None = None) -> dict:
    """Capture a PNG screenshot of the DOSBox-X framebuffer.

    Works in any video mode — text *and* graphics. Use this (not
    ``dosbox_screen``) when the guest is in a graphical mode (e.g.
    Windows installer, a game, mode 13h, SVGA modes).

    ``path``: where to write the PNG. If omitted, writes to a temp
    file under ``$TMPDIR`` (Linux: typically ``/tmp/``). The reply
    always returns the path the file landed at, plus the byte size.

    The agent can read the resulting file with Claude Code's ``Read``
    tool to view the image.
    """
    import tempfile
    qmp_args: dict[str, Any] = {}
    if path is None:
        f = tempfile.NamedTemporaryFile(
            prefix="dosbox-screenshot-", suffix=".png", delete=False)
        f.close()
        out_path = f.name
    else:
        import pathlib
        out_path = str(pathlib.Path(path).expanduser().resolve())
    qmp_args["file"] = out_path
    try:
        result = get_state().qmp()._send_command("screendump", qmp_args)
    except QMPError as e:
        return _err(f"qmp screendump failed: {e}")
    ret = result.get("return", {}) if isinstance(result, dict) else {}
    if "error" in result:
        # QMP returned an error response
        return _err(f"screendump failed: {result['error']}")
    return _ok(path=out_path,
               size=ret.get("size"),
               format=ret.get("format", "png"))


def dosbox_screen() -> dict:
    """Return the 80x25 VGA text page as a single string with one row
    per line. Trailing whitespace stripped.

    Reads VGA memory at 0xB8000 via the GDB stub. Text mode only —
    use ``dosbox_screenshot`` for graphical modes.
    """
    try:
        rows = get_state().gdb().screen_dump(width=80, height=25)
    except GDBError as e:
        return _err(f"gdb screen_dump failed: {e}")
    text = "\n".join(row.rstrip() for row in rows)
    return _ok(screen=text)


def dosbox_wait_for_text(needle: str, timeout_s: float = 10.0,
                         poll_interval_s: float = 0.2) -> dict:
    """Poll the screen until ``needle`` appears (or ``timeout_s`` passes).

    Useful for waiting for a DOS prompt, command output, error message,
    etc. Returns ``found=true`` plus the row index where it was found,
    or ``found=false`` on timeout.
    """
    deadline = time.monotonic() + timeout_s
    last_screen = ""
    while time.monotonic() < deadline:
        try:
            rows = get_state().gdb().screen_dump(width=80, height=25)
        except GDBError as e:
            return _err(f"gdb screen_dump failed: {e}")
        for i, row in enumerate(rows):
            if needle in row:
                return _ok(found=True, row=i, line=row.rstrip())
        last_screen = "\n".join(r.rstrip() for r in rows)
        time.sleep(poll_interval_s)
    return _ok(found=False, last_screen=last_screen)


# =============================================================== memory

def dosbox_read_memory(address: str, length: int) -> dict:
    """Read ``length`` bytes from linear ``address``. Returns hex.

    ``address`` is a hex string ("0xb8000"). Linear means post-
    segmentation: real-mode `(CS<<4)+IP`, prot-mode descriptor base +
    offset. See README "Address convention" if unsure.
    """
    try:
        addr = _parse_addr(address)
    except ValueError as e:
        return _err(f"bad address {address!r}: {e}")
    if length <= 0 or length > 65536:
        return _err(f"length {length} out of range (1..65536)")
    try:
        data = get_state().gdb().read_memory(addr, length)
    except GDBError as e:
        return _err(f"gdb read_memory failed: {e}")
    return _ok(address=hex(addr), length=length, hex=data.hex())


def dosbox_write_memory(address: str, hex_data: str) -> dict:
    """Write hex-encoded bytes to linear ``address``. Returns the
    number of bytes written. Routes through the dynrec
    self-modifying-code invalidation path so live patching works.
    """
    try:
        addr = _parse_addr(address)
    except ValueError as e:
        return _err(f"bad address {address!r}: {e}")
    try:
        data = bytes.fromhex(hex_data)
    except ValueError as e:
        return _err(f"bad hex: {e}")
    try:
        get_state().gdb().write_memory(addr, data)
    except GDBError as e:
        return _err(f"gdb write_memory failed: {e}")
    return _ok(address=hex(addr), bytes_written=len(data))


# ============================================================ registers

def dosbox_read_registers() -> dict:
    """Return all 16 i386 registers as a dict.

    Note: ``eip`` is the linear program counter (``cs<<4 + ip`` in real
    mode), not the raw 16-bit IP. ``cs``/``ss``/``ds``/``es``/``fs``/``gs``
    are selector values (real-mode = paragraph).
    """
    try:
        regs = get_state().gdb().read_registers()
    except GDBError as e:
        return _err(f"gdb read_registers failed: {e}")
    out = {name: int(regs[name]) for name in _REG_INDEX}
    return _ok(registers=out)


def dosbox_write_register(name: str, value: str) -> dict:
    """Write a single register. ``value`` is a hex string.

    Uses the GDB RSP ``P`` packet (write one register by index). The
    register-name → index map matches the i386 layout the lokkju stub
    advertises.
    """
    name = name.lower()
    if name not in _REG_INDEX:
        return _err(f"unknown register {name!r}; "
                    f"valid: {sorted(_REG_INDEX)}")
    try:
        v = _parse_addr(value)
    except ValueError as e:
        return _err(f"bad value {value!r}: {e}")
    # P n=v with v as little-endian 4-byte hex.
    hex_value = int.to_bytes(v & 0xffffffff, 4, "little").hex()
    try:
        reply = get_state().gdb()._send_packet(
            f"P{_REG_INDEX[name]:x}={hex_value}")
    except GDBError as e:
        return _err(f"gdb P packet failed: {e}")
    if reply != "OK":
        return _err(f"gdb refused write: {reply}")
    return _ok(register=name, value=hex(v))


# ========================================================= disassembly

# Longest possible x86 instruction is 15 bytes; we over-read by this
# factor of `count` so capstone always has enough bytes to decode the
# requested number of instructions even if they're all maximal length.
_MAX_INSN_LEN = 15


def dosbox_disassemble(address: str | None = None, count: int = 16,
                       bits: int = 16) -> dict:
    """Disassemble guest instructions starting at a linear address.

    Reads the bytes over the GDB stub (same path as
    ``dosbox_read_memory``) and decodes them with Capstone. This is
    disassembly only — for decompilation, dump the bytes and feed them
    to Ghidra.

    ``address``: hex string ("0x1234"). If omitted, disassembles from
    the current program counter (linear ``eip``).

    ``count``: number of instructions to decode (1..256, default 16).

    ``bits``: CPU decode mode. 16 (default) for plain real-mode DOS;
    32 for a protected-mode DOS extender (DOS/4GW etc.). This is *not*
    auto-detected — pick the right one for the program. Decoding 16-bit
    code as 32 (or vice versa) yields plausible-looking garbage.

    Returns a list of ``{addr, bytes, mnemonic, op_str, size}`` dicts,
    one per instruction, plus the ``end`` address (first byte after the
    last decoded instruction) so a follow-up call can continue.
    """
    if capstone is None:
        return _err("capstone not installed; add 'capstone>=5.0' to the "
                    "dosbox-mcp environment and reinstall")
    if bits not in (16, 32):
        return _err(f"bits must be 16 or 32, got {bits}")
    if count <= 0 or count > 256:
        return _err(f"count {count} out of range (1..256)")

    st = get_state()
    try:
        if address is None:
            regs = st.gdb().read_registers()
            addr = int(regs["eip"])
        else:
            addr = _parse_addr(address)
    except ValueError as e:
        return _err(f"bad address {address!r}: {e}")
    except GDBError as e:
        return _err(f"gdb read_registers failed: {e}")

    n_bytes = count * _MAX_INSN_LEN
    try:
        data = st.gdb().read_memory(addr, n_bytes)
    except GDBError as e:
        return _err(f"gdb read_memory failed: {e}")

    mode = capstone.CS_MODE_16 if bits == 16 else capstone.CS_MODE_32
    md = capstone.Cs(capstone.CS_ARCH_X86, mode)
    insns = []
    for insn in md.disasm(data, addr):
        if len(insns) >= count:
            break
        insns.append({
            "addr": hex(insn.address),
            "bytes": insn.bytes.hex(),
            "mnemonic": insn.mnemonic,
            "op_str": insn.op_str,
            "size": insn.size,
        })
    end = addr + sum(i["size"] for i in insns)
    return _ok(bits=bits, count=len(insns), end=hex(end), insns=insns)


# ============================================================ execution

def dosbox_break() -> dict:
    """Halt CPU execution. Equivalent to gdb's Ctrl-C.

    After this returns the CPU is paused; subsequent register/memory
    reads see the halted state. Resume with ``dosbox_continue``.
    """
    try:
        reply = get_state().gdb().halt()
    except GDBError as e:
        return _err(f"gdb halt failed: {e}")
    return _ok(stop_reply=reply)


def dosbox_continue() -> dict:
    """Resume execution from the current state.

    Returns immediately. The CPU runs until the next breakpoint, halt,
    or external event.
    """
    try:
        get_state().gdb().continue_()
    except GDBError as e:
        return _err(f"gdb continue failed: {e}")
    return _ok()


def dosbox_step() -> dict:
    """Execute exactly one instruction, then halt."""
    try:
        reply = get_state().gdb().step()
    except GDBError as e:
        return _err(f"gdb step failed: {e}")
    return _ok(stop_reply=reply)


def dosbox_set_breakpoint(address: str) -> dict:
    """Set a software breakpoint at linear ``address``.

    Stays armed until cleared. CPU halts and the next ``dosbox_step``
    or ``dosbox_continue`` will skip past the bp address itself before
    re-checking (so you don't immediately re-trigger).
    """
    try:
        addr = _parse_addr(address)
    except ValueError as e:
        return _err(f"bad address {address!r}: {e}")
    try:
        get_state().gdb().set_breakpoint(addr)
    except GDBError as e:
        return _err(f"gdb set_breakpoint failed: {e}")
    return _ok(address=hex(addr))


def dosbox_clear_breakpoint(address: str) -> dict:
    """Remove a previously-set software breakpoint."""
    try:
        addr = _parse_addr(address)
    except ValueError as e:
        return _err(f"bad address {address!r}: {e}")
    try:
        get_state().gdb().remove_breakpoint(addr)
    except GDBError as e:
        return _err(f"gdb remove_breakpoint failed: {e}")
    return _ok(address=hex(addr))


# ============================================================== state

def dosbox_savestate(slot: int = 1) -> dict:
    """Save the entire emulator state (CPU, memory, hardware) to a slot.

    Slots are numbered 1..100. Use ``dosbox_loadstate`` to restore.
    """
    if not 1 <= slot <= 100:
        return _err(f"slot {slot} out of range (1..100)")
    try:
        get_state().qmp()._send_command("savestate", {"slot": slot})
    except QMPError as e:
        return _err(f"qmp savestate failed: {e}")
    return _ok(slot=slot)


def dosbox_loadstate(slot: int = 1) -> dict:
    """Restore emulator state from a previously-saved slot."""
    if not 1 <= slot <= 100:
        return _err(f"slot {slot} out of range (1..100)")
    try:
        get_state().qmp()._send_command("loadstate", {"slot": slot})
    except QMPError as e:
        return _err(f"qmp loadstate failed: {e}")
    return _ok(slot=slot)


# Convenience: list of all callables, used by server.py to register them.
ALL_TOOLS = [
    dosbox_status,
    dosbox_start, dosbox_attach, dosbox_detach,
    dosbox_stop, dosbox_restart,
    dosbox_type, dosbox_press_key, dosbox_press_combo, dosbox_reset_input,
    dosbox_screen, dosbox_screenshot, dosbox_wait_for_text,
    dosbox_read_memory, dosbox_write_memory,
    dosbox_read_registers, dosbox_write_register,
    dosbox_disassemble,
    dosbox_break, dosbox_continue, dosbox_step,
    dosbox_set_breakpoint, dosbox_clear_breakpoint,
    dosbox_savestate, dosbox_loadstate,
]
