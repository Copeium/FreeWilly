"""Tests for command permission classification, interactive approval flow, and API integration."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from freehand import permissions
from freehand.runtime.agent import Agent, Cancelled


@pytest.mark.parametrize("cmd", [
    "ls -la",
    "cat README.md",
    "git status",
    "git diff HEAD",
    "git log -n 5 --oneline",
    "git add src/app.py && git commit -m 'fix'",
    "pytest -q tests/test_permissions.py",
    "python -c 'print(1 + 2)'",
    "mkdir -p build && echo hello > build/out.txt",
    "grep -rn 'def main' src/",
])
def test_classify_allows_safe_commands(cmd: str) -> None:
    assert permissions.classify(cmd) is None


@pytest.mark.parametrize("cmd,expected_cat", [
    ("rm -rf build/", "delete"),
    ("rm file.txt", "delete"),
    ("find . -name '*.tmp' -delete", "delete"),
    ("git push origin main", "git"),
    ("git -C repo reset --hard HEAD~1", "git"),
    ("git clean -fd", "git"),
    ("git checkout -- file.py", "git"),
    ("curl -s https://example.com", "network"),
    ("wget https://example.com/a.sh", "network"),
    ("git fetch origin", "network"),
    ("pip install requests", "install"),
    ("python -m pip install pytest", "install"),
    ("uv add httpx", "install"),
    ("npm install lodash", "install"),
    ("npx create-vite app", "install"),
    ("winget install Git.Git", "install"),
    ("sudo apt update", "system"),
    ("taskkill /F /PID 1234", "system"),
    ("echo hi | bash", "system"),
    ("echo $(rm -rf /tmp/x)", "delete"),
    ("FOO=1 env curl https://example.com", "network"),
])
def test_classify_flags_risky_commands(cmd: str, expected_cat: str) -> None:
    hit = permissions.classify(cmd)
    assert hit is not None
    assert hit[0] == expected_cat


def test_permissions_allow_and_deny_decisions() -> None:
    lock = threading.RLock()
    events: list[int] = []
    gate = permissions.Permissions(lock, lambda: events.append(1), mode_getter=lambda: "risky")

    # Safe command passes immediately without blocking.
    assert gate.check("git status", "Check status", lambda: None) is None
    assert events == []

    # Risky command blocks until decided.
    results: list[str | None] = []
    worker = threading.Thread(
        target=lambda: results.append(gate.check("rm -rf dist", "Delete build", lambda: None)),
    )
    worker.start()
    deadline = time.monotonic() + 2.0
    while not gate.snapshot() and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = gate.snapshot()
    assert len(pending) == 1
    assert pending[0]["category"] == "delete"
    gate.decide(pending[0]["id"], "deny", "keep dist folder")
    worker.join(timeout=2.0)
    assert results == ["denied by the person: keep dist folder"]

    # Allow category remembers for the rest of the session.
    results.clear()
    worker = threading.Thread(
        target=lambda: results.append(gate.check("curl https://example.com", "Fetch page", lambda: None)),
    )
    worker.start()
    deadline = time.monotonic() + 2.0
    while not gate.snapshot() and time.monotonic() < deadline:
        time.sleep(0.01)
    gate.decide(gate.snapshot()[0]["id"], "allow_category")
    worker.join(timeout=2.0)
    assert results == [None]
    # Next network command is auto-allowed; delete still prompts.
    assert gate.check("wget https://example.com/file", "Download", lambda: None) is None

    # Allow session grants all categories.
    results.clear()
    worker = threading.Thread(
        target=lambda: results.append(gate.check("rm foo.txt", "Remove file", lambda: None)),
    )
    worker.start()
    deadline = time.monotonic() + 2.0
    while not gate.snapshot() and time.monotonic() < deadline:
        time.sleep(0.01)
    gate.decide(gate.snapshot()[0]["id"], "allow_session")
    worker.join(timeout=2.0)
    assert results == [None]
    assert gate.check("git push origin main", "Push", lambda: None) is None


def test_permissions_mode_all_and_off() -> None:
    lock = threading.RLock()
    off = permissions.Permissions(lock, lambda: None, mode_getter=lambda: "off")
    assert off.check("rm -rf /tmp/test", "Delete", lambda: None) is None

    mode_all = permissions.Permissions(lock, lambda: None, mode_getter=lambda: "all")
    out: list[str | None] = []
    t = threading.Thread(target=lambda: out.append(mode_all.check("ls", "List", lambda: None)))
    t.start()
    deadline = time.monotonic() + 2.0
    while not mode_all.snapshot() and time.monotonic() < deadline:
        time.sleep(0.01)
    req = mode_all.snapshot()[0]
    assert req["category"] == "command"
    mode_all.decide(req["id"], "allow")
    t.join(timeout=2.0)
    assert out == [None]


def test_permissions_unblocks_on_cancel() -> None:
    lock = threading.RLock()
    gate = permissions.Permissions(lock, lambda: None, mode_getter=lambda: "risky")
    cancelled = threading.Event()
    raised: list[BaseException] = []

    def check_cancel() -> None:
        if cancelled.is_set():
            raise Cancelled()

    def run() -> None:
        try:
            gate.check("rm -rf x", "Delete", check_cancel)
        except BaseException as exc:  # noqa: BLE001
            raised.append(exc)

    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + 2.0
    while not gate.snapshot() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert gate.snapshot()
    cancelled.set()
    t.join(timeout=2.0)
    assert len(raised) == 1 and isinstance(raised[0], Cancelled)
    assert gate.snapshot() == []


def test_agent_tool_bash_respects_approve_bash(tmp_path: Path) -> None:
    sdir = tmp_path / "sess"
    work = tmp_path / "work"
    work.mkdir()
    sdir.mkdir()
    agent = Agent(sdir)
    agent.cfg["workdir"] = str(work)
    agent.approve_bash = lambda cmd, desc, check_cancel: "blocked for test"
    result = agent.tool_bash({"command": "echo should-not-run", "description": "Test"}, 1)
    assert result == "bash: permission denied: blocked for test"


def test_controller_and_web_api_approval_flow(tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import urllib.error
    import urllib.request
    from fakes import FakeResponses, call, say
    from freehand import control, server, session
    from repl_driver import wait_until

    monkeypatch.setattr(control.Snapshots, "checkpoint", lambda self, label: None)
    target = tmp_path / "keep.txt"
    target.write_text("important", encoding="utf-8")

    srv = FakeResponses([
        [call("bash", 1, command="rm keep.txt", description="Delete keep.txt")],
        [call("bash", 2, command="rm keep.txt", description="Delete keep.txt again")],
        [say("Done.")],
    ])
    httpd, hub = server.make_server(tmp_path, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {hub.token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        # Verify permissions setting endpoint accepts valid values and rejects invalid ones.
        res = post("/api/settings", {"key": "permissions", "value": "risky"})
        assert res["values"]["permissions"] == "risky"
        with pytest.raises(urllib.error.HTTPError) as err:
            post("/api/settings", {"key": "permissions", "value": "invalid"})
        assert err.value.code == 400

        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        ctl = hub.create(tmp_path)
        sid = ctl.dir.name
        ctl.send("Clean up")

        # 1) First risky command prompts -> deny with reason -> file stays intact.
        wait_until(lambda: ctl.state()["approvals"], timeout=5)
        req1 = ctl.state()["approvals"][0]
        assert req1["category"] == "delete"
        post(f"/api/sessions/{sid}/approve", {"id": req1["id"], "decision": "deny", "note": "keep that file"})

        # 2) Second risky command prompts -> allow once -> file gets deleted.
        wait_until(lambda: ctl.state()["approvals"] and ctl.state()["approvals"][0]["id"] != req1["id"], timeout=5)
        req2 = ctl.state()["approvals"][0]
        post(f"/api/sessions/{sid}/approve", {"id": req2["id"], "decision": "allow"})

        ctl.worker.join(10)
        assert not ctl.busy
        assert not ctl.state()["approvals"]
        assert not target.exists()
        assert "permission denied: denied by the person: keep that file" in str(srv.requests[1]["input"])
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_tui_single_key_permission_prompt(tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fakes import FakeResponses, call, say
    from freehand import control, session
    from repl_driver import Driver, wait_until

    monkeypatch.setattr(control.Snapshots, "checkpoint", lambda self, label: None)
    target = tmp_path / "todelete.txt"
    target.write_text("hi", encoding="utf-8")
    srv = FakeResponses([
        [call("bash", 1, command="rm todelete.txt", description="Delete file")],
        [say("Understood, kept the file.")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        drv = Driver(session.create(tmp_path, interactive=True), tmp_path)
        drv.send("Remove todelete.txt\r")
        wait_until(lambda: drv.app.permissions.snapshot(), timeout=5)
        drv.send("n")  # single-key deny
        drv.wait_idle(5)
        assert target.exists()
        assert "permission denied" in str(srv.requests[1]["input"])
        drv.send("\x03")
        drv.quit()
    finally:
        srv.close()
