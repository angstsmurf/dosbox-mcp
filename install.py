#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Install dosbox-mcp into the user's Claude Code environment.

Two things get installed:

1. The companion skill at ``skills/dosbox/`` → ``~/.claude/skills/dosbox``
   (a symlink, so subsequent edits to the skill take effect immediately).
   Skills live at the user level — they are not affected by ``--scope``.

2. The MCP server entry under ``mcpServers.dosbox``, in one of two
   places depending on ``--scope``:

   - ``--scope local`` (default): under
     ``projects[<project-dir>].mcpServers`` in ``~/.claude.json``.
     The MCP is available only when Claude Code is running inside
     ``<project-dir>``. Equivalent to ``claude mcp add`` (the CLI's
     default scope is local).
   - ``--scope user``: under top-level ``mcpServers`` in
     ``~/.claude.json``. The MCP is available in every directory.
     Equivalent to ``claude mcp add --scope user``.

   ``<project-dir>`` defaults to ``$PWD`` (the directory you ran the
   installer from), and can be overridden with ``--project-dir PATH``.

In either case, all other keys in ``~/.claude.json`` (project history,
other MCP entries, etc.) are preserved verbatim.

The script is **re-entrant**: every step is idempotent. Running it
twice in a row reports "already up to date" on the second pass.

Auto-detection of the dosbox-x-remotedebug checkout (clone of
https://github.com/lokkju/dosbox-x-remotedebug):

- Checked locations, in order:
    * sibling of this repo (``../dosbox-x-remotedebug``)
    * ``~/dosbox-x-remotedebug``
    * ``~/code/dosbox-x-remotedebug``
    * ``~/src/dosbox-x-remotedebug``
    * ``~/projects/dosbox-x-remotedebug``
    * ``~/dev/dosbox-x-remotedebug``
- If found, the user confirms or overrides interactively.
- Otherwise the user is prompted for a path.
- Override or fully non-interactive use: ``--remotedebug-dir PATH``.

Other flags::

    --scope {local,user}  where to register the MCP server (default: local)
    --project-dir PATH    project directory for --scope local
                          (default: $PWD); ignored for --scope user
    --conf PATH           pin DOSBOX_X_CONF (path to a base dosbox.conf)
    --no-skill            skip the skill install
    --no-mcp              skip the MCP server install
    --dry-run             show what would change, change nothing
    --yes                 don't prompt; accept the auto-detected path
                          (errors out if no candidate was found)
    --uninstall           remove what was installed (skill symlink and
                          the mcpServers.dosbox entry from the chosen
                          scope); leaves everything else alone.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sys
import tempfile
from typing import Any


REPO_ROOT = pathlib.Path(__file__).resolve().parent
SKILL_SOURCE = REPO_ROOT / "skills" / "dosbox"
CLAUDE_DIR = pathlib.Path.home() / ".claude"
SKILLS_DIR = CLAUDE_DIR / "skills"
SKILL_DEST = SKILLS_DIR / "dosbox"

# Claude Code MCP user scope lives at the top-level `mcpServers` key
# in ~/.claude.json (NOT ~/.claude/settings.json — that file is for
# permissions/hooks/etc. and its mcpServers block is ignored by the
# MCP client). See `claude mcp add --scope user` docs.
MCP_CONFIG_PATH = pathlib.Path.home() / ".claude.json"

# Search list for auto-detection. Most specific first.
_DETECT_CANDIDATES: list[pathlib.Path] = [
    REPO_ROOT.parent / "dosbox-x-remotedebug",
    pathlib.Path.home() / "dosbox-x-remotedebug",
    pathlib.Path.home() / "code" / "dosbox-x-remotedebug",
    pathlib.Path.home() / "src" / "dosbox-x-remotedebug",
    pathlib.Path.home() / "projects" / "dosbox-x-remotedebug",
    pathlib.Path.home() / "dev" / "dosbox-x-remotedebug",
]


# --------------------------------------------------------------- terminal

class _Out:
    """Tiny printer that prefixes lines so the install transcript is
    easy to scan. ``info``, ``ok``, ``warn``, ``change``, ``noop``, ``err``."""

    @staticmethod
    def info(msg: str) -> None:    print(f"     {msg}")
    @staticmethod
    def ok(msg: str) -> None:      print(f"  ✓  {msg}")
    @staticmethod
    def change(msg: str) -> None:  print(f"  ✚  {msg}")
    @staticmethod
    def noop(msg: str) -> None:    print(f"  =  {msg}")
    @staticmethod
    def warn(msg: str) -> None:    print(f"  !  {msg}", file=sys.stderr)
    @staticmethod
    def err(msg: str) -> None:     print(f"  ✗  {msg}", file=sys.stderr)


# ------------------------------------------------- detection / validation

def _validate_remotedebug_dir(p: pathlib.Path) -> tuple[bool, str]:
    """Return (ok, reason). reason is empty when ok."""
    if not p.exists():
        return False, "directory does not exist"
    if not p.is_dir():
        return False, "not a directory"
    binary = p / "src" / "dosbox-x"
    debug_py = p / "tests" / "integration" / "dosbox_debug.py"
    if not debug_py.exists():
        return False, (
            f"missing tests/integration/dosbox_debug.py — does this clone "
            "match https://github.com/lokkju/dosbox-x-remotedebug?")
    if not binary.exists():
        return False, (
            "src/dosbox-x is not built. Run "
            "`./build-debug --enable-remotedebug` in the checkout first.")
    if not os.access(binary, os.X_OK):
        return False, "src/dosbox-x is not executable"
    return True, ""


def _detect_remotedebug() -> pathlib.Path | None:
    for cand in _DETECT_CANDIDATES:
        ok, _ = _validate_remotedebug_dir(cand)
        if ok:
            return cand.resolve()
    return None


def _resolve_remotedebug(args: argparse.Namespace) -> pathlib.Path:
    """Figure out the remotedebug dir using the configured precedence."""
    if args.remotedebug_dir:
        p = pathlib.Path(args.remotedebug_dir).expanduser().resolve()
        ok, why = _validate_remotedebug_dir(p)
        if not ok:
            _Out.err(f"--remotedebug-dir={p}: {why}")
            sys.exit(2)
        return p

    auto = _detect_remotedebug()

    if args.yes:
        if auto is None:
            _Out.err("--yes specified but auto-detection found no "
                     "dosbox-x-remotedebug clone. Pass --remotedebug-dir.")
            sys.exit(2)
        return auto

    if auto is not None:
        _Out.info(f"detected dosbox-x-remotedebug at: {auto}")
        ans = input("     use this? [Y/n] ").strip().lower()
        if ans in ("", "y", "yes"):
            return auto

    while True:
        raw = input("     path to dosbox-x-remotedebug clone: ").strip()
        if not raw:
            _Out.err("aborted: no path supplied")
            sys.exit(2)
        p = pathlib.Path(raw).expanduser().resolve()
        ok, why = _validate_remotedebug_dir(p)
        if ok:
            return p
        _Out.warn(f"{p}: {why}")
        # loop and ask again


# ------------------------------------------------------------ skill side

def _install_skill(*, dry_run: bool) -> None:
    if not SKILL_SOURCE.is_dir():
        _Out.err(f"skill source missing at {SKILL_SOURCE}")
        sys.exit(2)
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)

    target = SKILL_SOURCE.resolve()

    if SKILL_DEST.is_symlink():
        existing = SKILL_DEST.resolve(strict=False)
        if existing == target:
            _Out.noop(f"skill: {SKILL_DEST} already points at {target}")
            return
        if dry_run:
            _Out.change(
                f"skill: would replace symlink → {existing} with → {target}")
            return
        SKILL_DEST.unlink()
        SKILL_DEST.symlink_to(target)
        _Out.change(f"skill: replaced symlink → {target}")
        return

    if SKILL_DEST.exists():
        _Out.err(
            f"{SKILL_DEST} exists and is NOT a symlink we manage. "
            "Refusing to overwrite. Remove it manually if you want this "
            "installer to take over.")
        sys.exit(2)

    if dry_run:
        _Out.change(f"skill: would create symlink {SKILL_DEST} → {target}")
        return
    SKILL_DEST.symlink_to(target)
    _Out.change(f"skill: created symlink → {target}")


def _uninstall_skill(*, dry_run: bool) -> None:
    if not SKILL_DEST.exists() and not SKILL_DEST.is_symlink():
        _Out.noop(f"skill: nothing to remove at {SKILL_DEST}")
        return
    if not SKILL_DEST.is_symlink():
        _Out.warn(
            f"{SKILL_DEST} exists but is not a symlink we own; "
            "leaving it alone")
        return
    if dry_run:
        _Out.change(f"skill: would remove symlink {SKILL_DEST}")
        return
    SKILL_DEST.unlink()
    _Out.change(f"skill: removed symlink {SKILL_DEST}")


# -------------------------------------------------------------- MCP side

def _build_mcp_entry(remotedebug_dir: pathlib.Path,
                     conf_path: pathlib.Path | None) -> dict[str, Any]:
    env = {
        "DOSBOX_X_BIN": str(remotedebug_dir / "src" / "dosbox-x"),
        "DOSBOX_DEBUG_PY_DIR": str(remotedebug_dir / "tests" / "integration"),
    }
    if conf_path is not None:
        env["DOSBOX_X_CONF"] = str(conf_path.expanduser().resolve())
    return {
        "command": "uv",
        "args": [
            "run",
            "--directory", str(REPO_ROOT),
            "dosbox-mcp",
        ],
        "env": env,
    }


def _load_settings() -> tuple[dict, bool]:
    """Return (settings_dict, was_present). Empty dict if missing."""
    if not MCP_CONFIG_PATH.exists():
        return {}, False
    try:
        return json.loads(MCP_CONFIG_PATH.read_text()), True
    except json.JSONDecodeError as e:
        _Out.err(f"{MCP_CONFIG_PATH} is not valid JSON: {e}. "
                 "Refusing to clobber it.")
        sys.exit(2)


def _write_settings(data: dict) -> None:
    CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    # Atomic write via temp file + rename.
    tmp = tempfile.NamedTemporaryFile(
        prefix="settings.json.", dir=CLAUDE_DIR, delete=False, mode="w")
    json.dump(data, tmp, indent=2)
    tmp.write("\n")
    tmp.close()
    os.replace(tmp.name, MCP_CONFIG_PATH)


def _scope_label(scope: str, project_dir: pathlib.Path | None) -> str:
    """Human-readable scope description for messages."""
    if scope == "user":
        return "user scope (all directories)"
    return f"local scope (project: {project_dir})"


def _get_mcp_dict(settings: dict, scope: str,
                  project_dir: pathlib.Path | None,
                  create: bool = False) -> dict | None:
    """Navigate to the mcpServers dict for the given scope.

    Returns None if it doesn't exist and ``create`` is False. With
    ``create``, intermediate dicts (e.g. projects[<dir>]) are
    materialised as empty dicts.
    """
    if scope == "user":
        servers = settings.get("mcpServers")
        if not isinstance(servers, dict):
            if not create:
                return None
            servers = {}
            settings["mcpServers"] = servers
        return servers

    # scope == "local"
    assert project_dir is not None
    projects = settings.get("projects")
    if not isinstance(projects, dict):
        if not create:
            return None
        projects = {}
        settings["projects"] = projects

    proj = projects.get(str(project_dir))
    if not isinstance(proj, dict):
        if not create:
            return None
        proj = {}
        projects[str(project_dir)] = proj

    servers = proj.get("mcpServers")
    if not isinstance(servers, dict):
        if not create:
            return None
        servers = {}
        proj["mcpServers"] = servers
    return servers


def _prune_empty(settings: dict, scope: str,
                 project_dir: pathlib.Path | None) -> None:
    """After deleting an entry, drop empty parent dicts where they
    weren't there before (don't pollute ~/.claude.json with empty
    skeletons we created)."""
    if scope == "user":
        if settings.get("mcpServers") == {}:
            settings.pop("mcpServers", None)
        return
    assert project_dir is not None
    projects = settings.get("projects")
    if not isinstance(projects, dict):
        return
    proj = projects.get(str(project_dir))
    if not isinstance(proj, dict):
        return
    if proj.get("mcpServers") == {}:
        proj.pop("mcpServers", None)
    if proj == {}:
        projects.pop(str(project_dir), None)
    if projects == {}:
        settings.pop("projects", None)


def _install_mcp(remotedebug_dir: pathlib.Path,
                 conf_path: pathlib.Path | None,
                 scope: str,
                 project_dir: pathlib.Path | None,
                 *, dry_run: bool) -> None:
    desired = _build_mcp_entry(remotedebug_dir, conf_path)
    settings, _existed = _load_settings()
    servers = _get_mcp_dict(settings, scope, project_dir, create=False)
    current = servers.get("dosbox") if servers is not None else None

    label = _scope_label(scope, project_dir)
    if current == desired:
        _Out.noop(f"mcp: dosbox already registered at {label}")
        return

    if dry_run:
        verb = "add" if current is None else "update"
        _Out.change(f"mcp: would {verb} dosbox at {label} "
                    f"({MCP_CONFIG_PATH})")
        return

    servers = _get_mcp_dict(settings, scope, project_dir, create=True)
    assert servers is not None
    servers["dosbox"] = desired
    _write_settings(settings)
    verb = "added" if current is None else "updated"
    _Out.change(f"mcp: {verb} dosbox at {label} ({MCP_CONFIG_PATH})")


def _uninstall_mcp(scope: str,
                   project_dir: pathlib.Path | None,
                   *, dry_run: bool) -> None:
    settings, existed = _load_settings()
    if not existed:
        _Out.noop(f"mcp: {MCP_CONFIG_PATH} does not exist; nothing to do")
        return

    label = _scope_label(scope, project_dir)
    servers = _get_mcp_dict(settings, scope, project_dir, create=False)
    if servers is None or "dosbox" not in servers:
        _Out.noop(f"mcp: no dosbox entry at {label}")
        return

    if dry_run:
        _Out.change(f"mcp: would remove dosbox from {label}")
        return

    del servers["dosbox"]
    _prune_empty(settings, scope, project_dir)
    _write_settings(settings)
    _Out.change(f"mcp: removed dosbox from {label}")


# ------------------------------------------------------------------ main

def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Install dosbox-mcp into Claude Code.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scope", choices=("local", "user"), default="local",
                   help="where to register the MCP server. "
                        "'local' (default): under projects[<project-dir>] "
                        "in ~/.claude.json — only available in that "
                        "directory. 'user': top-level mcpServers in "
                        "~/.claude.json — available everywhere.")
    p.add_argument("--project-dir",
                   help="for --scope local: the directory the entry is "
                        "scoped to (default: $PWD). Ignored for "
                        "--scope user.")
    p.add_argument("--remotedebug-dir",
                   help="path to dosbox-x-remotedebug checkout. "
                        "Skips auto-detection.")
    p.add_argument("--conf",
                   help="path to a base dosbox.conf (sets DOSBOX_X_CONF). "
                        "Optional; mounts/autoexec/etc go here.")
    p.add_argument("--no-skill", action="store_true",
                   help="skip installing the companion skill")
    p.add_argument("--no-mcp", action="store_true",
                   help="skip installing the MCP server entry")
    p.add_argument("--dry-run", action="store_true",
                   help="show what would change, don't change anything")
    p.add_argument("--yes", action="store_true",
                   help="non-interactive: accept the auto-detected "
                        "remotedebug-dir without confirmation")
    p.add_argument("--uninstall", action="store_true",
                   help="remove the symlink and the mcpServers.dosbox "
                        "entry from the chosen scope; leave everything "
                        "else untouched")
    return p.parse_args()


def _resolve_project_dir(args: argparse.Namespace) -> pathlib.Path | None:
    """Where the local-scope entry should live. Only meaningful when
    scope==local. Defaults to $PWD (preserves the user's invocation
    cwd even if uv changed cwd to find the script)."""
    if args.scope != "local":
        if args.project_dir:
            _Out.warn("--project-dir is ignored when --scope is not 'local'")
        return None
    if args.project_dir:
        return pathlib.Path(args.project_dir).expanduser().resolve()
    raw = os.environ.get("PWD") or os.getcwd()
    return pathlib.Path(raw).resolve()


def main() -> int:
    args = _parse_args()
    project_dir = _resolve_project_dir(args)

    if args.uninstall:
        if not args.no_skill:
            _uninstall_skill(dry_run=args.dry_run)
        if not args.no_mcp:
            _uninstall_mcp(args.scope, project_dir, dry_run=args.dry_run)
        if args.dry_run:
            _Out.info("(dry-run; no changes written)")
        return 0

    if args.no_skill and args.no_mcp:
        _Out.err("--no-skill and --no-mcp together: nothing to do")
        return 2

    if not args.no_mcp:
        remotedebug_dir = _resolve_remotedebug(args)
        _Out.ok(f"using remotedebug-dir: {remotedebug_dir}")
        _Out.ok(f"target: {_scope_label(args.scope, project_dir)}")
    else:
        remotedebug_dir = None

    conf_path = (pathlib.Path(args.conf).expanduser().resolve()
                 if args.conf else None)
    if conf_path is not None and not conf_path.exists():
        _Out.warn(f"--conf={conf_path} does not exist (yet). "
                  "Proceeding anyway.")

    if not args.no_skill:
        _install_skill(dry_run=args.dry_run)

    if not args.no_mcp:
        assert remotedebug_dir is not None
        _install_mcp(remotedebug_dir, conf_path, args.scope, project_dir,
                     dry_run=args.dry_run)

    if args.dry_run:
        _Out.info("(dry-run; no changes written)")
    else:
        _Out.ok("done. Restart Claude Code to pick up the new MCP entry.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
