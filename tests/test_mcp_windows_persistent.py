"""Tests for persistent stdio MCP daemon over localhost TCP+token (Windows fallback)."""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from freehand import mcp

_FAKE_MCP = r"""
import json, os, sys
count = 0
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}}}
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "bump", "description": "bump counter", "inputSchema": {"type": "object"}}]}}
    elif method == "tools/call":
        count += 1
        out = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"pid={os.getpid()} count={count}"}]}}
    else:
        out = {"jsonrpc": "2.0", "id": mid, "result": {}}
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
"""


def test_persistent_tcp_daemon_preserves_state_and_requires_token(tmp_path: Path, isolated_home: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake_mcp.py"
    script.write_text(_FAKE_MCP, encoding="utf-8")
    spec = {"command": sys.executable, "args": [str(script)], "persistent": True}
    monkeypatch.setattr(mcp, "_use_unix", lambda: False)

    thread = threading.Thread(target=mcp.serve_daemon, args=("fake", spec, 30.0), daemon=True)
    thread.start()
    ep = mcp._socket_path("fake", spec)
    deadline = time.monotonic() + 5.0
    while not ep.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ep.exists()

    try:
        # Unauthorized TCP call without valid token is rejected.
        port, _, _ = mcp._read_tcp_endpoint(ep)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.connect(("127.0.0.1", port))
            s.sendall(b'{"op":"ping","token":"wrong"}\n')
            s.shutdown(socket.SHUT_WR)
            reply = json.loads(s.recv(4096).decode("utf-8"))
        assert "unauthorized" in reply.get("error", "")

        # Two separate PersistentClient calls hit the SAME background process and preserve in-memory state.
        with mcp.open_client("fake", spec, timeout=10.0) as c1:
            r1 = mcp.result_text(c1.call("bump", {}))
        with mcp.open_client("fake", spec, timeout=10.0) as c2:
            r2 = mcp.result_text(c2.call("bump", {}))
        assert "count=1" in r1 and "count=2" in r2
        assert r1.split()[0] == r2.split()[0]  # same PID
    finally:
        mcp._sock_call(ep, {"op": "stop"}, timeout=2.0)
        thread.join(timeout=3.0)


def test_stale_tcp_endpoint_is_detected_as_dead(tmp_path: Path, isolated_home: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp, "_use_unix", lambda: False)
    spec = {"command": sys.executable, "args": ["-c", "pass"], "persistent": True}
    ep = mcp._socket_path("stale", spec)
    ep.write_text(json.dumps({"port": 59999, "token": "abc", "pid": 99999999}), encoding="utf-8")
    client = mcp.PersistentClient("stale", spec, timeout=2.0)
    assert client._answers() is False
