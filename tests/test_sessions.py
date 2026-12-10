"""Claude session discovery.

Two things are load-bearing. The listing must be cheap on transcripts that run to
hundreds of megabytes, and it must publish metadata only — a transcript's content is
the most private thing on the machine and none of it may reach `/api/node`.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from labboard import config, sessions, tailnet
from labboard.app import create_app

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "the launch code is 0451"


def _line(**record) -> str:
    return json.dumps(record) + "\n"


def write_transcript(home, cwd, sid=SID, title=None, extra="", pad=0):
    folder = home / "projects" / sessions.slugify(str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    body = _line(type="user", cwd=str(cwd), sessionId=sid, message={"content": SECRET})
    body += "x" * pad + "\n" if pad else ""
    body += extra
    if title is not None:
        body += _line(type="custom-title", customTitle=title, sessionId=sid)
    path = folder / f"{sid}.jsonl"
    path.write_text(body)
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    (claude / "projects").mkdir(parents=True)
    (claude / "sessions").mkdir()
    monkeypatch.setenv(sessions.CLAUDE_ENV, str(claude))
    monkeypatch.setenv(config.CONFIG_ENV, str(tmp_path / "pins.toml"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(tailnet, "discover", lambda: [])
    sessions._cache.clear()
    return claude


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "code" / "safe_mjlab_zoo"
    path.mkdir(parents=True)
    return path


# --- reading a transcript ---------------------------------------------------------


def test_named_session_is_listed_with_its_directory(home, repo):
    write_transcript(home, repo, title="nature")
    [s] = sessions.local_sessions()
    assert (s.id, s.name, s.cwd) == (SID, "nature", str(repo))
    assert not s.live


def test_the_latest_title_wins(home, repo):
    write_transcript(
        home, repo, title="second",
        extra=_line(type="custom-title", customTitle="first", sessionId=SID),
    )
    assert sessions.local_sessions()[0].name == "second"


def test_a_message_that_mentions_the_marker_is_not_a_title(home, repo):
    """Only a record of *type* custom-title names a session — not prose quoting one."""
    write_transcript(
        home, repo,
        extra=_line(type="user", message={"content": 'look for "custom-title" lines'}),
    )
    assert sessions.local_sessions()[0].name == ""


def test_unnamed_session_is_labelled_by_directory(home, repo):
    write_transcript(home, repo)
    [s] = sessions.local_sessions()
    assert s.name == "" and s.label == "safe_mjlab_zoo"


def test_title_is_found_in_the_tail_of_a_large_transcript(home, repo):
    write_transcript(home, repo, title="big", pad=sessions.HEAD_BYTES + sessions.TAIL_BYTES + 5000)
    assert sessions.local_sessions()[0].name == "big"


def test_title_buried_before_the_tail_is_still_found(home, repo):
    """Named long ago, with megabytes since: one full pass must still find it."""
    early = _line(type="custom-title", customTitle="buried", sessionId=SID)
    filler = "y" * (sessions.HEAD_BYTES + 10) + "\n" + early + "z" * (sessions.TAIL_BYTES * 2) + "\n"
    write_transcript(home, repo, extra=filler)
    assert sessions.local_sessions()[0].name == "buried"


def test_start_directory_wins_over_a_later_cd(home, repo, tmp_path):
    """A session can `cd`; `--resume` needs where it *started*, which is the folder
    its transcript is filed under."""
    elsewhere = tmp_path / "elsewhere"
    path = write_transcript(home, repo, title="t")
    path.write_text(
        _line(type="user", cwd=str(elsewhere), sessionId=SID)
        + _line(type="user", cwd=str(repo), sessionId=SID)
        + _line(type="custom-title", customTitle="t", sessionId=SID)
    )
    sessions._cache.clear()
    assert sessions.local_sessions()[0].cwd == str(repo)


def test_directory_is_recovered_from_the_folder_name_when_the_transcript_lacks_it(home, repo):
    """`_` and `-` encode identically, so decoding has to consult the real disk."""
    path = write_transcript(home, repo, title="t")
    path.write_text(_line(type="custom-title", customTitle="t", sessionId=SID))
    sessions._cache.clear()
    assert sessions.local_sessions()[0].cwd == str(repo)


def test_subagent_transcripts_are_not_sessions(home, repo):
    main = write_transcript(home, repo, title="t")
    (main.parent / "agent-abc.jsonl").write_text(_line(type="user", cwd=str(repo)))
    (main.parent / SID / "subagents").mkdir(parents=True)
    (main.parent / SID / "subagents" / "x.jsonl").write_text(_line(type="user", cwd=str(repo)))
    assert [s.id for s in sessions.local_sessions()] == [SID]


def test_unchanged_transcript_is_not_reread(home, repo, monkeypatch):
    write_transcript(home, repo, title="t")
    sessions.local_sessions()
    monkeypatch.setattr(sessions, "_read", lambda *a: pytest.fail("re-read an unchanged file"))
    assert sessions.local_sessions()[0].name == "t"


def test_changed_transcript_is_reread(home, repo):
    path = write_transcript(home, repo, title="old")
    sessions.local_sessions()
    with path.open("a") as fh:
        fh.write(_line(type="custom-title", customTitle="new", sessionId=SID))
    assert sessions.local_sessions()[0].name == "new"


def test_no_claude_directory_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv(sessions.CLAUDE_ENV, str(tmp_path / "absent"))
    assert sessions.local_sessions() == []


# --- liveness ---------------------------------------------------------------------


def _register(home, sid, pid, **extra):
    (home / "sessions" / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": sid, "status": "idle", **extra})
    )


def test_running_session_reports_its_status(home, repo):
    write_transcript(home, repo, title="t")
    _register(home, SID, os.getpid())
    [s] = sessions.local_sessions()
    assert s.live and s.status == "idle" and s.pid == os.getpid()


def test_registration_left_by_a_dead_process_is_ignored(home, repo):
    write_transcript(home, repo, title="t")
    _register(home, SID, 2**22 + 12345)  # beyond pid_max on a default kernel
    assert not sessions.local_sessions()[0].live


def test_only_a_user_chosen_name_counts_from_the_registration(home, repo):
    """Claude derives a label and writes an AI title for every session; neither is a
    name anyone would ask for."""
    write_transcript(home, repo)
    _register(home, SID, os.getpid(), name="Tmux persistence chat", nameSource="auto")
    assert sessions.local_sessions()[0].name == ""
    _register(home, SID, os.getpid(), name="mine", nameSource="user")
    assert sessions.local_sessions()[0].name == "mine"


# --- projects ---------------------------------------------------------------------


def test_session_is_matched_to_the_project_containing_it(home, repo):
    config.add_pin(repo, kind=config.PROJECT, project="robot-safety-sandbox", main=True)
    sub = repo / "scripts"
    sub.mkdir()
    write_transcript(home, repo, title="nature")
    write_transcript(home, sub, sid=SID2, title="scripts")
    assert {s.name: s.project for s in sessions.local_sessions()} == {
        "nature": "robot-safety-sandbox", "scripts": "robot-safety-sandbox",
    }


def test_sibling_directory_with_a_shared_prefix_is_not_the_project(home, repo):
    config.add_pin(repo, kind=config.PROJECT, project="zoo", main=True)
    sibling = repo.parent / "safe_mjlab_zoo_v2"
    sibling.mkdir()
    write_transcript(home, sibling, title="other")
    assert sessions.local_sessions()[0].project == ""


# --- lookup -----------------------------------------------------------------------


def test_find_by_name_id_and_prefix(home, repo):
    write_transcript(home, repo, title="nature")
    listed = sessions.local_sessions()
    assert sessions.find(listed, "nature")[0].id == SID
    assert sessions.find(listed, SID)[0].id == SID
    assert sessions.find(listed, SID[:8])[0].id == SID
    assert sessions.find(listed, SID[:3]) == []     # too short to be a deliberate prefix
    assert sessions.find(listed, "nope") == []


# --- what leaves the machine ------------------------------------------------------


def test_node_payload_carries_metadata_and_no_transcript_content(home, repo):
    write_transcript(home, repo, title="nature")
    with TestClient(create_app()) as client:
        resp = client.get("/api/node")
    assert resp.status_code == 200
    [entry] = resp.json()["sessions"]
    assert set(entry) == {"id", "name", "cwd", "updated", "size", "status", "project"}
    assert SECRET not in resp.text
    assert "pid" not in entry


def test_sessions_page_lists_sessions_with_a_link_and_a_command(home, repo):
    write_transcript(home, repo, title="nature")
    write_transcript(home, repo.parent, sid=SID2)
    with TestClient(create_app()) as client:
        resp = client.get("/sessions")
    assert resp.status_code == 200
    assert "nature" in resp.text
    assert f"labboard://open?host=" in resp.text and SID in resp.text
    assert "labboard ws open nature --on" in resp.text
    assert "Unnamed sessions" in resp.text
    assert SECRET not in resp.text


def test_sessions_page_has_no_route_that_opens_anything(home):
    """Opening happens on the viewer's machine. The service must not grow a way to
    start a process — it is reachable by every device on the tailnet."""
    app = create_app()
    mutating = {
        route.path for route in app.routes
        if getattr(route, "methods", None) and route.methods - {"GET", "HEAD"}
    }
    assert not any("session" in path or "ws" in path for path in mutating)


def test_rollup_skips_old_and_unreachable_nodes():
    old = tailnet.Node(name="old", dns="old.ts.net", ip="", online=True, reachable=True)
    down = tailnet.Node(name="down", dns="down.ts.net", ip="", online=True,
                        sessions=[{"id": SID, "name": "ghost"}])
    live = tailnet.Node(name="ws-4", dns="ws-4.ts.net", ip="", online=True, reachable=True,
                        user="duynguyen",
                        sessions=[{"id": SID, "name": "a", "updated": 5},
                                  {"id": SID2, "name": "b", "updated": 9, "status": "idle"},
                                  {"name": "no id"}])
    rows = sessions.rollup([old, down, live])
    assert [r.session.name for r in rows] == ["b", "a"]       # running first
    assert rows[0].ssh_target == "duynguyen@ws-4.ts.net"
    assert rows[0].node_url == "https://ws-4.ts.net"
