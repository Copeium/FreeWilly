"""Tests for status_line largest-item map (#1) and `freehand ctx` helper (#2)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from freehand import cli, ctx
from freehand.runtime.agent import Agent


def _write_transcript(sdir: Path, items: list[dict], provider: str = "openai-responses") -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "config.json").write_text(json.dumps({"provider": provider}), encoding="utf-8")
    (sdir / "transcript.json").write_text(json.dumps({"items": items}), encoding="utf-8")


def _read_items(sdir: Path) -> list[dict]:
    return json.loads((sdir / "transcript.json").read_text(encoding="utf-8"))["items"]


def test_status_line_omits_largest_for_small_items_and_shows_heavy_items(tmp_path: Path) -> None:
    sdir = tmp_path / "s"
    sdir.mkdir()
    agent = Agent(sdir)
    agent.items = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix bug"}]},
        {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"ls"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "short output"},
    ]
    assert "largest:" not in agent.status_line()

    # Add two bulky tool outputs (~3k and ~5k tokens).
    agent.items.extend([
        {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": '{"command":"cat big.log"}'},
        {"type": "function_call_output", "call_id": "c2", "output": "x" * 12000},
        {"type": "function_call", "call_id": "c3", "name": "bash", "arguments": '{"command":"cat huge.log"}'},
        {"type": "function_call_output", "call_id": "c3", "output": "y" * 20000},
    ])
    line = agent.status_line()
    assert "| largest: #6 tool_out" in line
    assert "#4 tool_out" in line
    assert line.index("#6") < line.index("#4")


def test_parse_indices() -> None:
    assert ctx.parse_indices(["4", "1-2", "#5,7-8"], 10) == [1, 2, 4, 5, 7, 8]
    with pytest.raises(ValueError, match="out of range"):
        ctx.parse_indices(["10"], 10)
    with pytest.raises(ValueError, match="start > end"):
        ctx.parse_indices(["5-2"], 10)
    with pytest.raises(ValueError, match="Invalid"):
        ctx.parse_indices(["abc"], 10)


def test_ctx_list_and_drop_stubs_output_or_drops_pair_responses(tmp_path: Path) -> None:
    sdir = tmp_path / "sess"
    items = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Initial task"}]},
        {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"cat a.log"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "A" * 16000},
        {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": '{"command":"cat b.log"}'},
        {"type": "function_call_output", "call_id": "c2", "output": "B" * 16000},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Looked at logs."}]},
    ]
    _write_transcript(sdir, items, "openai-responses")

    listing = ctx.list_context(sdir, min_tokens=1000)
    assert "#2" in listing and "#4" in listing and "#0" not in listing

    # Refuses dropping #0 without --force.
    with pytest.raises(ValueError, match="#0"):
        ctx.drop_context(sdir, ["0"])

    # Dropping only the output (#2) stubs it in place so call #1 remains paired and valid.
    summary = ctx.drop_context(sdir, ["2"])
    assert "stubbed 1 tool output" in summary
    after = _read_items(sdir)
    assert len(after) == 6
    assert after[2]["call_id"] == "c1"
    assert "[pruned" in after[2]["output"]

    # Dropping the call (#3) removes both the call and its paired output (#4).
    summary2 = ctx.drop_context(sdir, ["3"])
    assert "removed 2" in summary2
    after2 = _read_items(sdir)
    assert len(after2) == 4
    assert all(i.get("call_id") != "c2" for i in after2)


def test_ctx_replace_expands_boundaries_for_pairs_and_merges_anthropic(tmp_path: Path) -> None:
    sdir = tmp_path / "anth"
    items = [
        {"role": "user", "content": [{"type": "text", "text": "Build feature"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "Z" * 12000}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Finished inspection."}]},
        {"role": "user", "content": [{"type": "text", "text": "Now edit it"}]},
    ]
    _write_transcript(sdir, items, "anthropic")

    # Targeting only #2 (the tool_result) automatically expands back to #1 (its tool_use).
    msg = ctx.replace_context(sdir, "2", "Inspected repo layout.")
    assert "#1-2" in msg
    after = _read_items(sdir)
    # Adjacent assistant messages (#1 summary + #3 assistant) are merged to keep strict Anthropic alternation.
    roles = [i["role"] for i in after]
    assert roles == ["user", "assistant", "user"]
    combined_text = " ".join(b.get("text", "") for b in after[1]["content"])
    assert "Inspected repo layout." in combined_text
    assert "Finished inspection." in combined_text


def test_ctx_chat_completions_drop_and_cli_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sdir = tmp_path / "chat"
    items = [
        {"role": "user", "content": "Run tests"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "tc1", "type": "function",
                                                               "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "tc1", "content": "L" * 10000},
        {"role": "assistant", "content": "All green."},
    ]
    _write_transcript(sdir, items, "openai-chat")

    assert cli.main(["ctx", "--session", str(sdir), "list"]) == 0
    out = capsys.readouterr().out
    assert "#2" in out and "tool_out" in out

    assert cli.main(["ctx", "--session", str(sdir), "drop", "2"]) == 0
    out = capsys.readouterr().out
    assert "stubbed 1 tool output" in out
    after = _read_items(sdir)
    assert after[2]["tool_call_id"] == "tc1"
    assert "[pruned" in after[2]["content"]

    assert cli.main(["ctx", "--session", str(sdir), "replace", "1-3", "Tests ran and passed."]) == 0
    out = capsys.readouterr().out
    assert "ctx replace #1-3" in out
    after2 = _read_items(sdir)
    assert len(after2) == 2
    assert after2[1]["role"] == "assistant"
    assert "Tests ran and passed." in after2[1]["content"]
