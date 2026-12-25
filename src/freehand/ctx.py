"""Fast, pair-safe transcript context management (`freehand ctx`).

Lets the model inspect, drop, or summarize items in its own `transcript.json` in one short command
instead of writing boilerplate Python JSON scripts, while preserving tool-call/result pairing across
OpenAI Responses, OpenAI Chat Completions, and Anthropic Messages formats.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from freehand.runtime import agent as runtime
from freehand.runtime import osutil


def resolve_session(raw: str | None = None) -> Path:
    val = (raw or os.environ.get("FREEHAND_SESSION") or "").strip()
    if not val:
        raise ValueError("No session directory set. Pass --session PATH or run inside a Freehand session ($FREEHAND_SESSION).")
    path = Path(val).expanduser()
    if not (path / "transcript.json").is_file():
        raise ValueError(f"transcript.json not found in {path}")
    return path


def _load(session_dir: Path) -> tuple[list[dict[str, Any]], str]:
    raw = json.loads((session_dir / "transcript.json").read_text(encoding="utf-8"))
    items = raw["items"] if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError("transcript.json must contain {\"items\": [...]}")
    provider = ""
    cfg_path = session_dir / "config.json"
    if cfg_path.is_file():
        try:
            provider = str(json.loads(cfg_path.read_text(encoding="utf-8")).get("provider") or "")
        except ValueError:
            provider = ""
    if not provider:
        provider = _infer_provider(items)
    return items, provider


def _infer_provider(items: list[dict[str, Any]]) -> str:
    for item in items:
        typ = item.get("type")
        if typ in ("function_call", "function_call_output", "reasoning"):
            return "openai-responses"
        if item.get("role") == "tool" or item.get("tool_calls"):
            return "openai-chat"
        content = item.get("content")
        if isinstance(content, list):
            types = {b.get("type") for b in content if isinstance(b, dict)}
            if types & {"tool_use", "tool_result", "thinking"}:
                return "anthropic"
            if types & {"input_text", "output_text", "input_image"}:
                return "openai-responses"
    return "openai-responses"


def _save(session_dir: Path, items: list[dict[str, Any]]) -> None:
    target = session_dir / "transcript.json"
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    raw = (json.dumps({"items": items}, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
    tmp.write_bytes(raw)
    osutil.replace(tmp, target)


def _est_tokens(item: dict[str, Any]) -> int:
    chars, imgs = runtime.text_size(item)
    return max(1, chars // 4 + imgs * runtime.IMAGE_TOKENS_EST)


def _fmt_tok(tokens: int) -> str:
    return f"{tokens / 1000:.1f}k" if tokens >= 1000 else str(tokens)


def _call_ids(item: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    if item.get("type") == "function_call" and item.get("call_id"):
        ids.append(str(item["call_id"]))
    for call in item.get("tool_calls") or []:
        if isinstance(call, dict) and call.get("id"):
            ids.append(str(call["id"]))
    content = item.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                ids.append(str(block["id"]))
    return ids


def _result_ids(item: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    if item.get("type") == "function_call_output" and item.get("call_id"):
        ids.append(str(item["call_id"]))
    if item.get("role") == "tool" and item.get("tool_call_id"):
        ids.append(str(item["tool_call_id"]))
    content = item.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id"):
                ids.append(str(block["tool_use_id"]))
    return ids


def _preview(item: dict[str, Any], limit: int = 80) -> str:
    parts: list[str] = []
    if item.get("type") == "function_call":
        name = str(item.get("name") or "tool")
        try:
            args = json.loads(item.get("arguments") or "{}")
            cmd = args.get("command") or args.get("description") or item.get("arguments")
        except ValueError:
            cmd = item.get("arguments")
        parts.append(f"{name}: {cmd}")
    elif item.get("type") == "function_call_output":
        parts.append(str(item.get("output") or ""))
    else:
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    parts.append(f"{b.get('name')}: {inp.get('command') or inp}")
                elif b.get("type") == "tool_result":
                    parts.append(str(b.get("content") or ""))
                elif b.get("text"):
                    parts.append(str(b["text"]))
        for call in item.get("tool_calls") or []:
            if isinstance(call, dict):
                fn = call.get("function") or {}
                parts.append(f"{fn.get('name')}: {fn.get('arguments')}")
    text = " ".join(" ".join(p for p in parts if p).split())
    return text[:limit - 1] + "…" if len(text) > limit else text


def parse_indices(specs: list[str], total: int) -> list[int]:
    """Parse index/range tokens like ['4', '9', '11-14', '2,5'] into sorted unique indices."""
    out: set[int] = set()
    for raw in specs:
        for part in raw.split(","):
            tok = part.strip().lstrip("#")
            if not tok:
                continue
            m = re.fullmatch(r"(\d+)-(\d+)", tok)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
                if lo > hi:
                    raise ValueError(f"Invalid range {tok}: start > end.")
                if hi >= total:
                    raise ValueError(f"Index {hi} out of range (transcript has 0..{total - 1}).")
                out.update(range(lo, hi + 1))
            elif re.fullmatch(r"\d+", tok):
                idx = int(tok)
                if idx >= total:
                    raise ValueError(f"Index {idx} out of range (transcript has 0..{total - 1}).")
                out.add(idx)
            else:
                raise ValueError(f"Invalid index or range: {tok!r} (expected e.g. 4 or 4-8).")
    return sorted(out)


def _stub_tool_output(item: dict[str, Any], orig_tok: int) -> dict[str, Any]:
    """Replace bulky tool output text with a short placeholder while keeping call_id pairing valid."""
    stub = f"[pruned ~{_fmt_tok(orig_tok)} tok via freehand ctx]"
    out = dict(item)
    if out.get("type") == "function_call_output":
        out["output"] = stub
        return out
    if out.get("role") == "tool":
        out["content"] = stub
        return out
    content = out.get("content")
    if isinstance(content, list):
        new_blocks: list[Any] = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                nb = dict(b)
                nb["content"] = stub
                new_blocks.append(nb)
            else:
                new_blocks.append(b)
        out["content"] = new_blocks
    return out


def _summary_item(provider: str, text: str) -> dict[str, Any]:
    if provider == "anthropic":
        return {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if provider in ("openai-chat", "copilot"):
        return {"role": "assistant", "content": text}
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _pair_maps(items: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, list[int]]]:
    call_at: dict[str, int] = {}
    results_at: dict[str, list[int]] = {}
    for idx, item in enumerate(items):
        for cid in _call_ids(item):
            call_at[cid] = idx
        for rid in _result_ids(item):
            results_at.setdefault(rid, []).append(idx)
    return call_at, results_at


def _merge_adjacent_anthropic_roles(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic rejects consecutive messages with the same role; merge adjacent same-role blocks cleanly."""
    merged: list[dict[str, Any]] = []
    for item in items:
        role = item.get("role")
        if merged and role in ("user", "assistant") and merged[-1].get("role") == role:
            prev = dict(merged[-1])
            p_content = prev.get("content")
            c_content = item.get("content")
            p_blocks = [{"type": "text", "text": p_content}] if isinstance(p_content, str) else list(p_content or [])
            c_blocks = [{"type": "text", "text": c_content}] if isinstance(c_content, str) else list(c_content or [])
            prev["content"] = p_blocks + c_blocks
            merged[-1] = prev
        else:
            merged.append(item)
    return merged


def list_context(session_dir: Path, *, min_tokens: int = 0) -> str:
    items, provider = _load(session_dir)
    total_tok = sum(_est_tokens(i) for i in items)
    lines = [f"transcript: {len(items)} items (~{_fmt_tok(total_tok)} est tok, {provider})"]
    for idx, item in enumerate(items):
        tok = _est_tokens(item)
        if tok < min_tokens:
            continue
        kind = runtime.Agent._item_kind(item)
        lines.append(f"#{idx:<3} {_fmt_tok(tok):>6}  {kind:<9} {_preview(item)}")
    return "\n".join(lines)


def drop_context(session_dir: Path, specs: list[str], *, force: bool = False) -> str:
    items, provider = _load(session_dir)
    if not items:
        return "ctx drop: transcript is empty"
    targets = set(parse_indices(specs, len(items)))
    if not targets:
        raise ValueError("No item indices given.")
    if 0 in targets and not force:
        raise ValueError("Refusing to drop #0 (initial task/context); pass --force to override.")

    before_len = len(items)
    before_tok = sum(_est_tokens(i) for i in items)
    call_at, results_at = _pair_maps(items)

    # If a tool call is targeted, remove its paired output(s) too; if only a tool output is targeted,
    # stub it in place so the paired tool call stays valid for the API.
    remove: set[int] = set()
    stub: set[int] = set()
    for idx in sorted(targets):
        cids = _call_ids(items[idx])
        rids = _result_ids(items[idx])
        if cids:
            remove.add(idx)
            for cid in cids:
                remove.update(results_at.get(cid, ()))
        elif rids:
            # Check whether all matching calls are also being removed.
            if all(call_at.get(rid) in targets for rid in rids):
                remove.add(idx)
            else:
                stub.add(idx)
        else:
            remove.add(idx)
    stub -= remove

    new_items: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if idx in remove:
            continue
        if idx in stub:
            new_items.append(_stub_tool_output(item, _est_tokens(item)))
        else:
            new_items.append(item)

    if provider == "anthropic":
        new_items = _merge_adjacent_anthropic_roles(new_items)

    after_tok = sum(_est_tokens(i) for i in new_items)
    _save(session_dir, new_items)
    saved = max(0, before_tok - after_tok)
    action_bits = []
    if remove:
        action_bits.append(f"removed {len(remove)}")
    if stub:
        action_bits.append(f"stubbed {len(stub)} tool output(s)")
    detail = ", ".join(action_bits) or "no change"
    return (f"ctx drop ({detail}): {before_len} -> {len(new_items)} items, "
            f"~{_fmt_tok(before_tok)} -> ~{_fmt_tok(after_tok)} est tok (saved ~{_fmt_tok(saved)})")


def replace_context(session_dir: Path, span: str, summary: str, *, force: bool = False) -> str:
    items, provider = _load(session_dir)
    if not items:
        raise ValueError("transcript is empty")
    text = summary.strip()
    if not text:
        raise ValueError("Summary text cannot be empty.")
    indices = parse_indices([span], len(items))
    if not indices:
        raise ValueError("Invalid range.")
    lo, hi = indices[0], indices[-1]
    if lo == 0 and not force:
        raise ValueError("Refusing to replace #0 (initial task/context); pass --force to override.")

    # Expand [lo, hi] to keep every tool_call / tool_result pair intact across the cut boundaries.
    call_at, results_at = _pair_maps(items)
    changed = True
    while changed:
        changed = False
        for idx in range(lo, hi + 1):
            for cid in _call_ids(items[idx]):
                for r_idx in results_at.get(cid, ()):
                    if r_idx < lo:
                        lo, changed = r_idx, True
                    if r_idx > hi:
                        hi, changed = r_idx, True
            for rid in _result_ids(items[idx]):
                c_idx = call_at.get(rid)
                if c_idx is not None:
                    if c_idx < lo:
                        lo, changed = c_idx, True
                    if c_idx > hi:
                        hi, changed = c_idx, True
    if lo == 0 and not force:
        raise ValueError("Expanding range to keep tool call/result pairs intact reached #0; pass --force or pick a later range.")

    before_len = len(items)
    before_tok = sum(_est_tokens(i) for i in items)
    note = _summary_item(provider, f"[context summary #{lo}-{hi}] {text}")
    new_items = items[:lo] + [note] + items[hi + 1:]
    if provider == "anthropic":
        new_items = _merge_adjacent_anthropic_roles(new_items)
    after_tok = sum(_est_tokens(i) for i in new_items)
    _save(session_dir, new_items)
    saved = max(0, before_tok - after_tok)
    return (f"ctx replace #{lo}-{hi}: {before_len} -> {len(new_items)} items, "
            f"~{_fmt_tok(before_tok)} -> ~{_fmt_tok(after_tok)} est tok (saved ~{_fmt_tok(saved)})")
