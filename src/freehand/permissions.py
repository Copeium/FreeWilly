"""Command permission classifier and interactive approval gate.

Modes (stored under "permissions" in ~/.freehand/config.json):
  - "risky" (default): ask before destructive, remote/network, install, or system-privilege commands.
  - "all":             ask before every shell command.
  - "off":             never ask; run every command immediately.
"""
from __future__ import annotations

import os
import re
import shlex
import threading
import uuid
from typing import Any, Callable

MODES = ("risky", "all", "off")
DEFAULT_MODE = "risky"
DECISIONS = ("allow", "allow_category", "allow_session", "deny")

CATEGORY_LABELS = {
    "delete": "destructive file operations",
    "git": "destructive or remote Git commands",
    "network": "network requests",
    "install": "package installs",
    "system": "system or privilege commands",
    "command": "commands",
}

_WRAPPERS = frozenset({"env", "command", "nohup", "timeout", "nice", "time", "winpty", "exec", "builtin"})
_DELETE_CMDS = frozenset({
    "rm", "rmdir", "unlink", "shred", "srm", "del", "erase", "rd", "dd", "mkfs", "format", "diskpart",
    "truncate", "remove-item", "clear-content",
})
_NETWORK_CMDS = frozenset({
    "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "ftp", "tftp", "telnet",
    "invoke-webrequest", "invoke-restmethod", "iwr", "irm",
})
_SYSTEM_CMDS = frozenset({
    "sudo", "su", "doas", "runas", "chmod", "chown", "chgrp", "icacls", "takeown", "reg", "regedit",
    "setx", "sc", "net", "kill", "pkill", "killall", "taskkill", "stop-process", "stop-service",
    "shutdown", "reboot", "poweroff", "halt", "restart-computer", "stop-computer", "crontab", "schtasks",
    "systemctl", "service", "launchctl", "iptables", "ufw", "netsh", "powershell-admin",
})
_PKG_MANAGERS_ALWAYS = frozenset({"winget", "choco", "chocolatey", "scoop", "apt", "apt-get", "yum", "dnf", "pacman", "apk"})
_PIPE_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "powershell", "pwsh", "cmd", "iex", "invoke-expression"})
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SUBSTITUTION = re.compile(r"\$\(([^)]+)\)|`([^`]+)`")


def normalize_mode(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    return val if val in MODES else DEFAULT_MODE


def configured_mode() -> str:
    try:
        from freehand import session
        return normalize_mode(session.load_settings().get("permissions"))
    except Exception:  # noqa: BLE001
        return DEFAULT_MODE


def _split_segments(command: str) -> list[tuple[str, bool]]:
    """Split *command* into (segment, piped_into) pairs on shell separators outside quotes."""
    segments: list[tuple[str, bool]] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    piped_into = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if quote is None and ch == "\\":
            escaped = True
            buf.append(ch)
            i += 1
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "#":
            # Shell comment to end of line.
            while i < n and command[i] != "\n":
                i += 1
            continue
        two = command[i:i + 2]
        if two in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append((seg, piped_into))
            buf.clear()
            piped_into = False
            i += 2
            continue
        if ch in (";", "\n", "|"):
            seg = "".join(buf).strip()
            if seg:
                segments.append((seg, piped_into))
            buf.clear()
            piped_into = ch == "|"
            i += 1
            continue
        buf.append(ch)
        i += 1
    seg = "".join(buf).strip()
    if seg:
        segments.append((seg, piped_into))
    return segments


def _tokenize(segment: str) -> list[str]:
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        tokens = segment.split()
    out: list[str] = []
    for tok in tokens:
        if tok in (">", ">>", "<", "2>", "2>&1", "&>"):
            continue
        out.append(tok)
    return out


def _base_cmd(token: str) -> str:
    name = os.path.basename(token.replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    return name


def _strip_wrappers(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _ENV_ASSIGN.match(tok):
            i += 1
            continue
        cmd = _base_cmd(tok)
        if cmd in _WRAPPERS:
            i += 1
            # Skip simple wrapper flags (e.g. `timeout 10`, `env -u FOO`, `nice -n 5`).
            while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
                if cmd in ("timeout", "nice", "env") and tokens[i] in ("-n", "-u", "-s", "-k") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            if cmd == "timeout" and i < len(tokens) and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[i]):
                i += 1
            continue
        break
    return tokens[i:]


def _classify_segment(segment: str, piped_into: bool) -> tuple[str, str] | None:
    tokens = _strip_wrappers(_tokenize(segment))
    if not tokens:
        return None
    cmd = _base_cmd(tokens[0])
    args = [t.lower() for t in tokens[1:]]

    if piped_into and cmd in _PIPE_SHELLS:
        return ("system", f"Pipe into shell ({cmd})")

    if cmd in _DELETE_CMDS or cmd.startswith("mkfs."):
        return ("delete", f"Destructive file or disk command ({cmd})")

    if cmd == "find" and ("-delete" in args or any(a == "-exec" for a in args) and "rm" in args):
        return ("delete", "Recursive delete via find")

    if cmd == "xargs" and any(_base_cmd(a) in _DELETE_CMDS for a in args):
        return ("delete", "Batch delete via xargs")

    if cmd == "git":
        # Skip global git flags like `git -C path push`.
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            if tokens[idx] in ("-C", "-c", "--git-dir", "--work-tree") and idx + 1 < len(tokens):
                idx += 2
            else:
                idx += 1
        sub = tokens[idx].lower() if idx < len(tokens) else ""
        rest = [t.lower() for t in tokens[idx + 1:]]
        if sub in ("push", "reset", "clean", "rebase", "filter-branch", "filter-repo"):
            return ("git", f"Git {sub}")
        if sub == "restore":
            return ("git", "Git restore (discards changes)")
        if sub == "checkout" and ("--" in rest or "-f" in rest or "--force" in rest):
            return ("git", "Git checkout (overwrites files)")
        if sub == "branch" and ("-d" in rest or "-D" in tokens[idx + 1:] or "--delete" in rest):
            return ("git", "Git branch delete")
        if sub == "tag" and ("-d" in rest or "--delete" in rest):
            return ("git", "Git tag delete")
        if sub == "stash" and rest and rest[0] in ("drop", "clear"):
            return ("git", f"Git stash {rest[0]}")
        if sub == "remote" and rest and rest[0] in ("add", "remove", "rm", "set-url", "rename"):
            return ("git", f"Git remote {rest[0]}")
        if sub in ("fetch", "pull", "clone", "submodule"):
            return ("network", f"Git network command ({sub})")

    if cmd in _NETWORK_CMDS:
        return ("network", f"Network request ({cmd})")

    if cmd == "gh":
        sub = args[0] if args else ""
        action = args[1] if len(args) > 1 else ""
        if sub in ("api", "release") or (sub in ("pr", "issue", "repo") and action in (
                "create", "merge", "close", "delete", "edit", "comment", "review", "reopen")):
            return ("network", f"GitHub CLI action (gh {sub} {action})".strip())

    if cmd in _PKG_MANAGERS_ALWAYS:
        return ("install", f"Package manager command ({cmd})")

    if cmd == "brew" and args and args[0] in ("install", "uninstall", "remove", "upgrade", "reinstall", "tap"):
        return ("install", f"Homebrew {args[0]}")

    if cmd in ("pip", "pip3") and args and args[0] in ("install", "uninstall"):
        return ("install", f"Python package {args[0]} ({cmd})")

    if cmd in ("python", "python3", "py") and len(args) >= 3 and args[0] == "-m" and args[1] == "pip" and args[2] in (
            "install", "uninstall"):
        return ("install", f"Python package {args[2]} (pip)")

    if cmd == "uv":
        if args and args[0] in ("add", "remove", "publish"):
            return ("install", f"uv {args[0]}")
        if len(args) >= 2 and args[0] in ("pip", "tool") and args[1] in ("install", "uninstall", "upgrade"):
            return ("install", f"uv {args[0]} {args[1]}")

    if cmd in ("npm", "pnpm", "yarn", "bun"):
        if args and args[0] in ("install", "i", "ci", "add", "remove", "rm", "uninstall", "update", "upgrade", "publish"):
            return ("install", f"{cmd} {args[0]}")

    if cmd == "npx":
        return ("install", "Execute package via npx")

    if cmd in ("cargo", "go", "gem") and args and args[0] in ("install", "uninstall", "publish"):
        return ("install", f"{cmd} {args[0]}")

    if cmd == "dotnet" and len(args) >= 2 and args[0] == "tool" and args[1] in ("install", "uninstall", "update"):
        return ("install", f"dotnet tool {args[1]}")

    if cmd in _SYSTEM_CMDS:
        return ("system", f"System or privilege command ({cmd})")

    if cmd in ("powershell", "pwsh", "cmd"):
        # Inspect inline scripts passed to nested Windows shells.
        joined = " ".join(tokens[1:])
        nested = classify(joined)
        if nested is not None:
            return nested

    return None


def classify(command: str) -> tuple[str, str] | None:
    """Return (category, reason) if *command* is destructive/network/install/system, else None."""
    if not command or not command.strip():
        return None
    for seg, piped_into in _split_segments(command):
        hit = _classify_segment(seg, piped_into)
        if hit is not None:
            return hit
        # Also inspect command substitutions like $(curl ...) or `rm ...`.
        for match in _SUBSTITUTION.finditer(seg):
            inner = match.group(1) or match.group(2) or ""
            hit = classify(inner)
            if hit is not None:
                return hit
    return None


class Permissions:
    """Thread-safe interactive approval gate shared by TUI (ui.py) and Web/Desktop (control.py)."""

    def __init__(self, lock: threading.RLock, changed: Callable[[], None],
                 mode_getter: Callable[[], str] | None = None) -> None:
        self.lock = lock
        self.changed = changed
        self._mode_getter = mode_getter or configured_mode
        self.pending: dict[str, dict[str, Any]] = {}
        self._decision: tuple[str, str] | None = None
        self._ready = threading.Event()
        self.session_allow_all = False
        self.session_allowed_categories: set[str] = set()

    def mode(self) -> str:
        return normalize_mode(self._mode_getter())

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(item) for item in self.pending.values()]

    def reset_session_grants(self) -> None:
        with self.lock:
            self.session_allow_all = False
            self.session_allowed_categories.clear()

    def check(self, command: str, description: str, check_cancel: Callable[[], None]) -> str | None:
        """Wait for permission if required. Returns None when allowed, or a denial reason string."""
        mode = self.mode()
        if mode == "off":
            return None
        with self.lock:
            if self.session_allow_all:
                return None
        hit = classify(command)
        if mode == "risky":
            if hit is None:
                return None
            category, reason = hit
        else:
            category, reason = hit or ("command", "Command execution")
        with self.lock:
            if self.session_allow_all or category in self.session_allowed_categories:
                return None
            check_cancel()
            key = uuid.uuid4().hex[:12]
            self._ready.clear()
            self._decision = None
            self.pending[key] = {
                "id": key,
                "command": command,
                "description": description.strip(),
                "category": category,
                "category_label": CATEGORY_LABELS.get(category, category),
                "reason": reason,
            }
            self.changed()
        # Tools execute sequentially; never hold the host lock while waiting for the person.
        try:
            while not self._ready.wait(0.1):
                check_cancel()
            check_cancel()
        except BaseException:
            with self.lock:
                if key in self.pending:
                    del self.pending[key]
                    self.changed()
            raise
        with self.lock:
            decision = self._decision
            self._decision = None
        if decision is None:
            return "cancelled"
        action, note = decision
        if action in ("allow", "allow_category", "allow_session"):
            return None
        return f"denied by the person: {note}" if note else "denied by the person"

    def decide(self, key: str, decision: str, note: str = "") -> None:
        if decision not in DECISIONS:
            raise ValueError(f"Unknown permission decision: {decision}")
        with self.lock:
            request = self.pending.get(key)
            if not request:
                raise ValueError("This permission request is no longer pending.")
            if decision == "allow_session":
                self.session_allow_all = True
            elif decision == "allow_category":
                self.session_allowed_categories.add(str(request["category"]))
            del self.pending[key]
            self._decision = (decision, note.strip()[:500])
            self._ready.set()
            self.changed()

    def clear(self) -> None:
        with self.lock:
            if not self.pending and self._decision is None:
                return
            self.pending.clear()
            self._decision = ("deny", "stopped")
            self._ready.set()
            self.changed()
