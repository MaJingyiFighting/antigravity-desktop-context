#!/usr/bin/env python3
"""Token metering, cache hit analytics, and USD cost estimation for Antigravity 2.0.

Reads `gen_metadata` and `steps` tables from Antigravity conversation SQLite databases
(read-only) to compute both current-session and multi-conversation historical usage.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from context_report import Msg, STEP_USER_INPUT, model_label, read_varint

# Default USD pricing per 1,000,000 tokens.
# Matched by lowercase prefix (longest/first specific match wins).
# Users can override or add rules via pricing.json in the sidecar data directory.
DEFAULT_PRICING: list[dict] = [
    {"prefix": "gemini-4-carbon", "label": "Gemini 4 Carbon", "input": 4.00, "cache_read": 0.20, "cache_write": 0.0, "output": 20.00},
    {"prefix": "gemini-4-neon", "label": "Gemini 4 Neon", "input": 3.00, "cache_read": 0.15, "cache_write": 0.0, "output": 15.00},
    {"prefix": "gemini-4-argon", "label": "Gemini 4 Argon", "input": 2.00, "cache_read": 0.10, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
    {"prefix": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "input": 0.75, "cache_read": 0.0375, "cache_write": 0.0, "output": 3.75},
    {"prefix": "gemini-3.1-pro", "label": "Gemini 3.1 Pro", "input": 2.00, "cache_read": 0.20, "cache_write": 0.0, "output": 12.00},
    {"prefix": "gemini-3-pro", "label": "Gemini 3 Pro", "input": 2.00, "cache_read": 0.20, "cache_write": 0.0, "output": 12.00},
    {"prefix": "gemini-2.5-pro", "label": "Gemini 2.5 Pro", "input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gemini-3-flash", "label": "Gemini 3 Flash", "input": 0.30, "cache_read": 0.03, "cache_write": 0.0, "output": 2.50},
    {"prefix": "gemini-2.5-flash", "label": "Gemini 2.5 Flash", "input": 0.30, "cache_read": 0.03, "cache_write": 0.0, "output": 2.50},
    {"prefix": "gemini-", "label": "Gemini (Other)", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
    {"prefix": "claude-opus-5", "label": "Claude Opus 5.5", "input": 4.00, "cache_read": 0.20, "cache_write": 5.00, "output": 20.00},
    {"prefix": "claude-sonnet-5", "label": "Claude Sonnet 5.5", "input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00},
    {"prefix": "claude-opus-4", "label": "Claude Opus 4.x", "input": 15.00, "cache_read": 1.50, "cache_write": 18.75, "output": 75.00},
    {"prefix": "claude-sonnet-4", "label": "Claude Sonnet 4.x", "input": 3.00, "cache_read": 0.30, "cache_write": 3.75, "output": 15.00},
    {"prefix": "claude-haiku-4", "label": "Claude Haiku 4.x", "input": 0.80, "cache_read": 0.08, "cache_write": 1.00, "output": 4.00},
    {"prefix": "claude-3-5-sonnet", "label": "Claude 3.5 Sonnet", "input": 3.00, "cache_read": 0.30, "cache_write": 3.75, "output": 15.00},
    {"prefix": "claude-3-5-haiku", "label": "Claude 3.5 Haiku", "input": 0.80, "cache_read": 0.08, "cache_write": 1.00, "output": 4.00},
    {"prefix": "claude-", "label": "Claude (Other)", "input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00},
    {"prefix": "gpt-oss-", "label": "GPT-OSS", "input": 0.15, "cache_read": 0.075, "cache_write": 0.0, "output": 0.60},
    {"prefix": "gpt-5", "label": "GPT-5", "input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gpt-4o", "label": "GPT-4o", "input": 2.50, "cache_read": 1.25, "cache_write": 0.0, "output": 10.00},
    {"prefix": "default", "label": "Default Fallback", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
]

CACHE_SCHEMA_VERSION = 1


# --- pricing -----------------------------------------------------------------


def load_pricing(pricing_file: str | None) -> list[dict]:
    """Merge default pricing rules with optional user overrides."""
    rules = [dict(r, is_custom=False) for r in DEFAULT_PRICING]
    if not pricing_file:
        return rules
    path = Path(pricing_file)
    if not path.is_file():
        return rules
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return rules

    overrides = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(overrides, list):
        return rules

    by_prefix = {r["prefix"]: i for i, r in enumerate(rules)}
    extra: list[dict] = []
    for item in overrides:
        if not isinstance(item, dict):
            continue
        prefix = str(item.get("prefix") or "").strip().lower()
        if not prefix:
            continue
        cleaned = {
            "prefix": prefix,
            "label": str(item.get("label") or prefix),
            "input": max(0.0, float(item.get("input") or 0.0)),
            "cache_read": max(0.0, float(item.get("cache_read") or 0.0)),
            "cache_write": max(0.0, float(item.get("cache_write") or 0.0)),
            "output": max(0.0, float(item.get("output") or 0.0)),
            "is_custom": True,
        }
        if prefix in by_prefix:
            rules[by_prefix[prefix]] = cleaned
        else:
            extra.append(cleaned)
    # Put custom added rules before the generic fallbacks, sorted longest-prefix first.
    if extra:
        extra.sort(key=lambda r: len(r["prefix"]), reverse=True)
        rules = extra + rules
    return rules


def resolve_pricing(slug: str, rules: list[dict]) -> dict:
    s = (slug or "").strip().lower()
    fallback = None
    best = None
    for r in rules:
        p = r["prefix"]
        if p == "default":
            fallback = r
            continue
        if s.startswith(p):
            if best is None or len(p) > len(best["prefix"]):
                best = r
    return best or fallback or DEFAULT_PRICING[-1]


def compute_cost(
    input_tok: int,
    cache_read_tok: int,
    cache_write_tok: int,
    output_tok: int,
    pricing: dict,
) -> tuple[float, float]:
    """Return (cost_usd, cache_savings_usd)."""
    p_in = float(pricing["input"])
    p_cr = float(pricing["cache_read"])
    p_cw = float(pricing["cache_write"])
    p_out = float(pricing["output"])
    cost = (
        input_tok * p_in
        + cache_read_tok * p_cr
        + cache_write_tok * p_cw
        + output_tok * p_out
    ) / 1_000_000.0
    savings = max(0.0, cache_read_tok * (p_in - p_cr) / 1_000_000.0)
    return cost, savings


# --- protobuf & db extraction ------------------------------------------------


def unpack_varints(buf: bytes) -> list[int]:
    out: list[int] = []
    pos, n = 0, len(buf)
    while pos < n:
        try:
            v, pos = read_varint(buf, pos)
            out.append(v)
        except ValueError:
            break
    return out


def slug_from_display(display_name: str) -> str:
    base = re.sub(r"\s*\([^)]*\)\s*", " ", display_name or "").strip().lower()
    base = re.sub(r"[^a-z0-9.]+", "-", base).strip("-")
    return base


def extract_conversation_title(conn: sqlite3.Connection) -> str:
    """Return a short snippet from the first USER_INPUT step."""
    row = conn.execute(
        "SELECT step_payload FROM steps WHERE step_type = 14 ORDER BY idx ASC LIMIT 1"
    ).fetchone()
    if not row or not row[0]:
        return ""
    step_pb = Msg(row[0])
    ui = step_pb.msg(STEP_USER_INPUT)
    if ui is None:
        return ""
    text = ui.str(2).strip()
    if not text:
        return ""
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if len(first_line) > 64:
        first_line = first_line[:61].rstrip() + "..."
    return first_line


def parse_db_events(db_path: Path) -> dict:
    """Parse all generation usage events from a single conversation .db file."""
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        step_ts: dict[int, int] = {}
        for sidx, sm in conn.execute("SELECT idx, metadata FROM steps"):
            if not sm:
                continue
            m = Msg(sm)
            ts_msg = m.msg(1)
            if ts_msg is not None:
                sec = ts_msg.int(1)
                if sec > 1_600_000_000:
                    step_ts[sidx] = sec

        title = extract_conversation_title(conn)
        fallback_ts = int(db_path.stat().st_mtime)
        events: list[list] = []

        for gen_idx, data in conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx ASC"):
            if not data:
                continue
            m = Msg(data)
            chat = m.msg(1)
            if chat is None:
                continue
            usage = chat.msg(4)
            if usage is None:
                continue

            input_tok = usage.int(2)
            output_tok = usage.int(3)
            cache_write_tok = usage.int(4)
            cache_read_tok = usage.int(5)
            thinking_tok = usage.int(9)
            response_tok = usage.int(10)

            if input_tok == 0 and output_tok == 0 and cache_read_tok == 0 and cache_write_tok == 0:
                continue

            if response_tok == 0 and output_tok > 0:
                response_tok = max(0, output_tok - thinking_tok)

            planner = m.msg(3)
            planner_slug = planner.str(28) if planner is not None else ""
            resp_model = chat.str(19)
            display_name = chat.str(21)

            raw_slug = planner_slug or resp_model or slug_from_display(display_name)
            if not display_name:
                display_name = model_label(raw_slug) if raw_slug else "Unknown Model"

            ts = 0
            if m.has(2):
                step_idxs: list[int] = []
                for raw in m.fields[2]:
                    if isinstance(raw, bytes):
                        step_idxs.extend(unpack_varints(raw))
                    elif isinstance(raw, int):
                        step_idxs.append(raw)
                for si in step_idxs:
                    if si in step_ts:
                        ts = step_ts[si]
                        break
            if ts == 0:
                ts = events[-1][1] if events else fallback_ts

            # Compact tuple: [gen_idx, ts, slug, display_name, in, cr, cw, out, think, resp]
            events.append([
                int(gen_idx),
                int(ts),
                raw_slug,
                display_name,
                int(input_tok),
                int(cache_read_tok),
                int(cache_write_tok),
                int(output_tok),
                int(thinking_tok),
                int(response_tok),
            ])
    finally:
        conn.close()

    return {
        "title": title,
        "events": events,
    }


def db_stamp(db_path: Path) -> str:
    parts = []
    for p in (db_path, Path(str(db_path) + "-wal")):
        try:
            st = p.stat()
            parts.append(f"{int(st.st_mtime * 1000)}:{st.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


# --- aggregation -------------------------------------------------------------


def empty_bucket() -> dict:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "response_tokens": 0,
        "cost_usd": 0.0,
        "cache_savings_usd": 0.0,
    }


def add_to_bucket(
    bucket: dict,
    in_tok: int,
    cr_tok: int,
    cw_tok: int,
    out_tok: int,
    think_tok: int,
    resp_tok: int,
    cost: float,
    savings: float,
) -> None:
    bucket["calls"] += 1
    bucket["input_tokens"] += in_tok
    bucket["cache_read_tokens"] += cr_tok
    bucket["cache_write_tokens"] += cw_tok
    bucket["output_tokens"] += out_tok
    bucket["thinking_tokens"] += think_tok
    bucket["response_tokens"] += resp_tok
    bucket["cost_usd"] += cost
    bucket["cache_savings_usd"] += savings


def finalize_bucket(b: dict) -> dict:
    total_in = b["input_tokens"] + b["cache_read_tokens"] + b["cache_write_tokens"]
    total_tok = total_in + b["output_tokens"]
    hit_rate = (b["cache_read_tokens"] / total_in * 100.0) if total_in > 0 else 0.0
    out = dict(b)
    out["total_input_tokens"] = total_in
    out["total_tokens"] = total_tok
    out["cache_hit_rate"] = round(hit_rate, 2)
    out["cost_usd"] = round(b["cost_usd"], 6)
    out["cache_savings_usd"] = round(b["cache_savings_usd"], 6)
    return out


UUID_RE_B = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def scan_db_agent_links(db_path: Path) -> tuple[set[str], set[str], dict[str, str]]:
    """Return (linked_ids, spawned_ids, id_to_name) for swarm/subagent links in a single DB."""
    self_id = db_path.stem.lower()
    conv_dir = db_path.parent
    linked: set[str] = set()
    spawned: set[str] = set()
    names: dict[str, str] = {}
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return linked, spawned, names
    try:
        for stype, blob in conn.execute(
            "SELECT step_type, step_payload FROM steps WHERE step_type IN (101, 132)"
        ):
            if not blob:
                continue
            is_spawn_call = False
            label = ""
            if stype == 132:
                # Extract exact tool_name from step_payload protobuf (field 5 -> field 4 -> field 2)
                tool_name = ""
                args_json = ""
                try:
                    m = Msg(blob)
                    f5 = m.msg(5)
                    f4 = f5.msg(4) if f5 is not None else None
                    if f4 is not None:
                        tool_name = f4.str(2).strip()
                        args_json = f4.str(3).strip()
                except Exception:
                    tool_name = ""
                if tool_name not in ("swarm", "invoke_subagent", "send_message"):
                    continue
                is_spawn_call = tool_name in ("swarm", "invoke_subagent")
                if is_spawn_call and args_json:
                    try:
                        parsed_args = json.loads(args_json)
                        if isinstance(parsed_args, dict):
                            label = str(parsed_args.get("name") or parsed_args.get("Role") or "").strip()
                    except json.JSONDecodeError:
                        pass

            found_in_step: list[str] = []
            for raw_u in UUID_RE_B.findall(blob):
                u = raw_u.decode("ascii").lower()
                if u == self_id:
                    continue
                if (conv_dir / f"{u}.db").is_file():
                    if u not in found_in_step:
                        found_in_step.append(u)
                    linked.add(u)

            if is_spawn_call and found_in_step:
                for u in found_in_step:
                    spawned.add(u)
                    if label and u not in names:
                        names[u] = label
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return linked, spawned, names


def discover_swarm_tree(db_path: Path, max_members: int = 40) -> tuple[list[str], str | None, dict[str, str]]:
    """Discover all swarm/subagent DBs connected to db_path via 2-hop agent-link BFS."""
    start_id = db_path.stem.lower()
    conv_dir = db_path.parent
    visited: set[str] = {start_id}
    frontier: set[str] = {start_id}
    spawn_counts: dict[str, int] = {}
    all_spawned: set[str] = set()
    names: dict[str, str] = {}

    for _hop in range(2):
        next_frontier: set[str] = set()
        for cid in list(frontier):
            p = conv_dir / f"{cid}.db"
            if not p.is_file():
                continue
            linked, spawned, step_names = scan_db_agent_links(p)
            if spawned:
                spawn_counts[cid] = spawn_counts.get(cid, 0) + len(spawned)
                all_spawned.update(spawned)
            for k, v in step_names.items():
                if k not in names:
                    names[k] = v
            for u in linked:
                if u not in visited and len(visited) < max_members:
                    visited.add(u)
                    next_frontier.add(u)
        frontier = next_frontier
        if not frontier:
            break

    if len(visited) <= 1:
        return [], None, {}

    candidates = sorted(
        visited,
        key=lambda u: (0 if u not in all_spawned else 1, -spawn_counts.get(u, 0), u),
    )
    root_id = candidates[0]
    return sorted(visited), root_id, names


def aggregate_session(db_path: Path, rules: list[dict], include_swarm: bool = True) -> dict:
    parsed = parse_db_events(db_path)
    events = parsed["events"]
    summary = empty_bucket()
    by_model: dict[str, dict] = {}
    recent_calls: list[dict] = []

    started_at = 0
    updated_at = 0

    for ev in events:
        gen_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
        if started_at == 0 or ts < started_at:
            started_at = ts
        if ts > updated_at:
            updated_at = ts

        pricing = resolve_pricing(slug, rules)
        cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
        add_to_bucket(summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        mkey = disp or slug or "Unknown Model"
        mb = by_model.get(mkey)
        if mb is None:
            mb = empty_bucket()
            mb["display_name"] = mkey
            mb["model_id"] = slug
            mb["pricing"] = {
                "prefix": pricing["prefix"],
                "input": pricing["input"],
                "cache_read": pricing["cache_read"],
                "cache_write": pricing["cache_write"],
                "output": pricing["output"],
            }
            by_model[mkey] = mb
        add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        total_in = in_tok + cr_tok + cw_tok
        hit_rate = (cr_tok / total_in * 100.0) if total_in > 0 else 0.0
        recent_calls.append({
            "idx": gen_idx,
            "timestamp": ts,
            "model_id": slug,
            "display_name": mkey,
            "input_tokens": in_tok,
            "cache_read_tokens": cr_tok,
            "cache_write_tokens": cw_tok,
            "output_tokens": out_tok,
            "thinking_tokens": think_tok,
            "response_tokens": resp_tok,
            "cache_hit_rate": round(hit_rate, 1),
            "cost_usd": round(cost, 6),
            "cache_savings_usd": round(savings, 6),
        })

    models_list = [finalize_bucket(b) for b in by_model.values()]
    models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
    self_summary = finalize_bucket(summary)

    swarm_obj = None
    if include_swarm:
        member_ids, root_id, names_map = discover_swarm_tree(db_path)
        if len(member_ids) > 1:
            self_id = db_path.stem.lower()
            conv_dir = db_path.parent
            swarm_summary = empty_bucket()
            swarm_by_model: dict[str, dict] = {}
            members_out: list[dict] = []

            for mid in member_ids:
                mp = conv_dir / f"{mid}.db"
                if not mp.is_file():
                    continue
                if mid == self_id:
                    m_sum = self_summary
                    m_models = [x["display_name"] for x in models_list]
                    m_events = events
                else:
                    try:
                        m_parsed = parse_db_events(mp)
                    except (sqlite3.Error, OSError):
                        continue
                    m_events = m_parsed["events"]
                    mb_total = empty_bucket()
                    m_model_names: list[str] = []
                    for ev in m_events:
                        _, _, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
                        pricing = resolve_pricing(slug, rules)
                        cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
                        add_to_bucket(mb_total, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
                        mkey = disp or slug or "Unknown Model"
                        if mkey not in m_model_names:
                            m_model_names.append(mkey)
                    m_sum = finalize_bucket(mb_total)
                    m_models = m_model_names

                for ev in m_events:
                    _, _, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
                    pricing = resolve_pricing(slug, rules)
                    cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
                    add_to_bucket(swarm_summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
                    mkey = disp or slug or "Unknown Model"
                    smb = swarm_by_model.get(mkey)
                    if smb is None:
                        smb = empty_bucket()
                        smb["display_name"] = mkey
                        smb["model_id"] = slug
                        smb["pricing"] = {
                            "prefix": pricing["prefix"],
                            "input": pricing["input"],
                            "cache_read": pricing["cache_read"],
                            "cache_write": pricing["cache_write"],
                            "output": pricing["output"],
                        }
                        swarm_by_model[mkey] = smb
                    add_to_bucket(smb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

                is_root = mid == root_id
                display_role = "Coordinator" if is_root else (names_map.get(mid) or mid[:8])
                members_out.append({
                    "id": mid,
                    "name": display_role,
                    "is_root": is_root,
                    "is_current": mid == self_id,
                    "calls": m_sum["calls"],
                    "cost_usd": m_sum["cost_usd"],
                    "cache_savings_usd": m_sum["cache_savings_usd"],
                    "cache_hit_rate": m_sum["cache_hit_rate"],
                    "total_tokens": m_sum["total_tokens"],
                    "models": m_models[:3],
                })

            if len(members_out) > 1:
                members_out.sort(key=lambda x: (0 if x["is_root"] else 1, -x["cost_usd"], x["name"]))
                swarm_models_list = [finalize_bucket(b) for b in swarm_by_model.values()]
                swarm_models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
                swarm_obj = {
                    "member_count": len(members_out),
                    "root_id": root_id,
                    "is_current_root": self_id == root_id,
                    "summary": finalize_bucket(swarm_summary),
                    "by_model": swarm_models_list,
                    "members": members_out,
                }

    return {
        "conversation_id": db_path.stem,
        "title": parsed["title"],
        "started_at": started_at,
        "updated_at": updated_at,
        "summary": self_summary,
        "by_model": models_list,
        "recent_calls": list(reversed(recent_calls[-25:])),
        "swarm": swarm_obj,
    }


def resolve_date_range(range_name: str, start_str: str | None, end_str: str | None) -> tuple[int, int, str | None, str | None]:
    """Return (start_ts, end_ts_exclusive, start_iso, end_iso) in local time."""
    today = date.today()
    r = (range_name or "7d").lower()

    if r == "today":
        s_date, e_date = today, today
    elif r == "7d":
        s_date, e_date = today - timedelta(days=6), today
    elif r == "30d":
        s_date, e_date = today - timedelta(days=29), today
    elif r == "custom":
        try:
            s_date = date.fromisoformat(start_str) if start_str else today - timedelta(days=6)
        except ValueError:
            s_date = today - timedelta(days=6)
        try:
            e_date = date.fromisoformat(end_str) if end_str else today
        except ValueError:
            e_date = today
        if s_date > e_date:
            s_date, e_date = e_date, s_date
    else:  # "all"
        return 0, 2**32, None, None

    start_dt = datetime(s_date.year, s_date.month, s_date.day, 0, 0, 0)
    end_dt = datetime(e_date.year, e_date.month, e_date.day, 0, 0, 0) + timedelta(days=1)
    return int(start_dt.timestamp()), int(end_dt.timestamp()), s_date.isoformat(), e_date.isoformat()


def load_disk_cache(cache_path: Path | None) -> dict:
    if not cache_path or not cache_path.is_file():
        return {"version": CACHE_SCHEMA_VERSION, "files": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == CACHE_SCHEMA_VERSION and isinstance(data.get("files"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": CACHE_SCHEMA_VERSION, "files": {}}


def save_disk_cache(cache_path: Path | None, cache_data: dict) -> None:
    if not cache_path:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache_path) + ".tmp")
        tmp.write_text(json.dumps(cache_data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def aggregate_history(
    conv_dir: Path,
    range_name: str,
    start_str: str | None,
    end_str: str | None,
    rules: list[dict],
    cache_path: Path | None,
) -> dict:
    start_ts, end_ts, start_iso, end_iso = resolve_date_range(range_name, start_str, end_str)
    disk_cache = load_disk_cache(cache_path)
    cached_files: dict = disk_cache["files"]
    cache_dirty = False

    summary = empty_bucket()
    by_model: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    conv_rows: list[dict] = []

    db_files = sorted(conv_dir.glob("*.db")) if conv_dir.is_dir() else []
    live_names = {p.name for p in db_files}
    # Prune deleted DBs from cache
    for stale in [k for k in cached_files if k not in live_names]:
        del cached_files[stale]
        cache_dirty = True

    active_conversations = 0
    min_day: str | None = None
    max_day: str | None = None

    for db_path in db_files:
        stamp = db_stamp(db_path)
        entry = cached_files.get(db_path.name)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path)
            except (sqlite3.Error, OSError):
                continue
            entry = {"stamp": stamp, "title": parsed["title"], "events": parsed["events"]}
            cached_files[db_path.name] = entry
            cache_dirty = True

        conv_bucket = empty_bucket()
        conv_last_ts = 0

        for ev in entry.get("events") or []:
            _, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
            if ts < start_ts or ts >= end_ts:
                continue

            pricing = resolve_pricing(slug, rules)
            cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)

            add_to_bucket(summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            add_to_bucket(conv_bucket, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            if ts > conv_last_ts:
                conv_last_ts = ts

            mkey = disp or slug or "Unknown Model"
            mb = by_model.get(mkey)
            if mb is None:
                mb = empty_bucket()
                mb["display_name"] = mkey
                mb["model_id"] = slug
                mb["pricing"] = {
                    "prefix": pricing["prefix"],
                    "input": pricing["input"],
                    "cache_read": pricing["cache_read"],
                    "cache_write": pricing["cache_write"],
                    "output": pricing["output"],
                }
                by_model[mkey] = mb
            add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

            day_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            if min_day is None or day_str < min_day:
                min_day = day_str
            if max_day is None or day_str > max_day:
                max_day = day_str
            dbkt = by_day.get(day_str)
            if dbkt is None:
                dbkt = empty_bucket()
                dbkt["date"] = day_str
                by_day[day_str] = dbkt
            add_to_bucket(dbkt, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        if conv_bucket["calls"] > 0:
            active_conversations += 1
            fin = finalize_bucket(conv_bucket)
            fin["conversation_id"] = db_path.stem
            fin["title"] = entry.get("title") or db_path.stem[:8]
            fin["last_active"] = conv_last_ts
            conv_rows.append(fin)

    if cache_dirty:
        save_disk_cache(cache_path, disk_cache)

    # Build continuous daily series when range is bounded and <= 90 days
    daily_list: list[dict] = []
    if start_iso and end_iso:
        s_d = date.fromisoformat(start_iso)
        e_d = date.fromisoformat(end_iso)
        span = (e_d - s_d).days + 1
        if 1 <= span <= 90:
            for offset in range(span):
                d_str = (s_d + timedelta(days=offset)).isoformat()
                if d_str in by_day:
                    daily_list.append(finalize_bucket(by_day[d_str]))
                else:
                    empty_d = finalize_bucket(empty_bucket())
                    empty_d["date"] = d_str
                    daily_list.append(empty_d)
        else:
            daily_list = [finalize_bucket(by_day[k]) for k in sorted(by_day)]
    else:
        daily_list = [finalize_bucket(by_day[k]) for k in sorted(by_day)]

    models_list = [finalize_bucket(b) for b in by_model.values()]
    models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
    conv_rows.sort(key=lambda x: x["cost_usd"], reverse=True)

    fin_summary = finalize_bucket(summary)
    fin_summary["conversations"] = active_conversations
    fin_summary["total_databases"] = len(db_files)

    return {
        "range": range_name,
        "start": start_iso or min_day,
        "end": end_iso or max_day,
        "summary": fin_summary,
        "daily": daily_list,
        "by_model": models_list,
        "conversations": conv_rows[:25],
    }


def load_all_cached_events(conv_dir: Path, cache_path: Path | None) -> tuple[list[list], int]:
    """Load all generation events across all conversation DBs using the incremental disk cache."""
    disk_cache = load_disk_cache(cache_path)
    cached_files: dict = disk_cache["files"]
    cache_dirty = False

    db_files = sorted(conv_dir.glob("*.db")) if conv_dir.is_dir() else []
    live_names = {p.name for p in db_files}
    for stale in [k for k in cached_files if k not in live_names]:
        del cached_files[stale]
        cache_dirty = True

    all_events: list[list] = []
    for db_path in db_files:
        stamp = db_stamp(db_path)
        entry = cached_files.get(db_path.name)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path)
            except (sqlite3.Error, OSError):
                continue
            entry = {"stamp": stamp, "title": parsed["title"], "events": parsed["events"]}
            cached_files[db_path.name] = entry
            cache_dirty = True
        all_events.extend(entry.get("events") or [])

    if cache_dirty:
        save_disk_cache(cache_path, disk_cache)

    return all_events, len(db_files)


def _norm_model_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").strip().lower()).strip("-")


def _event_matches_prefixes(slug: str, disp: str, norm_prefixes: list[str]) -> bool:
    if not norm_prefixes:
        return True
    ns = _norm_model_key(slug)
    nd = _norm_model_key(disp)
    for p in norm_prefixes:
        if not p:
            continue
        if (ns and (ns == p or ns.startswith(p + "-") or ns.startswith(p))) or (
            nd and (nd == p or nd.startswith(p + "-") or nd.startswith(p))
        ):
            return True
    return False


def aggregate_quota_windows(
    conv_dir: Path,
    windows_spec: list[dict],
    rules: list[dict],
    cache_path: Path | None,
    now_ts: int | None = None,
) -> dict:
    """Compute spent USD and estimated quota limit for 5h / 1week windows and model pools.

    When `next_reset_ts` is provided, derives `last_reset_ts = next_reset_ts - duration_sec`
    and aggregates matching local usage in `[last_reset_ts, now_ts]`.
    When `model_prefixes` is provided, restricts aggregation to events matching those prefixes.
    When `used_pct` (> 0) is also available, estimates:
      est_total_usd = spent_usd / (used_pct / 100)
      est_remaining_usd = max(0, est_total_usd - spent_usd)
    """
    now = int(now_ts if now_ts is not None else datetime.now().timestamp())
    all_events, total_dbs = load_all_cached_events(conv_dir, cache_path)

    results: dict[str, dict] = {}
    for spec in windows_spec:
        wid = str(spec.get("id") or "5h")
        duration = max(60, int(spec.get("duration_sec") or (18000 if wid == "5h" else 604800)))
        raw_next = spec.get("next_reset_ts")
        next_reset = int(raw_next) if raw_next is not None and int(raw_next) > 0 else None
        source = str(spec.get("source") or "rolling")
        raw_prefixes = spec.get("model_prefixes")
        norm_prefixes = [_norm_model_key(p) for p in raw_prefixes if p] if isinstance(raw_prefixes, list) else []
        raw_excludes = spec.get("exclude_prefixes")
        norm_excludes = [_norm_model_key(p) for p in raw_excludes if p] if isinstance(raw_excludes, list) else []

        # If a configured reset timestamp is in the past, roll it forward by multiples of duration.
        if next_reset is not None and next_reset <= now:
            steps_fwd = ((now - next_reset) // duration) + 1
            next_reset = next_reset + steps_fwd * duration

        if next_reset is not None:
            last_reset = next_reset - duration
            anchored = True
            remaining_sec = max(0, next_reset - now)
        else:
            last_reset = now - duration
            anchored = False
            remaining_sec = None

        raw_used = spec.get("used_pct")
        used_pct = None
        if raw_used is not None:
            try:
                used_pct = max(0.0, min(100.0, float(raw_used)))
            except (TypeError, ValueError):
                used_pct = None

        bucket = empty_bucket()
        by_model: dict[str, dict] = {}

        for ev in all_events:
            _, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
            if ts < last_reset or ts > now:
                continue
            if norm_prefixes and not _event_matches_prefixes(slug, disp, norm_prefixes):
                continue
            if norm_excludes and _event_matches_prefixes(slug, disp, norm_excludes):
                continue
            pricing = resolve_pricing(slug, rules)
            cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
            add_to_bucket(bucket, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

            mkey = disp or slug or "Unknown Model"
            mb = by_model.get(mkey)
            if mb is None:
                mb = empty_bucket()
                mb["display_name"] = mkey
                mb["model_id"] = slug
                by_model[mkey] = mb
            add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        fin = finalize_bucket(bucket)
        spent_usd = fin["cost_usd"]
        est_total_usd = None
        est_remaining_usd = None
        low_confidence = False
        if used_pct is not None and used_pct > 0 and spent_usd > 0:
            est_total_usd = round(spent_usd / (used_pct / 100.0), 4)
            est_remaining_usd = round(max(0.0, est_total_usd - spent_usd), 4)
            low_confidence = used_pct < 5.0

        elapsed_pct = round(min(100.0, max(0.0, (now - last_reset) / duration * 100.0)), 1)
        models_list = [finalize_bucket(b) for b in by_model.values()]
        models_list.sort(key=lambda x: x["cost_usd"], reverse=True)

        results[wid] = {
            "id": wid,
            "duration_sec": duration,
            "source": source,
            "anchored": anchored,
            "last_reset_ts": last_reset,
            "next_reset_ts": next_reset,
            "remaining_sec": remaining_sec,
            "elapsed_pct": elapsed_pct,
            "used_pct": round(used_pct, 2) if used_pct is not None else None,
            "remaining_pct": round(100.0 - used_pct, 2) if used_pct is not None else None,
            "spent_usd": spent_usd,
            "est_total_usd": est_total_usd,
            "est_remaining_usd": est_remaining_usd,
            "low_confidence": low_confidence,
            "summary": fin,
            "by_model": models_list[:8],
        }

    return {
        "now_ts": now,
        "total_databases": total_dbs,
        "windows": results,
    }


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Antigravity usage, token metering, cache hit & USD cost analytics.")
    parser.add_argument("--mode", choices=("session", "history", "pricing", "quota"), required=True)
    parser.add_argument("--db", help="Conversation .db path (for session mode)")
    parser.add_argument("--conversations-dir", help="Directory containing conversation .db files (for history/quota mode)")
    parser.add_argument("--range", default="7d", help="today | 7d | 30d | all | custom")
    parser.add_argument("--start", default=None, help="Custom start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="Custom end date YYYY-MM-DD")
    parser.add_argument("--windows-json", default=None, help="JSON list of quota window specs (for quota mode)")
    parser.add_argument("--pricing-file", default=None, help="Path to user pricing overrides JSON")
    parser.add_argument("--cache-file", default=None, help="Path to parsed DB cache JSON")
    args = parser.parse_args()

    rules = load_pricing(args.pricing_file)

    if args.mode == "pricing":
        print(json.dumps({"rules": rules, "defaults": DEFAULT_PRICING}))
        return

    if args.mode == "session":
        if not args.db:
            raise SystemExit("--db is required for session mode")
        db_path = Path(args.db).expanduser()
        if not db_path.is_file():
            raise SystemExit(f"Conversation database not found: {db_path}")
        result = aggregate_session(db_path, rules)
        print(json.dumps(result))
        return

    conv_dir = Path(args.conversations_dir).expanduser() if args.conversations_dir else (Path.home() / ".gemini" / "antigravity" / "conversations")
    cache_path = Path(args.cache_file).expanduser() if args.cache_file else None

    if args.mode == "quota":
        default_windows = [
            {"id": "5h", "duration_sec": 18000, "next_reset_ts": None, "used_pct": None, "source": "rolling"},
            {"id": "1w", "duration_sec": 604800, "next_reset_ts": None, "used_pct": None, "source": "rolling"},
        ]
        try:
            windows_spec = json.loads(args.windows_json) if args.windows_json else default_windows
        except json.JSONDecodeError:
            windows_spec = default_windows
        result = aggregate_quota_windows(conv_dir, windows_spec, rules, cache_path)
        print(json.dumps(result))
        return

    result = aggregate_history(conv_dir, args.range, args.start, args.end, rules, cache_path)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
