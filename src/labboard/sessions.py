"""Claude Code sessions on this machine — discovery only.

A *session* is one Claude Code conversation: a transcript at
`~/.claude/projects/<slug>/<id>.jsonl`, started in some working directory, optionally
given a name. This module answers "which sessions exist here, where do they live, and
which are running" so the board can list them next to the projects they belong to.

Like everything else labboard publishes, this is **metadata only**: name, directory,
last-activity time, size, and whether a process currently has it open. A transcript's
content is never read into a payload — the scanner looks for two keys (`cwd` and the
`custom-title` record) and ignores every other byte.

Opening a session is a different matter and lives in `workspace.py`. The web service
cannot do it (it is `ProtectHome=read-only` and has no terminal); the CLI can.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from . import config

CLAUDE_ENV = "CLAUDE_CONFIG_DIR"

# A named session re-stamps its title every turn, so the last megabyte of a transcript
# almost always holds it. Reading the tail first is what keeps a 500 MB transcript from
# costing 500 MB of I/O on every page load.
TAIL_BYTES = 1 << 20
HEAD_BYTES = 1 << 18

_CWD_RE = re.compile(rb'"cwd":("(?:[^"\\]|\\.)*")')
_TITLE_MARK = b'"custom-title"'


def claude_home() -> Path:
    """Where Claude Code keeps its state. `CLAUDE_CONFIG_DIR` overrides (and tests use it)."""
    if override := os.environ.get(CLAUDE_ENV):
        return Path(override).expanduser()
    return Path.home() / ".claude"


def slugify(path: str) -> str:
    """Claude Code's directory-name encoding of a working directory.

    Every character that is not a letter or digit becomes `-`, so the encoding is lossy:
    `safe_mjlab_zoo` and `safe-mjlab-zoo` collide. That is why the working directory is
    read back out of the transcript rather than decoded from the folder name.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", path)


@dataclass
class Session:
    id: str
    name: str = ""          # the custom title; empty for a session nobody named
    cwd: str = ""           # directory it was started in — where `--resume` must run
    updated: float = 0.0    # transcript mtime
    size: int = 0
    status: str = ""        # "" when no process has it open, else idle / busy / running
    pid: int = 0            # the live process, when there is one
    project: str = ""       # labboard project slug, when cwd sits under a project pin

    @property
    def live(self) -> bool:
        return bool(self.status)

    @property
    def label(self) -> str:
        """What to call it when it has no name: the directory it lives in."""
        return self.name or (Path(self.cwd).name if self.cwd else self.id[:8])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "cwd": self.cwd,
            "updated": self.updated,
            "size": self.size,
            "status": self.status,
            "project": self.project,
        }


def from_dict(raw: dict) -> Session:
    """Rebuild from a peer's payload. Defensive: a peer may run a different version."""
    def _num(key: str, cast):
        try:
            return cast(raw.get(key) or 0)
        except (TypeError, ValueError):
            return cast(0)

    return Session(
        id=str(raw.get("id", "")),
        name=str(raw.get("name") or ""),
        cwd=str(raw.get("cwd") or ""),
        updated=_num("updated", float),
        size=_num("size", int),
        status=str(raw.get("status") or ""),
        project=str(raw.get("project") or ""),
    )


# ---- reading one transcript ------------------------------------------------------


@dataclass
class _Scan:
    """What one transcript told us, and how far into it we have looked."""

    size: int
    mtime: float
    name: str
    cwd: str


_cache: dict[str, _Scan] = {}
_cache_lock = threading.Lock()


def _last_title(chunk: bytes) -> str | None:
    """The most recent `custom-title` record in a chunk, or None if it holds none."""
    pos = chunk.rfind(_TITLE_MARK)
    while pos != -1:
        start = chunk.rfind(b"\n", 0, pos) + 1
        end = chunk.find(b"\n", pos)
        line = chunk[start:end if end != -1 else len(chunk)]
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        # The marker also appears inside ordinary messages that merely mention it, so
        # only a record of that *type* counts.
        if isinstance(record, dict) and record.get("type") == "custom-title":
            return str(record.get("customTitle") or "")
        pos = chunk.rfind(_TITLE_MARK, 0, start) if start > 0 else -1
    return None


def _cwds(chunk: bytes) -> list[str]:
    out = []
    for match in _CWD_RE.finditer(chunk):
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(value, str) and value not in out:
            out.append(value)
    return out


def _resolve_slug(slug: str) -> str:
    """Find the real directory a project-folder name encodes, by walking the disk.

    The fallback for a transcript whose opening records are too large to find `cwd` in.
    At each level, pick the entries whose own encoding is a prefix of what remains.
    """
    def walk(base: Path, rest: str, depth: int) -> str:
        if not rest:
            return str(base)
        if depth > 12 or not rest.startswith("-"):
            return ""
        rest = rest[1:]
        try:
            names = sorted(e.name for e in os.scandir(base) if e.is_dir(follow_symlinks=False))
        except OSError:
            return ""
        # Longest first, so `foo-bar` is tried as one directory before `foo/bar`.
        for name in sorted(names, key=len, reverse=True):
            enc = slugify(name)
            if rest == enc or rest.startswith(enc + "-"):
                found = walk(base / name, rest[len(enc):], depth + 1)
                if found:
                    return found
        return ""

    return walk(Path("/"), slug, 0)


def _read(path: Path, size: int) -> tuple[str, str]:
    """(name, cwd) for one transcript, reading as little of it as possible."""
    slug = path.parent.name
    with path.open("rb") as fh:
        head = fh.read(HEAD_BYTES)
        if size > HEAD_BYTES:
            fh.seek(max(HEAD_BYTES, size - TAIL_BYTES))
            tail = fh.read()
        else:
            tail = b""

        name = _last_title(tail)
        if name is None:
            name = _last_title(head)
        if name is None and size > HEAD_BYTES + TAIL_BYTES:
            # Unnamed, or named so long ago the stamp scrolled out of the tail. One
            # full pass settles it; the cache makes sure it is one pass per change.
            fh.seek(HEAD_BYTES)
            carry = b""
            while block := fh.read(1 << 22):
                found = _last_title(carry + block)
                if found is not None:
                    name = found
                carry = block[-65536:]

    # The transcript records a cwd on most lines, and a session can `cd`. The one that
    # encodes to this folder's name is the directory it was started in.
    candidates = _cwds(head) + _cwds(tail)
    cwd = next((c for c in candidates if slugify(c) == slug), "")
    if not cwd:
        cwd = _resolve_slug(slug)
    return name or "", cwd


def _scan(path: Path) -> _Scan | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    with _cache_lock:
        hit = _cache.get(key)
    if hit and hit.size == stat.st_size and hit.mtime == stat.st_mtime:
        return hit
    try:
        name, cwd = _read(path, stat.st_size)
    except OSError:
        return None
    scan = _Scan(size=stat.st_size, mtime=stat.st_mtime, name=name, cwd=cwd)
    with _cache_lock:
        _cache[key] = scan
    return scan


# ---- which sessions a process has open -------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def live_sessions() -> dict[str, dict]:
    """session id → the registration its running process left in `sessions/<pid>.json`."""
    out: dict[str, dict] = {}
    root = claude_home() / "sessions"
    try:
        files = list(root.glob("*.json"))
    except OSError:
        return out
    for file in files:
        try:
            raw = json.loads(file.read_text())
            pid = int(raw["pid"])
            sid = str(raw["sessionId"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        # A crashed process leaves its file behind; the pid check is what tells a
        # running session from a stale registration.
        if _alive(pid):
            out[sid] = raw
    return out


# ---- the listing -----------------------------------------------------------------


def _project_for(cwd: str, pins: list[config.Pin]) -> str:
    """The project whose checkout contains `cwd` — the deepest one, if they nest."""
    best, best_len = "", -1
    for pin in pins:
        root = pin.path.rstrip("/")
        if (cwd == root or cwd.startswith(root + "/")) and len(root) > best_len:
            best, best_len = pin.project or Path(root).name, len(root)
    return best


def local_sessions() -> list[Session]:
    """Every Claude Code session whose transcript is on this machine, newest first."""
    root = claude_home() / "projects"
    try:
        files = [f for f in root.glob("*/*.jsonl") if not f.name.startswith("agent-")]
    except OSError:
        return []

    live = live_sessions()
    pins = config.project_pins()
    out: list[Session] = []

    for file in files:
        scan = _scan(file)
        if scan is None:
            continue
        sid = file.stem
        reg = live.get(sid)
        name = scan.name
        # Only a name the user chose counts. Claude also derives a label and writes an
        # AI summary title; neither is something you would ask for by name.
        if reg and not name and reg.get("nameSource") == "user":
            name = str(reg.get("name") or "")
        out.append(
            Session(
                id=sid,
                name=name,
                cwd=scan.cwd,
                updated=scan.mtime,
                size=scan.size,
                status=(str(reg.get("status") or "running") if reg else ""),
                pid=int(reg["pid"]) if reg else 0,
                project=_project_for(scan.cwd, pins) if scan.cwd else "",
            )
        )

    # Drop cache entries for transcripts that no longer exist.
    known = {str(f) for f in files}
    with _cache_lock:
        for key in [k for k in _cache if k not in known]:
            del _cache[key]

    out.sort(key=lambda s: -s.updated)
    return out


def find(sessions: list[Session], ref: str) -> list[Session]:
    """Sessions matching a name, an id, or an unambiguous id prefix — newest first.

    A name can legitimately match several (a session is forked, or two projects reuse a
    name); the caller decides whether "newest" is a good enough answer.
    """
    exact = [s for s in sessions if s.id == ref or (s.name and s.name == ref)]
    if exact:
        return exact
    if len(ref) >= 6:
        return [s for s in sessions if s.id.startswith(ref)]
    return []


# ---- across the tailnet ----------------------------------------------------------


@dataclass
class Row:
    """One session, stamped with the node that holds it."""

    session: Session
    node: str            # short hostname, as the tailnet knows it
    dns: str             # full name — what `ssh` should be pointed at
    user: str            # login on that node; lab workstations differ from the laptop
    is_self: bool
    node_url: str = ""

    @property
    def ssh_target(self) -> str:
        return f"{self.user}@{self.dns}" if self.user else self.dns


def rollup(nodes: list) -> list[Row]:
    """Every session on every reachable node, running ones first, then newest first."""
    rows: list[Row] = []
    for node in nodes:
        if not node.reachable:
            continue
        for raw in node.sessions or []:
            session = from_dict(raw)
            if not session.id:
                continue
            rows.append(
                Row(session=session, node=node.name, dns=node.dns, user=node.user,
                    is_self=node.is_self, node_url=node.url(""))
            )
    rows.sort(key=lambda r: (not r.session.live, -r.session.updated))
    return rows
