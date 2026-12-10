"""Opening Claude Code sessions in tmux — the one part of labboard that *acts*.

`sessions.py` lists; this module opens. A Claude session and a tmux window are treated
as the same thing under the same name: opening the session called `nature` means a tmux
window called `nature`, in that session's directory, running `claude --resume <id>`.

Three things live here:

  * **open** — put one session in a tmux window, creating the tmux session if needed,
    and attach. For a session on another machine it `ssh`es there first, so the tmux
    server (and therefore the work) lives next to the transcript.
  * **save / up** — snapshot which sessions are open in which windows, and rebuild that
    after a reboot wiped the tmux server.
  * **`labboard://` links** — how a click in the browser reaches a terminal. The link is
    handled on the *viewer's* machine by `labboard ws url`, which opens a terminal there.
    The web service never runs anything.

None of this is reachable over HTTP. It is CLI-only by construction: the service is
read-only, sandboxed away from tmux's socket, and has no terminal to attach.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import tomli_w

from . import config
from .sessions import Row, Session, find, local_sessions

DEFAULT_TMUX = "claude"
TMUX_ENV = "LABBOARD_TMUX"            # default tmux session name
SOCKET_ENV = "LABBOARD_TMUX_SOCKET"   # `tmux -L <name>`; tests use a private server

URL_SCHEME = "labboard"
DESKTOP_FILE = "labboard-url.desktop"

SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh", "csh"}

# Everything from a URL or the command line that ends up in a tmux or ssh argument is
# matched against one of these first. None of them can start with `-`, so a value can
# never be read as an option.
_NAME_RE = re.compile(r"^[A-Za-z0-9_@+][A-Za-z0-9_.@+-]{0,63}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{7,63}$")


class WorkspaceError(Exception):
    """Something the user can fix; the message says how."""


def default_tmux() -> str:
    return os.environ.get(TMUX_ENV) or DEFAULT_TMUX


def window_name(text: str) -> str:
    """A tmux-safe window name, changed as little as possible so it still matches the
    session's. `.` and `:` are tmux target separators, so those cannot stay."""
    cleaned = re.sub(r"[.:\x00-\x1f\x7f]", "-", text.strip()).strip("-")
    return cleaned[:64] or "claude"


def check_name(value: str, what: str) -> str:
    if not _NAME_RE.match(value or ""):
        raise WorkspaceError(
            f"{what} {value!r} is not usable — letters, digits and _ . @ + - only, "
            "not starting with - or ."
        )
    return value


# ---- tmux ------------------------------------------------------------------------


def _tmux_argv(*args: str) -> list[str]:
    argv = ["tmux"]
    if sock := os.environ.get(SOCKET_ENV):
        argv += ["-L", sock]
    return [*argv, *args]


def _tmux(*args: str) -> subprocess.CompletedProcess:
    if not shutil.which("tmux"):
        raise WorkspaceError("tmux is not installed on this machine")
    return subprocess.run(_tmux_argv(*args), capture_output=True, text=True, check=False)


def _tmux_ok(*args: str) -> str:
    out = _tmux(*args)
    if out.returncode != 0:
        raise WorkspaceError(f"tmux {args[0]} failed: {out.stderr.strip() or 'unknown error'}")
    return out.stdout.strip()


@dataclass
class Pane:
    session: str
    window_id: str      # `@3` — unique on the server, so the safest thing to target
    window_index: int
    window: str
    pid: int
    path: str
    command: str


_PANE_FMT = "\t".join(
    "#{" + f + "}" for f in ("session_name", "window_id", "window_index", "window_name",
                             "pane_pid", "pane_current_path", "pane_current_command")
)


def panes() -> list[Pane]:
    """Every pane on the tmux server. Empty when no server is running."""
    if not shutil.which("tmux"):
        return []
    out = _tmux("list-panes", "-a", "-F", _PANE_FMT)
    if out.returncode != 0:
        return []
    found = []
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        try:
            found.append(Pane(parts[0], parts[1], int(parts[2]), parts[3],
                              int(parts[4]), parts[5], parts[6]))
        except ValueError:
            continue
    return found


def server_epoch() -> str:
    """Identity of the running tmux server; empty if there is none.

    A snapshot is only worth restoring into a *different* server than the one it was
    taken from, so each snapshot records which server it describes.
    """
    if not shutil.which("tmux"):
        return ""
    out = _tmux("display-message", "-p", "#{pid}:#{start_time}")
    return out.stdout.strip() if out.returncode == 0 else ""


def _ppid(pid: int) -> int:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        # The command name is parenthesised and may itself contain spaces or parens.
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                             capture_output=True, text=True, check=False)
        return int(out.stdout.strip() or 0)
    except (OSError, ValueError):
        return 0


def pane_of(pid: int, all_panes: list[Pane]) -> Pane | None:
    """The tmux pane a process is running inside, by walking up its ancestors."""
    by_pid = {p.pid: p for p in all_panes}
    seen = 0
    while pid > 1 and seen < 64:
        if pid in by_pid:
            return by_pid[pid]
        pid = _ppid(pid)
        seen += 1
    return None


# ---- opening one session ---------------------------------------------------------


@dataclass
class Opened:
    tmux: str
    window: str
    window_id: str
    created: bool       # False when an existing window was focused or reused
    note: str = ""


def resume_command(session: Session, name: str = "") -> str:
    """The line typed into the window's shell."""
    parts = ["claude", "--resume", session.id]
    if name:
        parts += ["--name", name]
    return " ".join(shlex.quote(p) for p in parts)


def open_local(
    session: Session,
    tmux_session: str = "",
    name: str = "",
    force: bool = False,
) -> Opened:
    """Put a session from this machine into a tmux window. Does not attach.

    Idempotent where it matters: a session already running in tmux is focused rather
    than resumed a second time, since two processes on one transcript fork it.
    """
    tmux_session = check_name(tmux_session or default_tmux(), "tmux session name")
    if not _ID_RE.match(session.id):
        raise WorkspaceError(f"not a session id: {session.id!r}")
    if session.name and name and name != session.name:
        raise WorkspaceError(
            f"this session is already named {session.name!r}, and the window takes the "
            "session's name — rename it inside Claude (/rename) if you want another"
        )
    win = window_name(session.name or name or session.label)
    # Naming an unnamed session on the way in is what keeps window and session in step.
    give_name = "" if session.name else win

    all_panes = panes()

    if session.live:
        pane = pane_of(session.pid, all_panes) if session.pid else None
        if pane is not None:
            _tmux("select-window", "-t", pane.window_id)
            return Opened(pane.session, pane.window, pane.window_id, created=False,
                          note="already open — switched to it")
        if not force:
            raise WorkspaceError(
                f"session {session.label!r} is already running outside tmux"
                + (f" (pid {session.pid})" if session.pid else "")
                + " — close it there first, or pass --force to open a second copy"
            )

    if not session.cwd or not Path(session.cwd).is_dir():
        raise WorkspaceError(
            f"the session's directory no longer exists: {session.cwd or '(unknown)'}"
        )

    line = resume_command(session, give_name)
    in_session = [p for p in all_panes if p.session == tmux_session]
    existing = next((p for p in in_session if p.window == win), None)

    if existing is not None:
        # A window by this name with no Claude in it: typically where it exited. Reuse
        # it only if it is sitting at a shell — never type into an unknown program.
        if existing.command not in SHELLS:
            raise WorkspaceError(
                f"tmux window {tmux_session}:{win} exists and is running "
                f"{existing.command!r} — close that, or pick another tmux session with -t"
            )
        target, created = existing.window_id, False
        line = f"cd {shlex.quote(session.cwd)} && {line}"
    elif in_session:
        target = _tmux_ok("new-window", "-d", "-P", "-F", "#{window_id}",
                          "-t", f"={tmux_session}:", "-n", win, "-c", session.cwd)
        created = True
    else:
        target = _tmux_ok("new-session", "-d", "-P", "-F", "#{window_id}",
                          "-s", tmux_session, "-n", win, "-c", session.cwd)
        created = True

    # Typed into the window's own shell rather than run as its command, so the shell
    # (and its PATH, conda env, aliases) is still there when Claude exits.
    _tmux_ok("send-keys", "-t", target, "-l", line)
    _tmux_ok("send-keys", "-t", target, "Enter")
    _tmux("select-window", "-t", target)
    return Opened(tmux_session, win, target, created=created,
                  note="" if created else "reused the existing window")


def attach(tmux_session: str, window_id: str = "") -> int:
    """Hand the terminal to tmux, on the given window. Returns only if it cannot."""
    if window_id:
        _tmux("select-window", "-t", window_id)
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        print(f"no terminal here — attach with: tmux attach -t {tmux_session}")
        return 0
    if os.environ.get("TMUX"):
        # Already inside tmux: switch this client instead of nesting a second one.
        return _tmux("switch-client", "-t", f"={tmux_session}").returncode
    argv = _tmux_argv("attach-session", "-t", f"={tmux_session}")
    os.execvp(argv[0], argv)
    return 1  # unreachable


def remote_argv(row: Row, tmux_session: str = "", name: str = "") -> list[str]:
    """The `ssh` invocation that opens a session on the machine that holds it."""
    if not _HOST_RE.match(row.dns or ""):
        raise WorkspaceError(f"refusing to ssh to an odd host name: {row.dns!r}")
    if row.user and not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", row.user):
        raise WorkspaceError(f"refusing to ssh as an odd user name: {row.user!r}")
    if not _ID_RE.match(row.session.id):
        raise WorkspaceError(f"not a session id: {row.session.id!r}")

    # --here: the far side must open its own session or fail, never hop onward.
    remote = ["labboard", "ws", "open", "--here", "--id", row.session.id]
    if tmux_session:
        remote += ["--tmux", check_name(tmux_session, "tmux session name")]
    if name:
        remote += ["--name", check_name(name, "window name")]
    # A non-interactive ssh shell does not read the profile that puts ~/.local/bin on
    # PATH, which is exactly where install.sh links labboard.
    inner = 'PATH="$HOME/.local/bin:$PATH"; exec ' + " ".join(shlex.quote(a) for a in remote)
    return ["ssh", "-t", row.ssh_target, "sh -lc " + shlex.quote(inner)]


# ---- snapshot and restore --------------------------------------------------------


def snapshot_path(previous: bool = False) -> Path:
    name = "workspace.prev.toml" if previous else "workspace.toml"
    return config.config_path().parent / name


def snapshot(sessions: list[Session] | None = None) -> list[dict]:
    """Which Claude session is open in which tmux window, right now."""
    sessions = local_sessions() if sessions is None else sessions
    all_panes = panes()
    entries = []
    for session in sessions:
        if not session.pid:
            continue
        pane = pane_of(session.pid, all_panes)
        if pane is None:
            continue
        entries.append({
            "tmux": pane.session,
            "window": pane.window,
            "index": pane.window_index,
            "id": session.id,
            "name": session.name,
            "cwd": session.cwd,
        })
    entries.sort(key=lambda e: (e["tmux"], e["index"]))
    return entries


def _load_snapshot(path: Path) -> dict | None:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(data.get("window"), list):
        return None
    return data


def save() -> list[dict] | None:
    """Write the current layout to disk. Returns it, or None if nothing was written.

    Two rules keep a snapshot worth restoring. An empty layout is never written — after
    a reboot there is nothing open, and recording *that* would erase the very thing
    `up` exists to bring back. And the first save under a new tmux server keeps the
    previous server's snapshot aside, so opening one window by hand after a reboot
    cannot overwrite the full pre-reboot layout either.
    """
    entries = snapshot()
    if not entries:
        return None

    path, prev = snapshot_path(), snapshot_path(previous=True)
    epoch = server_epoch()
    old = _load_snapshot(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if old is not None and old.get("epoch") != epoch:
        path.replace(prev)

    data = {
        "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "epoch": epoch,
        "window": entries,
    }
    tmp = path.with_suffix(".toml.tmp")
    with tmp.open("wb") as fh:
        tomli_w.dump(data, fh)
    tmp.replace(path)
    return entries


def restorable() -> dict | None:
    """The newest snapshot that describes a tmux server other than the running one."""
    epoch = server_epoch()
    for path in (snapshot_path(), snapshot_path(previous=True)):
        data = _load_snapshot(path)
        if data is not None and (not epoch or data.get("epoch") != epoch):
            return data
    return None


def resolve_entry(entry: dict, sessions: list[Session]) -> Session | None:
    """The session a snapshot entry meant — by id, else the newest one of that name
    in that directory (a `/clear` gives the same conversation a new id)."""
    by_id = next((s for s in sessions if s.id == entry.get("id")), None)
    if by_id is not None:
        return by_id
    name, cwd = entry.get("name"), entry.get("cwd")
    if not name:
        return None
    same = [s for s in sessions if s.name == name and (not cwd or s.cwd == cwd)]
    return max(same, key=lambda s: s.updated) if same else None


# ---- labboard:// links -----------------------------------------------------------


def open_url(row: Row, tmux_session: str = "") -> str:
    """The link a browser hands to this machine's `labboard ws url` handler."""
    query = {"host": row.dns or row.node, "id": row.session.id}
    if tmux_session:
        query["tmux"] = tmux_session
    return f"{URL_SCHEME}://open?{urlencode(query, quote_via=quote)}"


def open_command(row: Row, tmux_session: str = "") -> str:
    """The same action as a command to paste — the fallback where no handler exists."""
    s = row.session
    parts = ["labboard", "ws", "open"]
    parts += [s.name] if s.name and _NAME_RE.match(s.name) else ["--id", s.id]
    parts += ["--on", row.node]
    if tmux_session:
        parts += ["-t", tmux_session]
    return " ".join(shlex.quote(p) for p in parts)


@dataclass
class OpenRequest:
    host: str
    id: str
    tmux: str = ""


def parse_url(url: str) -> OpenRequest:
    """Validate a `labboard://` link. Strict, because any web page can offer one.

    A link can only ever name *which existing session* to open and *which tmux session*
    to put it in. Every field is pattern-checked here, and the caller then confirms the
    host is a real tailnet node holding that session before anything runs.
    """
    parts = urlsplit(url.strip())
    if parts.scheme != URL_SCHEME or parts.netloc != "open" or parts.path not in ("", "/"):
        raise WorkspaceError(f"not a labboard open link: {url!r}")
    query = parse_qs(parts.query, keep_blank_values=False, strict_parsing=False)

    def one(key: str) -> str:
        values = query.get(key, [])
        if len(values) > 1:
            raise WorkspaceError(f"link repeats {key!r}")
        return values[0] if values else ""

    unknown = set(query) - {"host", "id", "tmux"}
    if unknown:
        raise WorkspaceError(f"link has unexpected fields: {', '.join(sorted(unknown))}")

    host, sid, tmux_session = one("host"), one("id"), one("tmux")
    if not _HOST_RE.match(host):
        raise WorkspaceError(f"link names an invalid host: {host!r}")
    if not _ID_RE.match(sid):
        raise WorkspaceError(f"link names an invalid session id: {sid!r}")
    if tmux_session:
        check_name(tmux_session, "tmux session name")
    return OpenRequest(host=host, id=sid, tmux=tmux_session)


def match_request(request: OpenRequest, rows: list[Row]) -> Row:
    """The listed session a link refers to. Refuses anything not actually on the board."""
    host = request.host.lower()
    for row in rows:
        if row.session.id == request.id and host in (row.dns.lower(), row.node.lower()):
            return row
    raise WorkspaceError(
        f"no session {request.id[:8]}… is listed on {request.host} — is that machine "
        "online and running an up-to-date labboard?"
    )


def labboard_executable() -> str:
    """An absolute path to this CLI, for the desktop entry to launch."""
    linked = Path.home() / ".local" / "bin" / "labboard"
    if linked.exists():
        return str(linked)
    found = shutil.which("labboard")
    if found:
        return found
    return str(Path(sys.argv[0]).resolve())


def desktop_entry(executable: str) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=labboard — open Claude session\n"
        "Comment=Opens a Claude Code session in tmux, on the machine that holds it\n"
        f"Exec={shlex.quote(executable)} ws url %u\n"
        "Terminal=true\n"
        "NoDisplay=true\n"
        f"MimeType=x-scheme-handler/{URL_SCHEME};\n"
    )


def _applications_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "applications"


def install_handler(remove: bool = False) -> Path:
    """Register (or remove) this machine as a handler for `labboard://` links."""
    if not sys.platform.startswith("linux"):
        raise WorkspaceError(
            "link handling is only set up for Linux desktops; use the copied command instead"
        )
    target = _applications_dir() / DESKTOP_FILE
    if remove:
        target.unlink(missing_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(desktop_entry(labboard_executable()))
        if shutil.which("xdg-mime"):
            subprocess.run(
                ["xdg-mime", "default", DESKTOP_FILE, f"x-scheme-handler/{URL_SCHEME}"],
                check=False, capture_output=True,
            )
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(target.parent)],
                       check=False, capture_output=True)
    return target


__all__ = [
    "DEFAULT_TMUX", "OpenRequest", "Opened", "Pane", "WorkspaceError", "attach",
    "default_tmux", "find", "install_handler", "match_request", "open_command",
    "open_local", "open_url", "panes", "parse_url", "remote_argv", "resolve_entry",
    "restorable", "save", "snapshot", "window_name",
]
