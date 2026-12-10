"""Command line interface.

`labboard pin add` is the agent-facing half: a session that just produced artifacts
registers the directory itself, so the board fills in without manual curation. It
writes only to this machine's own pins.toml — no network, no credentials.

`labboard ws` is the one group that acts on something other than labboard's own config:
it opens Claude Code sessions in tmux windows. See `workspace.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path

from . import config, media, project, tasks
from .browse import human_size

DEFAULT_PORT = 8765


def _cmd_serve(args) -> int:
    import uvicorn

    if args.reload:
        # The reloader needs an import string, so pass the port via the environment.
        import os

        os.environ["LABBOARD_PORT"] = str(args.port)
        uvicorn.run(
            "labboard.__main__:app", host=args.host, port=args.port, reload=True, factory=False
        )
    else:
        from .app import create_app

        uvicorn.run(create_app(self_port=args.port), host=args.host, port=args.port)
    return 0


def _cmd_pin_add(args) -> int:
    path = Path(args.path).expanduser()
    is_project = args.project is not None
    kind = config.PROJECT if is_project else config.ARTIFACT
    slug = (args.project or "") if is_project else (args.belongs_to or "")
    try:
        pin = config.add_pin(
            path,
            title=args.title or "",
            tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
            note=args.note or "",
            kind=kind,
            project=slug,
            main=bool(args.main),
        )
    except (NotADirectoryError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    label = "project" if pin.is_project else "pinned"
    print(f"{label} {pin.id}  {pin.title}\n        {pin.path}")
    if pin.is_project:
        role = "main — this device owns its tickets" if pin.main else "facilitator"
        print(f"        project {pin.project} · {role}")
        tdir = tasks.tasks_dir(pin.root)
        if not tdir.is_dir():
            print(f"        note: {tdir} does not exist yet — tickets go there")
    return 0


def _cmd_pin_list(args) -> int:
    pins = config.load_pins()
    if not args.all:
        pins = [p for p in pins if not p.archived]

    if args.json:
        print(json.dumps([{**p.to_dict(), "exists": p.exists} for p in pins], indent=2))
        return 0
    if not pins:
        print("no pins")
        return 0

    width = max(len(p.title) for p in pins)
    for pin in pins:
        flag = "-" if pin.archived else (" " if pin.exists else "!")
        kind = "P" if pin.is_project else " "
        print(f"{flag}{kind} {pin.id}  {pin.title:<{width}}  {pin.path}")

    notes = []
    if any(not p.exists for p in pins):
        notes.append("! = pinned directory is missing or unreadable")
    if any(p.is_project for p in pins):
        notes.append("P = project pin (tickets only; no files are served)")
    if args.all and any(p.archived for p in pins):
        notes.append("- = archived")
    if notes:
        print("\n" + "\n".join(notes), file=sys.stderr)
    return 0


def _resolve_id(target: str) -> str | None:
    """Accept either a pin id or a path — agents often only know the path."""
    if any(p.id == target for p in config.load_pins()):
        return target
    candidate = Path(target).expanduser()
    if candidate.exists():
        pin_id = config.make_id(candidate.resolve())
        if any(p.id == pin_id for p in config.load_pins()):
            return pin_id
    return None


def _cmd_pin_archive(args) -> int:
    pin_id = _resolve_id(args.id_or_path)
    if pin_id is None or not config.set_archived(pin_id, not args.restore):
        print(f"error: no pin matching {args.id_or_path!r}", file=sys.stderr)
        return 1
    print(f"{'restored' if args.restore else 'archived'} {pin_id}")
    return 0


def _cmd_scan(args) -> int:
    specs, problems = project.collect([Path(r) for r in args.roots], max_depth=args.depth)

    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)

    if not specs:
        print(f"no {project.MANIFEST_NAME} manifests found")
        return 0 if not problems else 1

    added = skipped = 0
    for spec in specs:
        if not spec.exists:
            print(f"  skip  {spec.path}  (declared but does not exist)")
            skipped += 1
            continue
        label = f"project {spec.project}" if spec.kind == "project" else spec.title
        if args.dry_run:
            print(f"  would pin  {label}  {spec.path}")
        else:
            # unarchive=False: a scan must not resurrect pins deliberately archived.
            config.add_pin(spec.path, title=spec.title, tags=spec.tags, note=spec.note,
                           unarchive=False, kind=spec.kind, project=spec.project,
                           main=spec.main)
            print(f"  pinned  {label}  {spec.path}")
        added += 1

    verb = "would pin" if args.dry_run else "pinned"
    print(f"\n{verb} {added}, skipped {skipped}")
    return 0


def _cmd_pin_rm(args) -> int:
    target = args.id_or_path
    if config.remove_pin(target):
        print(f"removed {target}")
        return 0

    # Accept a path as well as an id — friendlier for agents that only know the path.
    candidate = Path(target).expanduser()
    if candidate.exists() and config.remove_pin(config.make_id(candidate.resolve())):
        print(f"removed pin for {candidate.resolve()}")
        return 0

    print(f"error: no pin matching {target!r}", file=sys.stderr)
    return 1


def _cmd_tasks(args) -> int:
    """This machine's tickets. Local only — no network, no other devices."""
    from . import board, lint

    views = [v for v in board.local_projects() if not args.project or v.slug == args.project]
    if args.json:
        print(json.dumps([v.to_dict() for v in views], indent=2))
        return 0
    if not views:
        print("no project pins on this machine"
              if not args.project else f"no project pinned as {args.project!r}")
        return 1

    errors = warnings = 0

    for view in views:
        role = "main" if view.main else "facilitator"
        print(f"{view.slug}  ({role})  {view.path}")
        if not view.tickets and not view.receipts:
            print(f"    no tickets — write one to {tasks.tasks_dir(Path(view.path))}")
        for ticket in view.tickets:
            runs = f"  runs {', '.join(ticket.runs)}" if ticket.runs else ""
            print(f"    {ticket.status:<8} {ticket.id:<8} {ticket.title}{runs}")
        for receipt in view.receipts:
            print(f"    outbox   {receipt.id:<8} {receipt.title}  → {receipt.task or '?'}")

        n_err, n_warn = lint.summarize(view.problems)
        errors += n_err
        warnings += n_warn

        if args.check and view.problems:
            print()
            for problem in view.problems:
                mark = "ERROR" if problem.level == lint.ERROR else "warn "
                where = f"{problem.where}: " if problem.where else ""
                # stdout, not stderr: under --check these lines ARE the output, and
                # splitting streams interleaves them arbitrarily with the listing.
                print(f"    {mark}  {where}{problem.message}")
        elif view.problems:
            print(f"    ({n_err} error{'' if n_err == 1 else 's'}, "
                  f"{n_warn} warning{'' if n_warn == 1 else 's'} — run with --check)")
        print()

    if not args.check:
        return 0

    if errors or warnings:
        print(f"{errors} error(s), {warnings} warning(s)")
    else:
        print("all tickets well-formed")
    # Errors fail the command so a hook or a session-end check can act on it;
    # warnings are advisory and must not block finishing work.
    return 1 if errors else 0


def _cmd_inbox(args) -> int:
    """Results other devices reported for a project, so the main device can fold them in.

    This is the whole cross-device handoff: the facilitator wrote a receipt to its own
    disk, and this pulls that text over HTTP. No files move, and nothing is written on
    either side — the agent reading this output is what updates the ticket.
    """
    import asyncio

    from . import board, tailnet

    nodes = asyncio.run(tailnet.gather(self_port=args.port))
    rollups = [r for r in board.rollup(nodes) if not args.project or r.slug == args.project]

    if not rollups:
        known = ", ".join(sorted(r.slug for r in board.rollup(nodes))) or "none"
        print(f"error: no project {args.project!r} on the tailnet (known: {known})",
              file=sys.stderr)
        return 1

    pending = [(r, rec) for r in rollups for rec in (r.receipts if args.all else r.pending)]

    if args.json:
        print(json.dumps(
            [{**rec.to_dict(), "project": r.slug, "node": rec.node} for r, rec in pending],
            indent=2,
        ))
        return 0

    if not pending:
        print("nothing waiting" + ("" if args.all else " (use --all to include acknowledged)"))
        return 0

    for entry, rec in pending:
        print(f"--- {entry.slug} · {rec.id} · from {rec.node}"
              f"{' · ' + rec.run if rec.run else ''}"
              f"{' → ' + rec.task if rec.task else ''}")
        if rec.title:
            print(f"    {rec.title}")
        for link in rec.artifact_links:
            print(f"    artifacts: {link['label']}" + (f"  {link['url']}" if link.get("url")
                  else "  (not under any pin — not viewable)"))
        if rec.body.strip():
            for line in rec.body.strip().splitlines():
                print(f"    {line}")
        print()

    print(f"{len(pending)} waiting. Fold each into its ticket, then add its id to the "
          f"ticket's `acked:` list so it stops showing as pending.", file=sys.stderr)
    return 0


# ---- ws: Claude sessions in tmux -------------------------------------------------


def _ws_rows(port: int, local_only: bool = False) -> tuple[list, list]:
    """(rows, nodes) — every session on the tailnet, or just this machine's."""
    import asyncio
    import getpass

    from . import sessions, tailnet

    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = ""
    host = socket.gethostname()
    local = {
        "hostname": host, "pins": [], "projects": [], "user": user,
        "sessions": [s.to_dict() for s in sessions.local_sessions()],
    }
    if local_only:
        me = tailnet.Node(name=host, dns=host, ip="", online=True, is_self=True)
        nodes = [tailnet._apply(me, local)]
    else:
        nodes = asyncio.run(tailnet.gather(self_port=port, local=local))
    return sessions.rollup(nodes), nodes


def _is_this_host(name: str) -> bool:
    me = socket.gethostname().lower()
    name = name.lower()
    return name in (me, "localhost", ".") or name.split(".")[0] == me.split(".")[0]


def _match_host(rows: list, wanted: str) -> list:
    """Rows on the node `wanted` names — exactly, else by unambiguous substring."""
    wanted = wanted.lower()
    exact = [r for r in rows if wanted in (r.node.lower(), r.dns.lower())]
    if exact:
        return exact
    partial = [r for r in rows if wanted in r.node.lower()]
    return partial if len({r.node for r in partial}) == 1 else []


def _age(ts: float) -> str:
    from .browse import human_age

    return human_age(ts) if ts else "—"


def _print_rows(rows: list, numbered: bool = False) -> None:
    if not rows:
        print("no sessions")
        return
    table = []
    for i, row in enumerate(rows, 1):
        s = row.session
        table.append((
            str(i) if numbered else "",
            "●" if s.live else " ",
            s.name or f"({s.label})",
            row.node + ("" if not row.is_self else " *"),
            s.project or "",
            _age(s.updated),
            s.status or "",
            s.cwd,
        ))
    widths = [max(len(r[c]) for r in table) for c in range(7)]
    for r in table:
        lead = f"{r[0]:>{widths[0]}}  " if numbered else ""
        print(f"{lead}{r[1]} {r[2]:<{widths[2]}}  {r[3]:<{widths[3]}}  {r[4]:<{widths[4]}}  "
              f"{r[5]:<{widths[5]}}  {r[6]:<{widths[6]}}  {r[7]}".rstrip())


def _cmd_ws_list(args) -> int:
    rows, nodes = _ws_rows(args.port, local_only=args.local)
    if not args.all:
        rows = [r for r in rows if r.session.name]
    if args.json:
        print(json.dumps(
            [{**r.session.to_dict(), "node": r.node, "dns": r.dns, "user": r.user}
             for r in rows], indent=2))
        return 0
    _print_rows(rows)
    notes = ["● = running now    * = this machine"]
    if not args.all:
        notes.append("unnamed sessions hidden — add --all")
    old = [n.name for n in nodes if n.reachable and n.sessions is None]
    if old:
        notes.append(f"no session listing from {', '.join(old)} — labboard there needs updating")
    down = [n.name for n in nodes if n.online and not n.reachable]
    if down:
        notes.append(f"not reachable: {', '.join(down)}")
    print("\n" + "\n".join(notes), file=sys.stderr)
    return 0


def _open_here(session, args) -> int:
    from . import workspace

    opened = workspace.open_local(
        session, tmux_session=args.tmux or "", name=args.name or "", force=args.force
    )
    verb = "opened" if opened.created else "found"
    print(f"{verb} {session.label} → tmux {opened.tmux}:{opened.window}"
          + (f"  ({opened.note})" if opened.note else ""))
    if args.no_attach:
        return 0
    return workspace.attach(opened.tmux, opened.window_id)


def _open_row(row, args) -> int:
    """Open one listed session: here if it lives here, over ssh if it does not."""
    from . import sessions, workspace

    if row.is_self:
        # Re-read locally: the listing drops the pid, and liveness needs it.
        session = next((s for s in sessions.local_sessions() if s.id == row.session.id), None)
        if session is None:
            raise workspace.WorkspaceError("that session is no longer on this machine")
        return _open_here(session, args)

    argv = workspace.remote_argv(row, tmux_session=args.tmux or "", name=args.name or "")
    print(f"{row.session.label} lives on {row.node} — connecting…", file=sys.stderr)
    os.execvp(argv[0], argv)
    return 1  # unreachable


def _cmd_ws_open(args) -> int:
    from . import sessions, workspace

    ref = args.id or args.ref
    if not ref:
        return _cmd_ws_pick(args)

    try:
        # This machine first, with no network: the common case is opening your own.
        if args.here or not args.on or _is_this_host(args.on):
            matches = sessions.find(sessions.local_sessions(), ref)
            if matches:
                if len(matches) > 1:
                    print(f"note: {len(matches)} sessions here match {ref!r}; "
                          "opening the most recent", file=sys.stderr)
                return _open_here(matches[0], args)
            if args.here or args.on:
                raise workspace.WorkspaceError(f"no session {ref!r} on this machine")

        rows, _ = _ws_rows(args.port)
        wanted = {s.id for s in sessions.find([r.session for r in rows], ref)}
        rows = [r for r in rows if r.session.id in wanted]
        if args.on:
            rows = _match_host(rows, args.on)
        if not rows:
            where = f" on {args.on}" if args.on else " on any reachable machine"
            raise workspace.WorkspaceError(
                f"no session {ref!r}{where} — `labboard ws list --all` shows what exists")
        hosts = sorted({r.node for r in rows})
        if len(hosts) > 1:
            raise workspace.WorkspaceError(
                f"{ref!r} exists on {', '.join(hosts)} — say which with --on <host>")
        return _open_row(rows[0], args)
    except workspace.WorkspaceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_ws_pick(args) -> int:
    """List every session and open the one chosen. The terminal twin of /sessions."""
    from . import workspace

    rows, _ = _ws_rows(args.port, local_only=getattr(args, "local", False))
    if not getattr(args, "all", False):
        rows = [r for r in rows if r.session.name]
    if not rows:
        print("no named sessions — `labboard ws list --all` shows unnamed ones")
        return 1
    _print_rows(rows, numbered=True)
    if not sys.stdin.isatty():
        return 0
    try:
        answer = input("\nopen which? (number, or Enter to cancel) ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return 0
    if not answer:
        return 0
    if not answer.isdigit() or not 1 <= int(answer) <= len(rows):
        print(f"error: not one of 1–{len(rows)}", file=sys.stderr)
        return 1
    try:
        return _open_row(rows[int(answer) - 1], args)
    except workspace.WorkspaceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_ws_save(args) -> int:
    from . import workspace

    try:
        entries = workspace.save()
    except workspace.WorkspaceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.quiet:
        return 0
    if entries is None:
        print("no Claude session is open in tmux — left the last snapshot untouched")
        return 0
    for e in entries:
        print(f"  {e['tmux']}:{e['window']:<24} {e['cwd']}")
    print(f"saved {len(entries)} window(s) to {workspace.snapshot_path()}")
    return 0


def _cmd_ws_up(args) -> int:
    """Rebuild the tmux windows that were open before the tmux server last went away."""
    from . import sessions, workspace

    data = workspace.restorable()
    if data is None:
        print("nothing to restore — no snapshot from before the current tmux server.\n"
              "`labboard ws save` records one; the labboard-ws-save timer does it for you.")
        return 1

    local = sessions.local_sessions()
    plan = []
    for entry in data["window"]:
        session = workspace.resolve_entry(entry, local)
        target = f"{entry.get('tmux', '?')}:{entry.get('window', '?')}"
        if args.tmux and entry.get("tmux") != args.tmux:
            continue
        plan.append((entry, session, target))

    print(f"snapshot from {data.get('saved', '?')}:")
    for entry, session, target in plan:
        if session is None:
            state = "MISSING — transcript is gone, will skip"
        elif session.live:
            state = "already running"
        else:
            state = "will open"
        print(f"  {target:<28} {state:<18} {entry.get('cwd', '')}")
    todo = [(e, s) for e, s, _ in plan if s is not None]
    if not todo:
        print("nothing to open")
        return 1

    if not args.yes:
        # Resuming conversations is never something to do on an unanswered question:
        # with nobody to ask (a script, a pipe), show the plan and stop.
        if not sys.stdin.isatty():
            print("\nnot restoring without confirmation — rerun with --yes")
            return 1
        try:
            if input("\nrestore these? [Y/n] ").strip().lower() not in ("", "y", "yes"):
                return 0
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

    first = None
    failed = 0
    for entry, session in todo:
        try:
            opened = workspace.open_local(
                session,
                tmux_session=str(entry.get("tmux") or ""),
                name="" if session.name else str(entry.get("window") or ""),
            )
            first = first or opened
            print(f"  {opened.tmux}:{opened.window}"
                  + (f"  ({opened.note})" if opened.note else ""))
        except workspace.WorkspaceError as exc:
            failed += 1
            print(f"  skipped {session.label}: {exc}", file=sys.stderr)

    if first is None:
        return 1
    if args.no_attach:
        return 1 if failed else 0
    return workspace.attach(first.tmux, first.window_id)


def _cmd_ws_url(args) -> int:
    """Handle a `labboard://` link — what the browser launches, in a fresh terminal."""
    from . import workspace

    try:
        request = workspace.parse_url(args.url)
        rows, _ = _ws_rows(args.port)
        row = workspace.match_request(request, rows)
        args.tmux, args.name, args.force, args.no_attach = request.tmux, "", False, False
        return _open_row(row, args)
    except workspace.WorkspaceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        # This runs in a terminal that closes the moment we return; without a pause
        # the message above would never be seen.
        if sys.stdin.isatty():
            try:
                input("\npress Enter to close ")
            except (EOFError, KeyboardInterrupt):
                pass
        return 1


def _cmd_ws_handler(args) -> int:
    from . import workspace

    try:
        path = workspace.install_handler(remove=args.remove)
    except workspace.WorkspaceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.remove:
        print(f"removed {path}")
    else:
        print(f"registered {workspace.URL_SCHEME}:// links on this machine\n        {path}\n"
              "        the browser asks once before it opens the first one")
    return 0


def _cmd_cache(args) -> int:
    if args.clear:
        media.clear_cache()
        print("cache cleared")
        return 0
    size, count = media.cache_usage()
    print(f"{human_size(size)} across {count} files at {media.cache_root()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="labboard", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the web service")
    serve.add_argument("--host", default="127.0.0.1",
                       help="bind address (default 127.0.0.1; expose via `tailscale serve`)")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--reload", action="store_true", help="auto-reload for development")
    serve.set_defaults(func=_cmd_serve)

    pin = sub.add_parser("pin", help="manage pinned directories")
    pin_sub = pin.add_subparsers(dest="pin_command", required=True)

    add = pin_sub.add_parser("add", help="register a directory (idempotent)")
    add.add_argument("path")
    add.add_argument("--title", help="display name (defaults to the directory name)")
    add.add_argument("--tags", help="comma-separated")
    add.add_argument("--note", help="one-line description")
    add.add_argument(
        "--project", metavar="SLUG", nargs="?", const="",
        help="register a PROJECT pin: read tickets from docs/log/tasks, serve no files. "
             "SLUG joins this repo to itself on other devices (default: directory name)",
    )
    add.add_argument(
        "--main", action="store_true",
        help="this device owns the project's tickets (exactly one device should)",
    )
    add.add_argument(
        "--belongs-to", metavar="SLUG", dest="belongs_to",
        help="artifact pins: which project's outputs these are, so the dashboard "
             "can show them beside its tickets",
    )
    add.set_defaults(func=_cmd_pin_add)

    listing = pin_sub.add_parser("list", help="list pins")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--all", action="store_true", help="include archived pins")
    listing.set_defaults(func=_cmd_pin_list)

    archive = pin_sub.add_parser("archive", help="hide a pin without deleting it")
    archive.add_argument("id_or_path")
    archive.set_defaults(func=_cmd_pin_archive, restore=False)

    restore = pin_sub.add_parser("restore", help="bring an archived pin back")
    restore.add_argument("id_or_path")
    restore.set_defaults(func=_cmd_pin_archive, restore=True)

    remove = pin_sub.add_parser("rm", help="delete a pin permanently (prefer `archive`)")
    remove.add_argument("id_or_path")
    remove.set_defaults(func=_cmd_pin_rm)

    scan = sub.add_parser(
        "scan",
        help=f"register pins declared in {project.MANIFEST_NAME} manifests",
        description=project.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    scan.add_argument("roots", nargs="+", help="directories to search for manifests")
    scan.add_argument("--depth", type=int, default=project.DEFAULT_MAX_DEPTH,
                      help=f"how deep to search (default {project.DEFAULT_MAX_DEPTH})")
    scan.add_argument("--dry-run", action="store_true", help="show what would be pinned")
    scan.set_defaults(func=_cmd_scan)

    tasks_cmd = sub.add_parser(
        "tasks",
        help="this machine's tickets (local; no network)",
        description=tasks.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tasks_cmd.add_argument("project", nargs="?", help="limit to one project slug")
    tasks_cmd.add_argument("--json", action="store_true")
    tasks_cmd.add_argument(
        "--check", action="store_true",
        help="validate every ticket and list what is wrong; exits non-zero on errors. "
             "Run this before ending a session that touched a ticket.",
    )
    tasks_cmd.set_defaults(func=_cmd_tasks)

    inbox = sub.add_parser(
        "inbox",
        help="results other devices reported for a project, to fold into its tickets",
    )
    inbox.add_argument("project", nargs="?", help="project slug (default: all projects)")
    inbox.add_argument("--all", action="store_true",
                       help="include receipts already acknowledged via `acked:`")
    inbox.add_argument("--json", action="store_true")
    inbox.add_argument("--port", type=int, default=DEFAULT_PORT,
                       help="local labboard port, for querying this node without TLS")
    inbox.set_defaults(func=_cmd_inbox)

    ws = sub.add_parser(
        "ws",
        help="Claude Code sessions: list them across devices, open one in tmux",
        description=(
            "A Claude session and a tmux window are the same thing under the same name.\n"
            "With no subcommand, lists every session and opens the one you pick.\n\n"
            "  labboard ws                      pick from a list\n"
            "  labboard ws open nature          open by name (ssh's to its machine if needed)\n"
            "  labboard ws up                   rebuild the windows a reboot wiped\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ws.set_defaults(func=_cmd_ws_pick, port=DEFAULT_PORT, tmux="", name="", force=False,
                    no_attach=False, all=False, local=False)
    ws_sub = ws.add_subparsers(dest="ws_command")

    def _open_flags(p):
        p.add_argument("-t", "--tmux", default="", metavar="SESSION",
                       help="tmux session to put the window in "
                            "(default: $LABBOARD_TMUX, else `claude`)")
        p.add_argument("--name", default="",
                       help="name for a session that has none (becomes the window name too)")
        p.add_argument("--no-attach", action="store_true",
                       help="create the window but stay in this shell")
        p.add_argument("--force", action="store_true",
                       help="open even if the session is already running outside tmux")
        p.add_argument("--port", type=int, default=DEFAULT_PORT, help=argparse.SUPPRESS)

    ws_list = ws_sub.add_parser("list", help="every session on every device")
    ws_list.add_argument("--all", action="store_true", help="include unnamed sessions")
    ws_list.add_argument("--local", action="store_true", help="this machine only; no network")
    ws_list.add_argument("--json", action="store_true")
    ws_list.add_argument("--port", type=int, default=DEFAULT_PORT, help=argparse.SUPPRESS)
    ws_list.set_defaults(func=_cmd_ws_list)

    ws_open = ws_sub.add_parser("open", help="open one session in a tmux window and attach")
    ws_open.add_argument("ref", nargs="?", help="session name, id, or id prefix")
    ws_open.add_argument("--id", help="session id (when the name is ambiguous or absent)")
    ws_open.add_argument("--on", metavar="HOST", help="the machine that holds it")
    ws_open.add_argument("--here", action="store_true",
                         help="this machine only — never ssh elsewhere")
    ws_open.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    _open_flags(ws_open)
    ws_open.set_defaults(func=_cmd_ws_open)

    ws_pick = ws_sub.add_parser("pick", help="list sessions and open the one you choose")
    ws_pick.add_argument("--all", action="store_true", help="include unnamed sessions")
    ws_pick.add_argument("--local", action="store_true", help="this machine only")
    _open_flags(ws_pick)
    ws_pick.set_defaults(func=_cmd_ws_pick)

    ws_save = ws_sub.add_parser(
        "save", help="record which sessions are open in which tmux windows")
    ws_save.add_argument("--quiet", action="store_true")
    ws_save.set_defaults(func=_cmd_ws_save)

    ws_up = ws_sub.add_parser(
        "up", help="reopen the windows recorded before the tmux server last went away")
    ws_up.add_argument("-t", "--tmux", default="", metavar="SESSION",
                       help="restore only this tmux session")
    ws_up.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    ws_up.add_argument("--no-attach", action="store_true")
    ws_up.set_defaults(func=_cmd_ws_up)

    ws_url = ws_sub.add_parser("url", help="open a labboard:// link (what the browser calls)")
    ws_url.add_argument("url")
    ws_url.add_argument("--port", type=int, default=DEFAULT_PORT, help=argparse.SUPPRESS)
    ws_url.set_defaults(func=_cmd_ws_url)

    ws_handler = ws_sub.add_parser(
        "handler", help="make labboard:// links in the browser open a terminal here")
    ws_handler.add_argument("--remove", action="store_true")
    ws_handler.set_defaults(func=_cmd_ws_handler)

    cache = sub.add_parser("cache", help="inspect or clear derived thumbnails/transcodes")
    cache.add_argument("--clear", action="store_true")
    cache.set_defaults(func=_cmd_cache)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
