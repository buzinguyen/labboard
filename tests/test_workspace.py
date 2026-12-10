"""Opening sessions in tmux, snapshots, and `labboard://` links.

The link parser gets the adversarial treatment: a `labboard://` URL can be offered by
any web page, and what it leads to is `ssh` and `tmux` being run. Nothing from a link may
reach either as anything but a pattern-checked value naming a session already listed.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time

import pytest

from labboard import cli, config, sessions, tailnet, workspace
from labboard.sessions import Row, Session

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def row(name="nature", sid=SID, node="buzi-pc", user="buzi", is_self=False) -> Row:
    return Row(session=Session(id=sid, name=name, cwd="/code/zoo"), node=node,
               dns=f"{node}.tail.ts.net", user=user, is_self=is_self)


# --- labboard:// links ------------------------------------------------------------


def test_link_round_trips():
    url = workspace.open_url(row(), "work")
    req = workspace.parse_url(url)
    assert (req.host, req.id, req.tmux) == ("buzi-pc.tail.ts.net", SID, "work")


def test_link_without_tmux_leaves_the_default_to_the_handler():
    assert workspace.parse_url(workspace.open_url(row())).tmux == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://open?host=buzi-pc&id=" + SID,                       # wrong scheme
        "labboard://run?host=buzi-pc&id=" + SID,                     # wrong action
        "labboard://open/extra?host=buzi-pc&id=" + SID,              # a path
        "labboard://open?id=" + SID,                                 # no host
        "labboard://open?host=buzi-pc",                              # no id
        "labboard://open?host=-oProxyCommand%3Dtouch%20x&id=" + SID,  # ssh option injection
        "labboard://open?host=buzi-pc%20-oProxyCommand%3Dx&id=" + SID,
        "labboard://open?host=buzi-pc%3Brm%20-rf&id=" + SID,
        "labboard://open?host=a%40b&id=" + SID,                      # smuggled user@
        "labboard://open?host=buzi-pc&id=" + SID + "%3Btouch%20x",   # shell metachar in id
        "labboard://open?host=buzi-pc&id=..%2F..%2Fetc",
        "labboard://open?host=buzi-pc&id=" + SID + "&tmux=-x",        # option-shaped
        "labboard://open?host=buzi-pc&id=" + SID + "&tmux=a%3Bb",
        "labboard://open?host=buzi-pc&id=" + SID + "&tmux=a%20b",
        "labboard://open?host=buzi-pc&id=" + SID + "&tmux=%24(id)",
        "labboard://open?host=buzi-pc&id=" + SID + "&cmd=id",         # unknown field
        "labboard://open?host=buzi-pc&host=evil&id=" + SID,           # repeated field
        "labboard://open?host=buzi-pc&id=" + SID + "&name=x",         # naming is CLI-only
    ],
)
def test_malformed_or_hostile_links_are_refused(url):
    with pytest.raises(workspace.WorkspaceError):
        workspace.parse_url(url)


def test_link_must_name_a_session_actually_listed_on_that_node():
    rows = [row(node="buzi-pc"), row(name="other", sid=SID2, node="ws-4")]
    ok = workspace.match_request(workspace.OpenRequest("BUZI-PC.tail.ts.net", SID), rows)
    assert ok.node == "buzi-pc"
    with pytest.raises(workspace.WorkspaceError):   # right id, wrong machine
        workspace.match_request(workspace.OpenRequest("ws-4.tail.ts.net", SID), rows)
    with pytest.raises(workspace.WorkspaceError):   # a host that is not on the board
        workspace.match_request(workspace.OpenRequest("evil.example.com", SID), rows)


# --- ssh --------------------------------------------------------------------------


def test_remote_command_is_one_quoted_argument():
    argv = workspace.remote_argv(row(user="duynguyen", node="ws-4"), "work")
    assert argv[:3] == ["ssh", "-t", "duynguyen@ws-4.tail.ts.net"]
    assert len(argv) == 4
    # What the remote login shell runs: `sh -lc '<inner>'`, inner fully quoted.
    outer = shlex.split(argv[3])
    assert outer[:2] == ["sh", "-lc"]
    inner = shlex.split(outer[2].split("exec ", 1)[1])
    assert inner == ["labboard", "ws", "open", "--here", "--id", SID, "--tmux", "work"]
    assert ".local/bin" in outer[2]     # where install.sh links the CLI


@pytest.mark.parametrize(
    "bad",
    [
        dict(dns="-oProxyCommand=x"),
        dict(dns="host name"),
        dict(user="root; id"),
        dict(user="-l"),
    ],
)
def test_remote_refuses_odd_hosts_and_users(bad):
    r = row()
    for key, value in bad.items():
        setattr(r, key, value)
    with pytest.raises(workspace.WorkspaceError):
        workspace.remote_argv(r)


def test_remote_refuses_an_option_shaped_tmux_name():
    with pytest.raises(workspace.WorkspaceError):
        workspace.remote_argv(row(), tmux_session="-Lother")


# --- commands and names -----------------------------------------------------------


def test_copy_command_uses_the_name_when_it_is_plain_and_the_id_otherwise():
    assert workspace.open_command(row()) == "labboard ws open nature --on buzi-pc"
    assert workspace.open_command(row(name="")).startswith(f"labboard ws open --id {SID} ")
    assert f"--id {SID}" in workspace.open_command(row(name="two words"))
    assert workspace.open_command(row(), "work").endswith("-t work")


def test_window_name_keeps_the_session_name_except_tmux_separators():
    assert workspace.window_name("odd-conditioned") == "odd-conditioned"
    assert workspace.window_name("two words") == "two words"
    assert workspace.window_name("v1.2:final") == "v1-2-final"
    assert workspace.window_name("  ") == "claude"


def test_resume_command_quotes_its_arguments():
    s = Session(id=SID, cwd="/x")
    assert workspace.resume_command(s) == f"claude --resume {SID}"
    assert workspace.resume_command(s, "two words") == f"claude --resume {SID} --name 'two words'"


def test_desktop_entry_registers_the_scheme_and_runs_in_a_terminal():
    entry = workspace.desktop_entry("/home/u/.local/bin/labboard")
    assert "Exec=/home/u/.local/bin/labboard ws url %u" in entry
    assert "Terminal=true" in entry
    assert "MimeType=x-scheme-handler/labboard;" in entry


def test_handler_install_writes_the_desktop_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(workspace.shutil, "which", lambda _: None)   # no xdg tools needed
    path = workspace.install_handler()
    assert path == tmp_path / "applications" / workspace.DESKTOP_FILE
    assert "x-scheme-handler/labboard" in path.read_text()
    workspace.install_handler(remove=True)
    assert not path.exists()


# --- opening, against a scripted tmux ---------------------------------------------


class FakeTmux:
    """Records tmux calls and answers from a scripted pane list."""

    def __init__(self, panes=()):
        self.panes = list(panes)
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        out = "@9\n" if args[0] in ("new-window", "new-session") else ""
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    def named(self, verb):
        return [c for c in self.calls if c[0] == verb]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    tmux = FakeTmux()
    monkeypatch.setattr(workspace, "_tmux", tmux)
    monkeypatch.setattr(workspace, "panes", lambda: list(tmux.panes))
    monkeypatch.delenv(workspace.TMUX_ENV, raising=False)
    return tmux


def pane(session="claude", window="nature", wid="@1", pid=100, command="bash"):
    return workspace.Pane(session, wid, 0, window, pid, "/x", command)


def test_first_window_creates_the_tmux_session(fake, tmp_path):
    s = Session(id=SID, name="nature", cwd=str(tmp_path))
    opened = workspace.open_local(s)
    [new] = fake.named("new-session")
    assert ("-s", "claude") == new[new.index("-s"):new.index("-s") + 2]
    assert ("-n", "nature") == new[new.index("-n"):new.index("-n") + 2]
    assert ("-c", str(tmp_path)) == new[new.index("-c"):new.index("-c") + 2]
    assert not fake.named("new-window")
    typed = [c for c in fake.named("send-keys") if "-l" in c][0]
    assert typed[-1] == f"claude --resume {SID}"
    assert (opened.tmux, opened.window, opened.created) == ("claude", "nature", True)


def test_later_windows_join_the_existing_tmux_session(fake, tmp_path):
    fake.panes = [pane(window="factory")]
    workspace.open_local(Session(id=SID, name="nature", cwd=str(tmp_path)))
    [new] = fake.named("new-window")
    assert "=claude:" in new          # exact-match target: never `claude-2` by prefix
    assert not fake.named("new-session")


def test_chosen_tmux_session_and_env_default(fake, tmp_path, monkeypatch):
    s = Session(id=SID, name="nature", cwd=str(tmp_path))
    assert workspace.open_local(s, tmux_session="work").tmux == "work"
    monkeypatch.setenv(workspace.TMUX_ENV, "lab")
    assert workspace.open_local(s).tmux == "lab"


def test_unnamed_session_is_named_after_its_window(fake, tmp_path):
    """Window and session must share a name, so an unnamed one is named on the way in."""
    s = Session(id=SID, cwd=str(tmp_path))
    opened = workspace.open_local(s, name="kite")
    typed = [c for c in fake.named("send-keys") if "-l" in c][0]
    assert typed[-1] == f"claude --resume {SID} --name kite"
    assert opened.window == "kite"


def test_named_session_cannot_be_given_a_different_window_name(fake, tmp_path):
    with pytest.raises(workspace.WorkspaceError, match="already named"):
        workspace.open_local(Session(id=SID, name="nature", cwd=str(tmp_path)), name="other")


def test_session_already_running_in_tmux_is_focused_not_resumed_twice(fake, tmp_path, monkeypatch):
    fake.panes = [pane(pid=500, wid="@4")]
    monkeypatch.setattr(workspace, "_ppid", lambda pid: {777: 500}.get(pid, 1))
    s = Session(id=SID, name="nature", cwd=str(tmp_path), status="idle", pid=777)
    opened = workspace.open_local(s)
    assert not opened.created and opened.window_id == "@4"
    assert not fake.named("send-keys") and not fake.named("new-window")


def test_session_running_outside_tmux_is_refused_unless_forced(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "_ppid", lambda pid: 1)
    s = Session(id=SID, name="nature", cwd=str(tmp_path), status="busy", pid=777)
    with pytest.raises(workspace.WorkspaceError, match="outside tmux"):
        workspace.open_local(s)
    assert workspace.open_local(s, force=True).created


def test_existing_window_at_a_shell_is_reused(fake, tmp_path):
    fake.panes = [pane(window="nature", wid="@2", command="bash")]
    opened = workspace.open_local(Session(id=SID, name="nature", cwd=str(tmp_path)))
    assert not opened.created and opened.window_id == "@2"
    typed = [c for c in fake.named("send-keys") if "-l" in c][0]
    assert typed[-1] == f"cd {shlex.quote(str(tmp_path))} && claude --resume {SID}"


def test_never_types_into_a_window_running_something_else(fake, tmp_path):
    fake.panes = [pane(window="nature", command="vim")]
    with pytest.raises(workspace.WorkspaceError, match="vim"):
        workspace.open_local(Session(id=SID, name="nature", cwd=str(tmp_path)))
    assert not fake.named("send-keys")


def test_missing_directory_is_reported_not_created(fake, tmp_path):
    with pytest.raises(workspace.WorkspaceError, match="no longer exists"):
        workspace.open_local(Session(id=SID, name="nature", cwd=str(tmp_path / "gone")))
    assert not fake.calls


@pytest.mark.parametrize("bad", ["-x", "a;b", "a b", "$(id)", ".hidden"])
def test_tmux_session_name_is_checked(fake, tmp_path, bad):
    with pytest.raises(workspace.WorkspaceError):
        workspace.open_local(Session(id=SID, name="n", cwd=str(tmp_path)), tmux_session=bad)
    assert not fake.calls


# --- snapshots --------------------------------------------------------------------


@pytest.fixture
def snap(monkeypatch, tmp_path):
    monkeypatch.setenv(config.CONFIG_ENV, str(tmp_path / "cfg" / "pins.toml"))
    state = {"epoch": "100:1", "entries": []}
    monkeypatch.setattr(workspace, "server_epoch", lambda: state["epoch"])
    monkeypatch.setattr(workspace, "snapshot", lambda sessions=None: list(state["entries"]))
    return state


def entry(window="nature", sid=SID):
    return {"tmux": "claude", "window": window, "index": 0, "id": sid,
            "name": window, "cwd": "/code/zoo"}


def test_save_then_restore_after_the_server_is_gone(snap):
    snap["entries"] = [entry("nature"), entry("factory", SID2)]
    assert len(workspace.save()) == 2
    assert workspace.restorable() is None        # same server: nothing to bring back
    snap["epoch"] = ""                           # reboot — no tmux server at all
    assert [w["window"] for w in workspace.restorable()["window"]] == ["nature", "factory"]


def test_an_empty_layout_never_overwrites_a_snapshot(snap):
    """After a reboot nothing is open. Recording that would erase what `up` restores."""
    snap["entries"] = [entry()]
    workspace.save()
    snap["epoch"], snap["entries"] = "200:2", []
    assert workspace.save() is None
    assert workspace.restorable()["window"][0]["window"] == "nature"


def test_one_window_opened_by_hand_does_not_lose_the_old_layout(snap):
    """The timer fires between a reboot and `ws up`. The pre-reboot layout must survive."""
    snap["entries"] = [entry("nature"), entry("factory", SID2)]
    workspace.save()
    snap["epoch"], snap["entries"] = "200:2", [entry("scratch")]
    workspace.save()
    workspace.save()                             # and keeps surviving later saves
    assert [w["window"] for w in workspace.restorable()["window"]] == ["nature", "factory"]


def test_corrupt_snapshot_is_ignored(snap):
    workspace.snapshot_path().parent.mkdir(parents=True)
    workspace.snapshot_path().write_text("not = [toml")
    snap["epoch"] = ""
    assert workspace.restorable() is None


def test_snapshot_entry_survives_a_new_session_id():
    """`/clear` continues the same named conversation under a new id."""
    listed = [
        Session(id="old-gone", name="other", cwd="/code/zoo", updated=1),
        Session(id="new-1", name="nature", cwd="/code/zoo", updated=5),
        Session(id="new-2", name="nature", cwd="/code/zoo", updated=9),
        Session(id="elsewhere", name="nature", cwd="/code/other", updated=99),
    ]
    assert workspace.resolve_entry(entry(sid="new-1"), listed).id == "new-1"
    assert workspace.resolve_entry(entry(sid="vanished"), listed).id == "new-2"
    assert workspace.resolve_entry({"id": "vanished", "name": "", "cwd": "/code/zoo"}, listed) is None


# --- the CLI ----------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    claude = tmp_path / "claude"
    (claude / "projects").mkdir(parents=True)
    monkeypatch.setenv(sessions.CLAUDE_ENV, str(claude))
    monkeypatch.setenv(config.CONFIG_ENV, str(tmp_path / "pins.toml"))
    monkeypatch.setattr(tailnet, "discover", lambda: [])
    sessions._cache.clear()
    return tmp_path


def test_ws_open_reports_an_unknown_session(cli_env, capsys):
    assert cli.main(["ws", "open", "nope"]) == 1
    assert "no session 'nope'" in capsys.readouterr().err


def test_ws_open_here_never_goes_to_the_network(cli_env, capsys, monkeypatch):
    """What the far end of an ssh hop runs. It must not hop again."""
    monkeypatch.setattr(cli, "_ws_rows", lambda *a, **k: pytest.fail("left this machine"))
    assert cli.main(["ws", "open", "--here", "--id", SID]) == 1
    assert "on this machine" in capsys.readouterr().err


def test_ws_url_refuses_a_hostile_link_before_touching_the_network(cli_env, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_ws_rows", lambda *a, **k: pytest.fail("looked up a bad link"))
    assert cli.main(["ws", "url", "labboard://open?host=-oProxyCommand%3Dx&id=" + SID]) == 1
    assert "invalid host" in capsys.readouterr().err


def test_ws_list_local_is_empty_without_sessions(cli_env, capsys):
    assert cli.main(["ws", "list", "--local"]) == 0
    assert "no sessions" in capsys.readouterr().out


def test_ws_up_with_no_snapshot_says_so(cli_env, capsys, monkeypatch):
    monkeypatch.setattr(workspace, "server_epoch", lambda: "")
    assert cli.main(["ws", "up", "--yes"]) == 1
    assert "nothing to restore" in capsys.readouterr().out


def test_ws_up_does_not_restore_unasked_when_there_is_nobody_to_ask(cli_env, capsys, monkeypatch):
    """Piped or scripted, with no --yes: print the plan and stop. Opening sessions on a
    question nobody answered is exactly how a "dry look" resumes four conversations."""
    listed = [Session(id=SID, name="nature", cwd=str(cli_env))]
    monkeypatch.setattr(sessions, "local_sessions", lambda: listed)
    monkeypatch.setattr(workspace, "restorable", lambda: {"saved": "t", "window": [entry()]})
    monkeypatch.setattr(workspace, "open_local", lambda *a, **k: pytest.fail("opened unasked"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["ws", "up"]) == 1
    out = capsys.readouterr().out
    assert "will open" in out and "--yes" in out


# --- against a real tmux ----------------------------------------------------------


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
def test_real_tmux_window_gets_the_name_directory_and_command(tmp_path, monkeypatch):
    """End to end on a private tmux server, with a stand-in for `claude`."""
    sock = f"labboard-test-{os.getpid()}"
    bindir, work, home = tmp_path / "bin", tmp_path / "proj", tmp_path / "home"
    for d in (bindir, work, home):
        d.mkdir()
    record = tmp_path / "ran"
    fake_claude = bindir / "claude"
    fake_claude.write_text(f'#!/bin/sh\necho "$PWD|$*" > {shlex.quote(str(record))}\nsleep 30\n')
    fake_claude.chmod(0o755)

    monkeypatch.setenv(workspace.SOCKET_ENV, sock)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("HOME", str(home))         # no profile that reorders PATH
    monkeypatch.delenv("TMUX", raising=False)

    try:
        s = Session(id=SID, name="nature", cwd=str(work))
        first = workspace.open_local(s, tmux_session="t")
        second = workspace.open_local(Session(id=SID2, cwd=str(work)), tmux_session="t", name="kite")
        assert first.created and second.created

        deadline = time.time() + 10
        while not record.exists() and time.time() < deadline:
            time.sleep(0.1)

        names = {p.window: p for p in workspace.panes()}
        assert set(names) == {"nature", "kite"}
        assert names["nature"].session == "t"
        assert os.path.realpath(names["nature"].path) == os.path.realpath(work)
        assert workspace.server_epoch()
        ran = record.read_text().strip()
        assert ran.split("|")[1].startswith("--resume ")
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, check=False)
