"""Process and connection management for the DOSBox-X MCP server.

Owns:
- The DOSBox-X subprocess (spawn-on-demand from $DOSBOX_X_BIN, given $DOSBOX_X_CONF).
  Or, when attach() is used, an externally-managed instance that we don't kill.
- The GDB and QMP client connections (lazy; reconnect on drop).

Idea: the MCP tool functions never deal with sockets or subprocesses directly.
They go through `state.gdb` / `state.qmp`, which auto-spawn DOSBox-X and
auto-connect on first use (unless attach() was called first, in which case
they only auto-connect).
"""
from __future__ import annotations

import importlib
import os
import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

# Path-import the lokkju Python client library (`dosbox_debug.py`). The
# directory holding it must be supplied via $DOSBOX_DEBUG_PY_DIR. There
# is no fallback — the file's location is part of the user's checkout
# layout and not something we should guess.

_DEBUG_PY_DIR_ENV = "DOSBOX_DEBUG_PY_DIR"
_BINARY_ENV = "DOSBOX_X_BIN"
_CONF_ENV = "DOSBOX_X_CONF"


class DosboxNotConfigured(RuntimeError):
    pass


def _import_dosbox_debug():
    """Import `dosbox_debug` from the directory pointed at by
    $DOSBOX_DEBUG_PY_DIR, raising DosboxNotConfigured if the module
    can't be located. Re-importable; cached after first success.
    """
    if "dosbox_debug" in sys.modules:
        return sys.modules["dosbox_debug"]
    raw = os.environ.get(_DEBUG_PY_DIR_ENV)
    if not raw:
        raise DosboxNotConfigured(
            f"${_DEBUG_PY_DIR_ENV} is unset. Point it at the directory "
            "containing `dosbox_debug.py` from "
            "https://github.com/lokkju/dosbox-x-remotedebug "
            "(usually `tests/integration/`).")
    p = pathlib.Path(raw).expanduser().resolve()
    if not (p / "dosbox_debug.py").exists():
        raise DosboxNotConfigured(
            f"${_DEBUG_PY_DIR_ENV}={p} does not contain dosbox_debug.py")
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
    return importlib.import_module("dosbox_debug")


class DosboxState:
    """Singleton-ish state for the running MCP session."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._log_path: pathlib.Path | None = None
        self._externally_managed: bool = False
        self._gdb: Any = None
        self._qmp: Any = None
        self._gdb_port: int = 2159
        self._qmp_port: int = 4444
        self._host: str = "127.0.0.1"
        # Last conf and visibility flag used by start(), so callers
        # can observe via status() and so dispatch can detect
        # mismatches.
        self._active_conf: pathlib.Path | None = None
        self._active_visible: bool | None = None

    # ----------------------------------------------------------- config

    @property
    def binary(self) -> pathlib.Path | None:
        raw = os.environ.get(_BINARY_ENV)
        return pathlib.Path(raw).expanduser() if raw else None

    @property
    def base_conf(self) -> pathlib.Path | None:
        raw = os.environ.get(_CONF_ENV)
        return pathlib.Path(raw).expanduser() if raw else None

    # ----------------------------------------------------------- status

    @property
    def is_running(self) -> bool:
        """True if there's a DOSBox-X listener we can talk to.

        For spawned instances: process must be alive AND ports answer.
        For externally-managed instances: ports must answer.
        """
        if self._externally_managed:
            return self._port_open(self._gdb_port) and self._port_open(self._qmp_port)
        return self._proc is not None and self._proc.poll() is None

    @property
    def is_externally_managed(self) -> bool:
        return self._externally_managed

    def status(self) -> dict:
        return {
            "running": self.is_running,
            "host": self._host,
            "gdb_port": self._gdb_port,
            "qmp_port": self._qmp_port,
            "gdb_connected": self._gdb is not None,
            "qmp_connected": self._qmp is not None,
            "binary": str(self.binary) if self.binary else None,
            "base_conf": str(self.base_conf) if self.base_conf else None,
            "active_conf": (str(self._active_conf)
                            if self._active_conf else None),
            "active_visible": self._active_visible,
            "log": str(self._log_path) if self._log_path else None,
            "externally_managed": self._externally_managed,
        }

    # --------------------------------------------------------- lifecycle

    def start(self, gdb_port: int | None = None, qmp_port: int | None = None,
              host: str | None = None,
              conf_path: pathlib.Path | None = None,
              visible: bool = False) -> None:
        """Spawn DOSBox-X with the remote-debug servers enabled.

        Reads $DOSBOX_X_BIN (required). The base conf is, in order of
        precedence: ``conf_path`` argument > $DOSBOX_X_CONF env var >
        none (DOSBox-X built-in defaults only).

        ``visible`` (default False) controls whether DOSBox-X opens a
        real SDL window. False (the default) forces
        ``SDL_VIDEODRIVER=dummy`` / ``SDL_AUDIODRIVER=dummy`` —
        headless mode, suitable for CI and automation. True clears
        ``dummy`` from the spawn environment so SDL uses whatever real
        driver is available (x11/wayland on Linux). Visible mode
        requires ``$DISPLAY`` (or wayland equivalent); DOSBox-X will
        fail to init video otherwise.

        No-op if a managed instance is already running with the SAME
        base conf AND visibility. If a parameter differs, raises —
        caller must stop()/restart() to switch. Errors if an external
        instance is currently attached — call detach() first.
        """
        if self._externally_managed:
            raise RuntimeError(
                "currently attached to an externally-managed instance; "
                "detach first or use restart()")

        # Resolve the conf the caller wants for this start().
        wanted_conf = conf_path if conf_path is not None else self.base_conf
        if wanted_conf is not None:
            wanted_conf = wanted_conf.expanduser().resolve()
            if not wanted_conf.exists():
                raise DosboxNotConfigured(
                    f"conf_path {wanted_conf} does not exist")

        if self.is_running:
            if (wanted_conf == self._active_conf
                    and visible == self._active_visible):
                return
            mismatch = []
            if wanted_conf != self._active_conf:
                mismatch.append(
                    f"conf {self._active_conf!r} → {wanted_conf!r}")
            if visible != self._active_visible:
                mismatch.append(
                    f"visible {self._active_visible} → {visible}")
            raise RuntimeError(
                "DOSBox-X is already running with different parameters "
                f"({', '.join(mismatch)}); call dosbox_stop or "
                "dosbox_restart with the new parameters to switch.")

        if gdb_port is not None:
            self._gdb_port = gdb_port
        if qmp_port is not None:
            self._qmp_port = qmp_port
        if host is not None:
            self._host = host

        binary = self.binary
        if binary is None:
            raise DosboxNotConfigured(
                f"${_BINARY_ENV} is unset. Point it at the dosbox-x binary "
                "(see https://github.com/lokkju/dosbox-x-remotedebug for "
                "build instructions).")
        if not binary.exists():
            raise DosboxNotConfigured(
                f"${_BINARY_ENV}={binary} does not exist.")

        # Eagerly verify dosbox_debug.py is importable before we spawn,
        # so we surface the misconfiguration early.
        _import_dosbox_debug()

        env = os.environ.copy()
        if visible:
            # Clear inherited 'dummy' so SDL falls back to the real
            # driver (x11/wayland). Preserve any other value the user
            # has set (e.g. SDL_VIDEODRIVER=wayland).
            if env.get("SDL_VIDEODRIVER") == "dummy":
                env.pop("SDL_VIDEODRIVER")
            if env.get("SDL_AUDIODRIVER") == "dummy":
                env.pop("SDL_AUDIODRIVER")
        else:
            # Headless: force dummy regardless of what the parent env
            # has. This is the default and matches how previous
            # versions of this MCP behaved.
            env["SDL_VIDEODRIVER"] = "dummy"
            env["SDL_AUDIODRIVER"] = "dummy"

        log = tempfile.NamedTemporaryFile(
            prefix="dosbox-x-mcp-", suffix=".log", delete=False, mode="w+b")
        self._log_path = pathlib.Path(log.name)

        conf = self._compose_conf(override=wanted_conf)
        self._active_conf = wanted_conf
        self._active_visible = visible

        self._proc = subprocess.Popen(
            [str(binary), "-conf", str(conf)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            preexec_fn=os.setsid,  # group-kill on SIGTERM
        )

        self._wait_for_listeners(timeout_s=30.0, source="spawned")

    def attach(self, host: str = "127.0.0.1",
               gdb_port: int = 2159, qmp_port: int = 4444,
               timeout_s: float = 5.0) -> None:
        """Bind to a DOSBox-X instance you started yourself.

        We don't spawn anything and we won't kill it on stop()/exit.
        Both servers must already be listening.

        Use case: you have DOSBox-X running interactively (with the SDL
        window visible, or under the curses debugger), and you want the
        MCP to drive it without taking over its lifecycle.
        """
        if self.is_running and not self._externally_managed:
            raise RuntimeError(
                "currently managing a spawned instance; stop() first")

        self._host = host
        self._gdb_port = gdb_port
        self._qmp_port = qmp_port
        self._externally_managed = True
        # Drop any stale connections from a previous attach.
        self._close_clients()

        # Confirm both ports answer; we don't want surprises later.
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._port_open(gdb_port) and self._port_open(qmp_port):
                return
            time.sleep(0.1)
        self._externally_managed = False
        raise RuntimeError(
            f"no listener on {host}:{gdb_port} (gdb) and/or "
            f"{host}:{qmp_port} (qmp) within {timeout_s}s. "
            "Is DOSBox-X running with gdbserver=true / qmpserver=true?")

    def detach(self) -> None:
        """Drop the connections to an externally-managed instance.

        No-op if not currently attached. Does not stop the DOSBox-X
        process — it keeps running and you can re-attach later.
        """
        if not self._externally_managed:
            return
        self._close_clients()
        self._externally_managed = False

    def stop(self) -> None:
        """End the current session.

        - If we spawned DOSBox-X: kill it (SIGTERM, escalating to SIGKILL).
        - If attached externally: just close our connections; leave the
          process alone.
        """
        self._close_clients()
        if self._externally_managed:
            self._externally_managed = False
            return
        if self._proc is not None and self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                    self._proc.wait(timeout=3)
            except ProcessLookupError:
                pass
        self._proc = None
        self._active_conf = None
        self._active_visible = None

    def restart(self, conf_path: pathlib.Path | None = None,
                visible: bool | None = None) -> None:
        """Kill DOSBox-X and start a fresh process. Errors if attached
        to an externally-managed instance.

        ``conf_path`` lets the caller switch to a different base conf
        on restart. None means "use the one currently active, or fall
        back to $DOSBOX_X_CONF if no instance was running."

        ``visible`` lets the caller toggle window visibility on
        restart. None means "use the one currently active, or False
        (headless) if no instance was running."
        """
        if self._externally_managed:
            raise RuntimeError(
                "cannot restart an externally-managed instance; "
                "detach() and then start() if you want to take over "
                "the lifecycle, or restart it yourself")
        # Defaults: keep currently-active values if any.
        if conf_path is None:
            conf_path = self._active_conf
        if visible is None:
            visible = bool(self._active_visible) if self._active_visible is not None else False
        self.stop()
        self.start(conf_path=conf_path, visible=visible)

    # ---------------------------------------------------------- clients

    def gdb(self):
        """Return a connected GDBClient. Auto-starts DOSBox-X if no
        instance is running and we're not in attach mode."""
        if not self.is_running and not self._externally_managed:
            self.start()
        if self._gdb is None:
            mod = _import_dosbox_debug()
            self._gdb = mod.GDBClient(host=self._host, port=self._gdb_port,
                                      timeout=5.0)
            self._gdb.connect()
        return self._gdb

    def qmp(self):
        if not self.is_running and not self._externally_managed:
            self.start()
        if self._qmp is None:
            mod = _import_dosbox_debug()
            self._qmp = mod.QMPClient(host=self._host, port=self._qmp_port,
                                      timeout=5.0)
            self._qmp.connect()
        return self._qmp

    def _close_clients(self) -> None:
        if self._gdb is not None:
            try:
                self._gdb.close()
            except Exception:
                pass
            self._gdb = None
        if self._qmp is not None:
            try:
                self._qmp.close()
            except Exception:
                pass
            self._qmp = None

    # ----------------------------------------------------------- helpers

    def _compose_conf(self, override: pathlib.Path | None = None) -> pathlib.Path:
        """Build the temp conf we hand DOSBox-X via -conf.

        If ``override`` is given (per-call conf_path argument from the
        caller), use it as the base. Otherwise fall back to the
        $DOSBOX_X_CONF env var (``self.base_conf``). Either way, our
        ``[dosbox]`` block enabling the gdbserver/qmpserver is
        appended last so it wins over anything in the base.
        """
        base = override if override is not None else self.base_conf
        out = tempfile.NamedTemporaryFile(
            prefix="dosbox-x-mcp-", suffix=".conf",
            delete=False, mode="w")
        if base is not None and base.exists():
            out.write(base.read_text())
            out.write("\n")
        # Server override block. DOSBox-X's conf parser is happy with
        # multiple [dosbox] sections; later wins.
        out.write("[dosbox]\n")
        out.write("gdbserver = true\n")
        out.write(f"gdbserver port = {self._gdb_port}\n")
        out.write("qmpserver = true\n")
        out.write(f"qmpserver port = {self._qmp_port}\n")
        # Suppress the "Are you sure you want to quit?" dialog that
        # DOSBox-X otherwise raises when we terminate it via SIGTERM
        # while a DOS program is running — it blocks our headless
        # shutdown waiting for a click. CheckQuit() returns immediately
        # when this is "false". (Section is [dosbox]; see sdlmain.cpp.)
        out.write("quit warning = false\n")
        out.close()
        return pathlib.Path(out.name)

    def _wait_for_listeners(self, timeout_s: float, source: str) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                tail = self._tail_log()
                raise RuntimeError(
                    f"DOSBox-X exited prematurely (rc={self._proc.returncode}). "
                    f"Log tail:\n{tail}")
            if self._port_open(self._gdb_port) and self._port_open(self._qmp_port):
                return
            time.sleep(0.1)
        tail = self._tail_log()
        raise TimeoutError(
            f"{source} DOSBox-X did not open both listeners within {timeout_s}s. "
            f"Log tail:\n{tail}")

    def _port_open(self, port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            try:
                s.connect((self._host, port))
            except OSError:
                return False
            return True

    def _tail_log(self, n: int = 4000) -> str:
        if self._log_path is None:
            return "<no log>"
        try:
            data = self._log_path.read_bytes()
        except OSError:
            return "<no log>"
        return data[-n:].decode("utf-8", errors="replace")


# Lazy-import error types from dosbox_debug, but only when needed.
def _exc_types():
    mod = _import_dosbox_debug()
    return mod.GDBError, mod.QMPError


# Re-export at module level for `from .state import GDBError, QMPError`.
class _LazyError:
    """Pretend to be the dosbox_debug error class for `except`. Resolves
    on first attribute access."""
    def __init__(self, name: str):
        self._name = name
        self._cls: type | None = None

    def _resolve(self) -> type:
        if self._cls is None:
            mod = _import_dosbox_debug()
            self._cls = getattr(mod, self._name)
        return self._cls

    def __instancecheck__(self, obj):
        return isinstance(obj, self._resolve())

    def __subclasscheck__(self, sub):
        return issubclass(sub, self._resolve())

    def __call__(self, *a, **kw):
        return self._resolve()(*a, **kw)


# Resolve eagerly when first imported in a successfully-configured env;
# fall back to RuntimeError-equivalent placeholders otherwise.
try:
    _mod = _import_dosbox_debug()
    GDBError = _mod.GDBError  # type: ignore
    QMPError = _mod.QMPError  # type: ignore
except DosboxNotConfigured:
    # Tools will surface a clear error on first use; for `except`
    # statements imported at module load we provide harmless
    # placeholders.
    class GDBError(Exception):  # type: ignore
        pass

    class QMPError(Exception):  # type: ignore
        pass


# Module-level singleton used by the tools module.
_state = DosboxState()


def get_state() -> DosboxState:
    return _state


__all__ = [
    "DosboxState",
    "DosboxNotConfigured",
    "GDBError",
    "QMPError",
    "get_state",
]
