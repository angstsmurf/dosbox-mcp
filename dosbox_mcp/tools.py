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
                 conf_path: str | None = None) -> dict:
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

    No-op if a managed instance is already running with the SAME
    base conf. If running with a DIFFERENT conf, errors — use
    ``dosbox_restart(conf_path=...)`` or ``dosbox_stop`` then
    ``dosbox_start(conf_path=...)``. Errors if attached to an
    externally-managed instance — call ``dosbox_detach`` first.
    """
    try:
        cp = _parse_conf_path(conf_path)
    except FileNotFoundError as e:
        return _err(str(e))
    try:
        get_state().start(gdb_port=gdb_port, qmp_port=qmp_port, host=host,
                          conf_path=cp)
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


def dosbox_restart(conf_path: str | None = None) -> dict:
    """Kill DOSBox-X and start a fresh process.

    Useful when the DOS prompt has accumulated junk input from earlier
    interactions, to roll back to a clean state without using
    save-states, or to switch base conf between tasks.

    ``conf_path`` (optional): swap to a different conf on restart.
    None means "keep using whatever base conf was active before this
    restart, falling back to $DOSBOX_X_CONF if no instance was
    running."

    Errors if currently attached to an externally-managed instance.
    """
    try:
        cp = _parse_conf_path(conf_path)
    except FileNotFoundError as e:
        return _err(str(e))
    try:
        get_state().restart(conf_path=cp)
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
    To send Ctrl-C use ``key="c", modifiers=...`` — but this simple tool
    doesn't take modifiers; use ``dosbox_break`` for an interrupt.
    """
    try:
        get_state().qmp().key_press(key, hold_time=hold_ms / 1000.0)
    except QMPError as e:
        return _err(f"qmp key_press failed: {e}")
    return _ok(key=key)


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

def dosbox_screen() -> dict:
    """Return the 80x25 VGA text page as a single string with one row
    per line. Trailing whitespace stripped.

    Reads VGA memory at 0xB8000 via the GDB stub.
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
    dosbox_type, dosbox_press_key, dosbox_reset_input,
    dosbox_screen, dosbox_wait_for_text,
    dosbox_read_memory, dosbox_write_memory,
    dosbox_read_registers, dosbox_write_register,
    dosbox_break, dosbox_continue, dosbox_step,
    dosbox_set_breakpoint, dosbox_clear_breakpoint,
    dosbox_savestate, dosbox_loadstate,
]
