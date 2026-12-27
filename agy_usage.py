#!/usr/bin/env python3
"""
agy-usage: Per-cycle, per-model, and per-conversation token & quota estimator
for Google Antigravity (CLI / remote-control / Desktop App / IDE).

Zero third-party dependencies (Python 3.9+ stdlib only).
Read-only access to local Antigravity transcripts and SQLite summaries;
only writes lightweight cycle/calibration metadata to ~/.gemini/agy-usage-state.json.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

STATE_PATH = Path.home() / ".gemini" / "agy-usage-state.json"

# Empirically measured weighting (Google AI Ultra baseline, 2026-12-22/23):
#   uncached input = 1.0x, cache read = 0.05x, output (incl. thinking) = 5.0x
#   model relative rates: Carbon = 4.0x, Neon = 1.0x (effort-invariant), Helium = 0.5x
#   >200K prompt context surcharge = 1.0x (measured at 258K context on Neon: 1.000x)
#   100% Ultra weekly pool = 800M Neon input-equiv tokens (rate = 1.25e-9 / wtok)
DEFAULT_WEIGHTS = {
    "cache_read": 0.05,
    "output": 5.0,
    "gt200k_mult": 1.0,
    "model_mult": {
        "neon": 1.0,
        "carbon": 4.0,
        "helium": 0.5,
        "hydrogen": 0.25,
        "argon": 0.5,
        "flash": 0.5,
    },
    # Weekly quota fraction consumed per 1 weighted Neon input-equivalent token
    "rate_per_weighted_token": 1.25e-9,
}

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def local_tz() -> datetime.tzinfo:
    return datetime.datetime.now().astimezone().tzinfo or datetime.timezone.utc


def parse_iso_utc(value: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def fmt_local(dt: datetime.datetime) -> str:
    return dt.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M")


def fmt_local_full(dt: datetime.datetime) -> str:
    return dt.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M:%S")


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def default_data_dirs() -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".gemini" / "antigravity-cli",
        home / ".gemini" / "antigravity",
    ]
    return [p for p in candidates if (p / "brain").is_dir()]


def find_agy_binary(explicit: str | None = None) -> str | None:
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        return None
    env_bin = os.environ.get("AGY_BIN")
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return str(p)
    found = shutil.which("agy")
    if found:
        return found
    home = Path.home()
    for candidate in (
        home / ".local" / "bin" / "agy",
        home / ".local" / "bin" / "agy.exe",
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def load_state() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return {"cycles": [], "snapshots": [], "weights": {}}
    try:
        with STATE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"cycles": [], "snapshots": [], "weights": {}}
        data.setdefault("cycles", [])
        data.setdefault("snapshots", [])
        data.setdefault("weights", {})
        return data
    except Exception:
        return {"cycles": [], "snapshots": [], "weights": {}}


def save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_PATH)
    except Exception:
        # Never fail a read-only report if state persistence cannot write.
        pass


def _is_positive_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def get_effective_weights(state: dict[str, Any]) -> dict[str, Any]:
    w = json.loads(json.dumps(DEFAULT_WEIGHTS))
    custom = state.get("weights") or {}
    for k in ("cache_read", "output", "gt200k_mult", "rate_per_weighted_token"):
        if k in custom and _is_positive_finite_number(custom[k]):
            w[k] = float(custom[k])
    if isinstance(custom.get("model_mult"), dict):
        for mk, mv in custom["model_mult"].items():
            if _is_positive_finite_number(mv):
                w["model_mult"][mk.lower()] = float(mv)
    return w


def parse_json_payload(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Fallback: scan for JSON object(s) after any leading warning lines.
    decoder = json.JSONDecoder()
    idx = 0
    best: dict[str, Any] | None = None
    while True:
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
            if isinstance(obj, dict):
                best = obj
            idx = end
        except Exception:
            idx = pos + 1
    return best


def fetch_agy_usage(
    timeout: int = 30, agy_bin_override: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    agy_bin = find_agy_binary(agy_bin_override)
    if not agy_bin:
        return None, "agy CLI not found in PATH / standard install locations"
    try:
        proc = subprocess.run(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"`{agy_bin} usage --json` timed out after {timeout}s"
    except Exception as exc:
        return None, f"failed to run `{agy_bin} usage --json`: {exc}"

    payload = parse_json_payload(proc.stdout or "")
    if payload and payload.get("status") == "SUCCESS":
        return payload, None

    err_text = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    first_line = ""
    for line in err_text.splitlines():
        line = line.strip()
        if line and not line.startswith("W"):
            first_line = line[:140]
            break
    if not first_line and err_text:
        first_line = err_text.splitlines()[0][:140]
    if proc.returncode != 0:
        return None, f"`agy usage --json` exited {proc.returncode}: {first_line or 'no output'}"
    if payload:
        return None, f"`agy usage --json` status={payload.get('status')}: {first_line}"
    return None, f"`agy usage --json` returned non-JSON output: {first_line or 'empty'}"


def extract_quota_buckets(usage_payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    if not usage_payload:
        return buckets
    groups = ((usage_payload.get("command") or {}).get("data") or {}).get("groups") or []
    for g in groups:
        gname = g.get("name", "")
        for b in g.get("buckets") or []:
            bid = b.get("id")
            if not bid:
                continue
            buckets[bid] = {
                "id": bid,
                "group": gname,
                "name": b.get("name", ""),
                "window": b.get("window", ""),
                "remaining_fraction": b.get("remaining_fraction"),
                "remaining_amount": b.get("remaining_amount"),
                "reset_time": b.get("reset_time"),
                "description": b.get("description", ""),
            }
    return buckets


def record_passive_snapshot(
    state: dict[str, Any], buckets: dict[str, dict[str, Any]], now: datetime.datetime
) -> None:
    """Record a lightweight quota snapshot (at most once per 60s) so `--calibrate` works in one step."""
    gw = buckets.get("gemini-weekly")
    if not gw or not isinstance(gw.get("remaining_fraction"), (int, float)):
        return
    g5 = buckets.get("gemini-5h")
    snaps = state.setdefault("snapshots", [])
    if snaps:
        try:
            last_ts = parse_iso_utc(snaps[-1]["ts"])
            if (now - last_ts).total_seconds() < 60:
                return
        except Exception:
            pass
    snaps.append(
        {
            "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "gemini_weekly": float(gw["remaining_fraction"]),
            "gemini_5h": (
                float(g5["remaining_fraction"])
                if g5 and isinstance(g5.get("remaining_fraction"), (int, float))
                else None
            ),
            "weekly_reset": gw.get("reset_time"),
        }
    )
    state["snapshots"] = snaps[-50:]


def record_cycle_from_buckets(
    state: dict[str, Any], buckets: dict[str, dict[str, Any]], now: datetime.datetime
) -> dict[str, Any] | None:
    # Prefer gemini-weekly; fall back to any weekly bucket that has reset_time.
    weekly = buckets.get("gemini-weekly")
    if not weekly or not weekly.get("reset_time"):
        weekly = next(
            (b for b in buckets.values() if b.get("window") == "weekly" and b.get("reset_time")),
            None,
        )
    if not weekly or not weekly.get("reset_time"):
        return None

    reset_dt = parse_iso_utc(weekly["reset_time"])
    start_dt = reset_dt - datetime.timedelta(days=7)
    bucket_id = weekly["id"]
    rem = weekly.get("remaining_fraction")

    cycles = state.setdefault("cycles", [])
    matched = None
    for c in cycles:
        if c.get("bucket") != bucket_id:
            continue
        try:
            existing_end = parse_iso_utc(c["end"])
        except Exception:
            continue
        # Treat reset timestamps within 120 seconds as the same weekly cycle.
        if abs((existing_end - reset_dt).total_seconds()) <= 120:
            matched = c
            break

    if matched is None:
        matched = {
            "bucket": bucket_id,
            "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "first_seen": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        cycles.append(matched)

    matched["last_seen"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(rem, (int, float)):
        matched["last_remaining_fraction"] = float(rem)

    cycles.sort(key=lambda x: x.get("end", ""), reverse=True)
    return matched


def model_group(model_name: str) -> str:
    low = model_name.lower()
    if any(k in low for k in ("claude", "gpt", "o1", "o3", "o4")):
        return "3p"
    return "gemini"


def model_multiplier(model_name: str, weights: dict[str, Any]) -> float:
    low = model_name.lower()
    mm = weights["model_mult"]
    for key, val in mm.items():
        if key in low:
            return val
    return 1.0


def step_weighted_tokens(
    model_name: str, inp: int, cache_read: int, out: int, weights: dict[str, Any]
) -> float:
    if model_group(model_name) != "gemini":
        return 0.0
    ctx_mult = weights["gt200k_mult"] if (inp + cache_read) > 200_000 else 1.0
    m_mult = model_multiplier(model_name, weights)
    return m_mult * ctx_mult * (
        inp + weights["cache_read"] * cache_read + weights["output"] * out
    )


def load_metadata(data_dirs: list[Path]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    meta: dict[str, dict[str, Any]] = {}
    parents: dict[str, str] = {}
    for d in data_dirs:
        db_path = d / "conversation_summaries.db"
        if not db_path.is_file():
            continue
        con = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            cur = con.cursor()
            tables = {
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "conversation_summaries" in tables:
                cols = {
                    r[1]
                    for r in cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                }
                has_parent = "parent_conversation_id" in cols
                has_preview = "preview" in cols
                sql = (
                    "SELECT conversation_id, title"
                    + (", preview" if has_preview else ", ''")
                    + (", parent_conversation_id" if has_parent else ", ''")
                    + " FROM conversation_summaries"
                )
                for cid, title, preview, parent_id in cur.execute(sql):
                    clean_title = (title or "").strip() or (preview or "").strip()
                    if cid not in meta or (not meta[cid]["title"] and clean_title):
                        meta[cid] = {"title": clean_title}
                    if parent_id:
                        parents[cid] = parent_id
            if "conversation_parents" in tables:
                for cid, pid in cur.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ):
                    if pid and cid not in parents:
                        parents[cid] = pid
        except Exception:
            continue
        finally:
            if con is not None:
                con.close()
    return meta, parents


def resolve_root(cid: str, parents: dict[str, str]) -> str:
    seen: set[str] = set()
    cur = cid
    while cur in parents and parents[cur] and cur not in seen:
        seen.add(cur)
        cur = parents[cur]
    return cur


def extract_fallback_title(first_user_content: str) -> str:
    if not first_user_content:
        return ""
    m = USER_REQ_RE.search(first_user_content)
    text = m.group(1) if m else first_user_content
    text = " ".join(text.split())
    return text[:60]


def _dedupe_data_dirs(data_dirs: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[Path] = set()
    for d in data_dirs:
        try:
            resolved = d.expanduser().resolve()
        except OSError:
            resolved = d.expanduser()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(resolved)
    return unique


def scan_usage(
    data_dirs: list[Path],
    start_utc: datetime.datetime,
    end_utc: datetime.datetime,
    weights: dict[str, Any],
    *,
    include_conversations: bool = True,
) -> dict[str, Any]:
    resolved_dirs = _dedupe_data_dirs(data_dirs)
    meta, parents = load_metadata(resolved_dirs) if include_conversations else ({}, {})
    seen_events: set[tuple[str, Any, str, int, int, int, str]] = set()

    # model -> dict of counters
    def empty_bucket() -> dict[str, Any]:
        return {
            "steps": 0,
            "steps_gt200k": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "tokens_gt200k": 0,
            "weighted_tokens": 0.0,
        }

    by_model: dict[str, dict[str, Any]] = defaultdict(empty_bucket)
    by_root: dict[str, dict[str, dict[str, Any]]] = defaultdict(
        lambda: defaultdict(empty_bucket)
    )
    children_per_root: dict[str, set[str]] = defaultdict(set)
    root_last_ts: dict[str, datetime.datetime] = {}
    fallback_titles: dict[str, str] = {}

    for d in resolved_dirs:
        brain_dir = d / "brain"
        if not brain_dir.is_dir():
            continue
        for entry in os.scandir(brain_dir):
            if not entry.is_dir():
                continue
            cid = entry.name
            tp = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
            if not tp.is_file():
                continue
            try:
                mtime = datetime.datetime.fromtimestamp(
                    tp.stat().st_mtime, tz=datetime.timezone.utc
                )
            except OSError:
                continue
            if mtime < start_utc:
                continue

            root = resolve_root(cid, parents) if include_conversations else cid
            last_model = "unknown"
            need_title = (
                include_conversations
                and cid == root
                and not (meta.get(root, {}).get("title"))
                and root not in fallback_titles
            )

            try:
                f = tp.open("r", encoding="utf-8", errors="replace")
            except OSError:
                continue

            with f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue

                    if need_title and obj.get("type") == "USER_INPUT":
                        t = extract_fallback_title(str(obj.get("content") or ""))
                        if t:
                            fallback_titles[root] = t
                            need_title = False

                    if obj.get("model"):
                        last_model = str(obj["model"])

                    if "input_tokens" not in obj:
                        continue
                    ts_str = obj.get("created_at")
                    if not ts_str:
                        continue
                    try:
                        ts = parse_iso_utc(str(ts_str))
                    except Exception:
                        continue
                    if ts < start_utc or ts > end_utc:
                        continue

                    model = str(obj.get("model") or last_model)
                    inp = int(obj.get("input_tokens") or 0)
                    cache_read = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)

                    # Deduplicate exact mirrored events across data_dirs without
                    # dropping genuine retried/rewound/resumed calls sharing step_index.
                    step_idx = obj.get("step_index")
                    ev_type = str(obj.get("type") or "")
                    ev_key = (cid, step_idx, str(ts_str), inp, cache_read, out, ev_type)
                    if ev_key in seen_events:
                        continue
                    seen_events.add(ev_key)

                    total = inp + cache_read + out
                    gt200k = (inp + cache_read) > 200_000
                    w_tok = step_weighted_tokens(model, inp, cache_read, out, weights)

                    targets = (by_model[model], by_root[root][model]) if include_conversations else (by_model[model],)
                    for target in targets:
                        target["steps"] += 1
                        if gt200k:
                            target["steps_gt200k"] += 1
                            target["tokens_gt200k"] += total
                        target["input_tokens"] += inp
                        target["cache_read_tokens"] += cache_read
                        target["output_tokens"] += out
                        target["total_tokens"] += total
                        target["weighted_tokens"] += w_tok

                    if include_conversations:
                        if cid != root:
                            children_per_root[root].add(cid)
                        if root not in root_last_ts or ts > root_last_ts[root]:
                            root_last_ts[root] = ts

    rate = weights["rate_per_weighted_token"]

    models_list = []
    totals = empty_bucket()
    for m, stats in sorted(
        by_model.items(), key=lambda kv: kv[1]["weighted_tokens"], reverse=True
    ):
        for k in (
            "steps",
            "steps_gt200k",
            "input_tokens",
            "cache_read_tokens",
            "output_tokens",
            "total_tokens",
            "tokens_gt200k",
        ):
            totals[k] += stats[k]
        totals["weighted_tokens"] += stats["weighted_tokens"]
        models_list.append(
            {
                "model": m,
                "group": model_group(m),
                **stats,
                "gt200k_pct": (
                    round(stats["tokens_gt200k"] / stats["total_tokens"] * 100, 1)
                    if stats["total_tokens"] > 0
                    else 0.0
                ),
                "est_weekly_pct": round(stats["weighted_tokens"] * rate * 100, 2),
            }
        )

    totals["gt200k_pct"] = (
        round(totals["tokens_gt200k"] / totals["total_tokens"] * 100, 1)
        if totals["total_tokens"] > 0
        else 0.0
    )
    totals["est_weekly_pct"] = round(totals["weighted_tokens"] * rate * 100, 2)

    convs_list = []
    for root, mdict in by_root.items():
        agg = empty_bucket()
        m_summary = []
        for m, st in sorted(
            mdict.items(), key=lambda kv: kv[1]["total_tokens"], reverse=True
        ):
            for k in (
                "steps",
                "steps_gt200k",
                "input_tokens",
                "cache_read_tokens",
                "output_tokens",
                "total_tokens",
                "tokens_gt200k",
            ):
                agg[k] += st[k]
            agg["weighted_tokens"] += st["weighted_tokens"]
            m_summary.append({"model": m, "total_tokens": st["total_tokens"]})

        title = (
            meta.get(root, {}).get("title")
            or fallback_titles.get(root)
            or "(untitled)"
        )
        title = " ".join(title.split())
        convs_list.append(
            {
                "conversation_id": root,
                "short_id": root[:8],
                "title": title,
                "subagent_count": len(children_per_root.get(root, set())),
                "last_active": root_last_ts[root].strftime("%Y-%m-%dT%H:%M:%SZ"),
                **agg,
                "est_weekly_pct": round(agg["weighted_tokens"] * rate * 100, 2),
                "models": m_summary,
            }
        )

    convs_list.sort(
        key=lambda x: (x["est_weekly_pct"], x["total_tokens"]), reverse=True
    )

    return {
        "window": {
            "start": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "root_conversations": len(convs_list),
        "subagent_dirs": sum(len(v) for v in children_per_root.values()),
        "totals": totals,
        "by_model": models_list,
        "conversations": convs_list,
    }


def render_table(headers: list[str], rows: list[list[str]], right_align: set[int]) -> str:
    widths = [display_width(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], display_width(cell))

    def pad(text: str, width: int, right: bool) -> str:
        gap = max(0, width - display_width(text))
        return (" " * gap + text) if right else (text + " " * gap)

    lines = [
        "  ".join(pad(h, widths[i], i in right_align) for i, h in enumerate(headers)),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for r in rows:
        lines.append(
            "  ".join(pad(r[i], widths[i], i in right_align) for i in range(len(headers)))
        )
    return "\n".join(lines)


def display_width(s: str) -> int:
    # Approximate terminal width for CJK characters without external deps.
    import unicodedata

    w = 0
    for ch in s:
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            w += 2
        else:
            w += 1
    return w


def truncate_display(s: str, max_w: int) -> str:
    import unicodedata

    out = []
    cur = 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cur + cw > max_w - 1:
            return "".join(out) + "…"
        out.append(ch)
        cur += cw
    return "".join(out)


def redact_quota_error(quota_error: str | None) -> str:
    """Return a coarse, privacy-safe quota status string with no paths, emails, or stderr."""
    if not quota_error:
        return "offline mode"
    low = quota_error.lower()
    if "not found" in low:
        return "agy CLI not found"
    if "timed out" in low:
        return "quota query timed out"
    if "no weekly reset_time" in low:
        return "weekly reset time unavailable"
    return "quota query failed"


def sanitize_buckets_for_share(buckets: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Allowlist only non-identifying bucket fields for `--share --json` output."""
    sanitized: dict[str, dict[str, Any]] = {}
    for bid, b in buckets.items():
        sanitized[bid] = {
            "id": b.get("id", bid),
            "window": b.get("window", ""),
            "remaining_fraction": b.get("remaining_fraction"),
            "reset_time": b.get("reset_time"),
        }
    return sanitized


def print_quota_header(
    buckets: dict[str, dict[str, Any]],
    quota_error: str | None = None,
    *,
    share_mode: bool = False,
) -> None:
    if not buckets:
        reason = redact_quota_error(quota_error) if share_mode else (quota_error or "offline mode")
        print(f"Quota         : unavailable ({reason})")
        return
    gw = buckets.get("gemini-weekly")
    g5 = buckets.get("gemini-5h")
    tw = buckets.get("3p-weekly")
    t5 = buckets.get("3p-5h")
    if gw:
        rem = gw.get("remaining_fraction")
        rem_s = f"{rem * 100:.1f}% remaining (used {(1 - rem) * 100:.1f}%)" if isinstance(rem, (int, float)) else "N/A"
        rst = fmt_local(parse_iso_utc(gw["reset_time"])) if gw.get("reset_time") else "N/A"
        print(f"Gemini Weekly : {rem_s} | resets {rst}")
    if g5:
        rem = g5.get("remaining_fraction")
        rem_s = f"{rem * 100:.1f}% remaining" if isinstance(rem, (int, float)) else "N/A"
        rst = fmt_local(parse_iso_utc(g5["reset_time"])) if g5.get("reset_time") else "N/A"
        print(f"Gemini 5-Hour : {rem_s} | resets {rst}")
    if tw:
        rem = tw.get("remaining_fraction")
        if isinstance(rem, (int, float)):
            rst = fmt_local(parse_iso_utc(tw["reset_time"])) if tw.get("reset_time") else "unused"
            t5_s = (
                f" | 5h {t5['remaining_fraction'] * 100:.1f}%"
                if t5 and isinstance(t5.get("remaining_fraction"), (int, float))
                else ""
            )
            print(f"Claude/GPT    : weekly {rem * 100:.1f}% remaining ({rst}){t5_s}")


def print_report(
    report: dict[str, Any],
    buckets: dict[str, dict[str, Any]],
    label: str,
    top_n: int,
    share_mode: bool,
    quota_error: str | None = None,
    calibration_meta: dict[str, Any] | None = None,
    effective_weights: dict[str, Any] | None = None,
) -> None:
    start_dt = parse_iso_utc(report["window"]["start"])
    end_dt = parse_iso_utc(report["window"]["end"])

    if share_mode:
        print(f"=== Antigravity Usage Summary ({label}) ===")
        print(f"Window: {fmt_local(start_dt)} -> {fmt_local(end_dt)}")
        print_quota_header(buckets, quota_error, share_mode=True)
        print()
    else:
        print(f"=== Antigravity Usage Report: {label} ===")
        print(f"Window        : {fmt_local(start_dt)} -> {fmt_local(end_dt)}")
        print_quota_header(buckets, quota_error, share_mode=False)
        print(
            f"Local Scope   : {report['root_conversations']} conversations"
            + (f" (+{report['subagent_dirs']} subagents rolled up)" if report["subagent_dirs"] else "")
        )
        print()

    if not report["by_model"]:
        print("(No local token usage found in this window.)")
        return

    m_rows = []
    for m in report["by_model"]:
        est_s = f"~{m['est_weekly_pct']:.2f}%" if m["group"] == "gemini" else "(3p)"
        m_rows.append(
            [
                m["model"],
                str(m["steps"]),
                fmt_tokens(m["input_tokens"]),
                fmt_tokens(m["cache_read_tokens"]),
                fmt_tokens(m["output_tokens"]),
                fmt_tokens(m["total_tokens"]),
                f"{m['gt200k_pct']:.0f}%",
                est_s,
            ]
        )
    tot = report["totals"]
    m_rows.append(
        [
            "TOTAL",
            str(tot["steps"]),
            fmt_tokens(tot["input_tokens"]),
            fmt_tokens(tot["cache_read_tokens"]),
            fmt_tokens(tot["output_tokens"]),
            fmt_tokens(tot["total_tokens"]),
            f"{tot['gt200k_pct']:.0f}%",
            f"~{tot['est_weekly_pct']:.2f}%",
        ]
    )

    print(
        render_table(
            ["Model", "Steps", "New In", "Cache Read", "Out+Think", "Total", ">200K", "Est.Wk%"],
            m_rows,
            right_align={1, 2, 3, 4, 5, 6, 7},
        )
    )
    cal = calibration_meta or {}
    ew = effective_weights or DEFAULT_WEIGHTS
    w_desc = (
        f"in=1x, cache={ew['cache_read']:g}x, out={ew['output']:g}x, >200K={ew['gt200k_mult']:g}x; "
        f"Carbon={ew['model_mult'].get('carbon', 4.0):g}x, Neon=1x, Helium={ew['model_mult'].get('helium', 0.5):g}x"
    )
    if cal.get("calibrated_at"):
        cal_day = str(cal["calibrated_at"])[:10]
        cal_rate = ew["rate_per_weighted_token"]
        print(
            f"\nNote: Est.Wk% uses your local calibrated rate ({cal_rate:.2e}/wtok, calibrated {cal_day}; {w_desc})."
        )
    else:
        print(
            f"\nNote: Est.Wk% uses default Ultra-tier baseline ({w_desc}). "
            "On Pro or other tiers, run `--calibrate --apply` to calibrate for your own plan."
        )

    if share_mode:
        return

    convs = report["conversations"]
    if not convs:
        return
    shown = convs if top_n <= 0 else convs[:top_n]
    print(f"\n--- Top Conversations (showing {len(shown)} of {len(convs)}, sorted by Est.Wk%) ---")
    c_rows = []
    for c in shown:
        last_s = parse_iso_utc(c["last_active"]).astimezone(local_tz()).strftime("%m-%d %H:%M")
        sub_tag = f" (+{c['subagent_count']})" if c["subagent_count"] else ""
        top_models = ", ".join(
            f"{m['model'].replace('gemini-4-', '').replace('gemini-', '')}:{fmt_tokens(m['total_tokens'])}"
            for m in c["models"][:2]
        )
        c_rows.append(
            [
                c["short_id"],
                last_s,
                str(c["steps"]),
                fmt_tokens(c["input_tokens"]),
                fmt_tokens(c["cache_read_tokens"]),
                fmt_tokens(c["output_tokens"]),
                fmt_tokens(c["total_tokens"]),
                f"~{c['est_weekly_pct']:.2f}%",
                truncate_display(c["title"] + sub_tag, 38),
                top_models,
            ]
        )
    print(
        render_table(
            ["ID", "Last Active", "Steps", "New In", "Cache", "Out", "Total", "Est.Wk%", "Title", "Models"],
            c_rows,
            right_align={2, 3, 4, 5, 6, 7},
        )
    )


def handle_calibrate(
    data_dirs: list[Path],
    state: dict[str, Any],
    apply_update: bool,
    agy_bin_override: str | None = None,
) -> int:
    now = utc_now()
    usage_payload, quota_error = fetch_agy_usage(agy_bin_override=agy_bin_override)
    buckets = extract_quota_buckets(usage_payload)
    gw = buckets.get("gemini-weekly")
    g5 = buckets.get("gemini-5h")
    if not gw or not isinstance(gw.get("remaining_fraction"), (int, float)):
        detail = f" ({quota_error})" if quota_error else ""
        print(
            f"Error: could not read gemini-weekly remaining_fraction from `agy usage --json`{detail}.",
            file=sys.stderr,
        )
        return 1

    record_cycle_from_buckets(state, buckets, now)
    weights = get_effective_weights(state)

    snap = {
        "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gemini_weekly": float(gw["remaining_fraction"]),
        "gemini_5h": float(g5["remaining_fraction"]) if g5 and isinstance(g5.get("remaining_fraction"), (int, float)) else None,
        "weekly_reset": gw.get("reset_time"),
    }

    prev_snaps = state.get("snapshots") or []
    print(f"Snapshot recorded at {fmt_local_full(now)}:")
    print(f"  gemini-weekly remaining : {snap['gemini_weekly'] * 100:.4f}%")
    if snap["gemini_5h"] is not None:
        print(f"  gemini-5h remaining     : {snap['gemini_5h'] * 100:.4f}%")

    # Find most recent previous snapshot within 24h in the same weekly cycle.
    candidate = None
    for s in reversed(prev_snaps):
        if s.get("weekly_reset") != snap["weekly_reset"]:
            continue
        try:
            pts = parse_iso_utc(s["ts"])
        except Exception:
            continue
        age_sec = (now - pts).total_seconds()
        if 30 <= age_sec <= 86400 and s["gemini_weekly"] > snap["gemini_weekly"]:
            candidate = (pts, s)
            break

    prev_snaps.append(snap)
    state["snapshots"] = prev_snaps[-50:]

    if candidate is None:
        save_state(state)
        print("\nBaseline snapshot saved. Use Antigravity for a few turns (ideally when other")
        print("family members are idle), then run `agy-usage --calibrate --apply` again.")
        return 0

    pts, ps = candidate
    delta_weekly = ps["gemini_weekly"] - snap["gemini_weekly"]
    rep = scan_usage(data_dirs, pts, now, weights)
    local_w = rep["totals"]["weighted_tokens"]
    print(f"\nCompared against snapshot at {fmt_local_full(pts)} ({int((now - pts).total_seconds())}s ago):")
    print(f"  Δgemini-weekly          : {delta_weekly * 100:.4f}%")
    if snap["gemini_5h"] is not None and ps.get("gemini_5h") is not None:
        delta_5h = ps["gemini_5h"] - snap["gemini_5h"]
        if delta_weekly > 0:
            ratio = delta_5h / delta_weekly
            print(f"  Δgemini-5h              : {delta_5h * 100:.4f}% (ratio Δ5h/Δwk = {ratio:.2f}x)")
    print(f"  Local Gemini weighted   : {local_w:,.0f} input-equiv tokens ({rep['totals']['steps']} steps)")

    if local_w <= 0:
        save_state(state)
        print("\nNo local Gemini tokens found between snapshots; cannot calibrate.")
        return 0

    measured_rate = delta_weekly / local_w
    current_rate = weights["rate_per_weighted_token"]
    print(f"  Current rate            : {current_rate:.4e} weekly-frac / weighted-tok")
    print(f"  Measured rate           : {measured_rate:.4e} weekly-frac / weighted-tok")

    if apply_update:
        w_cfg = state.setdefault("weights", {})
        w_cfg["rate_per_weighted_token"] = measured_rate
        w_cfg["calibrated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        print("\nUpdated saved calibration rate in ~/.gemini/agy-usage-state.json.")
    else:
        print("\nDry run only. Pass `--calibrate --apply` to save this measured rate.")

    save_state(state)
    return 0


def handle_export_calibration(state: dict[str, Any]) -> int:
    weights = get_effective_weights(state)
    saved = state.get("weights") or {}
    payload = {
        "weights": weights,
        "calibrated_at": saved.get("calibrated_at"),
        "source": "local_calibrated" if saved.get("calibrated_at") else "default_baseline",
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def handle_import_calibration(state: dict[str, Any], raw_or_path: str) -> int:
    text = raw_or_path.strip()
    if not text.startswith("{"):
        try:
            p = Path(text).expanduser()
            if p.is_file():
                text = p.read_text(encoding="utf-8")
        except (OSError, ValueError):
            pass
    try:
        obj = json.loads(text)
    except Exception as exc:
        print(f"Error: invalid JSON for --import-calibration: {exc}", file=sys.stderr)
        return 1
    if not isinstance(obj, dict):
        print("Error: expected a JSON object.", file=sys.stderr)
        return 1

    # Reject contaminated benchmark run files before touching local state.
    analysis = obj.get("analysis")
    if isinstance(analysis, dict):
        warns = analysis.get("warnings") or []
        contam = [w for w in warns if "contaminated" in str(w).lower()]
        if contam:
            print(
                "Error: refusing to import calibration from a contaminated benchmark run:\n  - "
                + "\n  - ".join(str(w) for w in contam),
                file=sys.stderr,
            )
            return 1

    # Accept either {"weights": {...}, "calibrated_at": ...} or a direct weights dict.
    incoming = obj.get("weights") if isinstance(obj.get("weights"), dict) else obj
    if not isinstance(incoming, dict) or not incoming:
        print("Error: no valid weights object found in calibration payload.", file=sys.stderr)
        return 1

    # Sanity-check core ratios if present.
    if "cache_read" in incoming:
        cr = incoming["cache_read"]
        if not _is_positive_finite_number(cr) or not (0.001 <= cr <= 1.0):
            print(f"Error: implausible cache_read ratio ({cr}); refusing import.", file=sys.stderr)
            return 1
    if "output" in incoming:
        ot = incoming["output"]
        if not _is_positive_finite_number(ot) or not (0.5 <= ot <= 30.0):
            print(f"Error: implausible output ratio ({ot}); refusing import.", file=sys.stderr)
            return 1

    w_cfg = state.setdefault("weights", {})
    applied_keys = []
    for k in ("cache_read", "output", "gt200k_mult", "rate_per_weighted_token"):
        if k in incoming and _is_positive_finite_number(incoming[k]):
            w_cfg[k] = float(incoming[k])
            applied_keys.append(k)
    if isinstance(incoming.get("model_mult"), dict):
        mm = w_cfg.setdefault("model_mult", {})
        for mk, mv in incoming["model_mult"].items():
            if _is_positive_finite_number(mv):
                mm[str(mk).lower()] = float(mv)
        applied_keys.append("model_mult")
    cal_at = obj.get("calibrated_at") or incoming.get("calibrated_at")
    if isinstance(cal_at, str) and cal_at:
        w_cfg["calibrated_at"] = cal_at
    elif "calibrated_at" not in w_cfg:
        w_cfg["calibrated_at"] = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")

    if not applied_keys:
        print("Error: no recognized positive numeric weight fields found.", file=sys.stderr)
        return 1

    save_state(state)
    print(f"Imported calibration fields ({', '.join(applied_keys)}) into {STATE_PATH}.")
    return 0


def parse_date_arg(value: str, is_end: bool = False) -> datetime.datetime:
    value = value.strip()
    if len(value) == 10:
        dt = datetime.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=local_tz())
        if is_end:
            dt = dt + datetime.timedelta(days=1) - datetime.timedelta(seconds=1)
        return dt.astimezone(datetime.timezone.utc)
    dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz())
    return dt.astimezone(datetime.timezone.utc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agy-usage",
        description="Inspect Google Antigravity per-cycle, per-model, and per-conversation token usage.",
    )
    parser.add_argument("--days", type=float, help="Inspect the last N days instead of the current weekly cycle.")
    parser.add_argument("--since", type=str, help="Start date/time (YYYY-MM-DD or ISO-8601, local time if no tz).")
    parser.add_argument("--until", type=str, help="End date/time (YYYY-MM-DD or ISO-8601, defaults to now).")
    parser.add_argument("--cycles", action="store_true", help="List recorded weekly quota cycles.")
    parser.add_argument("--cycle", type=int, help="Inspect a recorded weekly cycle by index (0 = latest, 1 = previous, ...).")
    parser.add_argument("--top", type=int, default=15, help="Number of top conversations to display (0 = all, default: 15).")
    parser.add_argument("--share", action="store_true", help="Privacy-safe summary without conversation IDs or titles.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.add_argument("--no-quota", action="store_true", help="Skip calling `agy usage --json`.")
    parser.add_argument("--agy-bin", type=str, help="Explicit path to the `agy` CLI binary.")
    parser.add_argument("--calibrate", action="store_true", help="Record a quota snapshot and measure calibration rate.")
    parser.add_argument("--apply", action="store_true", help="With --calibrate, persist the newly measured rate.")
    parser.add_argument("--export-calibration", action="store_true", help="Print current calibration weights JSON for sharing within the same plan tier.")
    parser.add_argument("--import-calibration", type=str, metavar="JSON_OR_FILE", help="Merge calibration weights from a JSON string or file without overwriting local cycles.")
    parser.add_argument("--data-dir", action="append", help="Override Antigravity data dir (can be specified multiple times).")
    args = parser.parse_args(argv)

    data_dirs = [Path(p).expanduser() for p in args.data_dir] if args.data_dir else default_data_dirs()
    state = load_state()

    if args.export_calibration:
        return handle_export_calibration(state)
    if args.import_calibration:
        return handle_import_calibration(state, args.import_calibration)
    if args.calibrate:
        return handle_calibrate(
            data_dirs, state, apply_update=args.apply, agy_bin_override=args.agy_bin
        )

    now = utc_now()
    buckets: dict[str, dict[str, Any]] = {}
    quota_error: str | None = None
    current_cycle = None

    if not args.no_quota:
        usage_payload, quota_error = fetch_agy_usage(agy_bin_override=args.agy_bin)
        buckets = extract_quota_buckets(usage_payload)
        current_cycle = record_cycle_from_buckets(state, buckets, now)
        if buckets:
            record_passive_snapshot(state, buckets, now)
        if current_cycle is not None or buckets:
            save_state(state)
        if buckets and current_cycle is None and not quota_error:
            quota_error = "no weekly reset_time returned yet (unused or API-key mode)"

    cycles = state.get("cycles") or []

    if args.cycles:
        if args.json:
            print(json.dumps(cycles, ensure_ascii=False, indent=2))
            return 0
        if not cycles:
            print("No weekly cycles recorded yet. Run `agy-usage` while signed in to record the current cycle.")
            return 0
        rows = []
        for i, c in enumerate(cycles):
            s = fmt_local(parse_iso_utc(c["start"]))
            e = fmt_local(parse_iso_utc(c["end"]))
            rem = c.get("last_remaining_fraction")
            rem_s = f"{rem * 100:.1f}%" if isinstance(rem, (int, float)) else "N/A"
            rows.append([str(i), c.get("bucket", ""), s, e, rem_s])
        print(render_table(["Index", "Bucket", "Cycle Start", "Cycle Reset", "Last Rem"], rows, right_align={0, 4}))
        return 0

    weights = get_effective_weights(state)

    # Resolve time window.
    if args.since:
        try:
            start_utc = parse_date_arg(args.since, is_end=False)
            end_utc = parse_date_arg(args.until, is_end=True) if args.until else now
        except ValueError as exc:
            print(f"Error: invalid date argument: {exc}", file=sys.stderr)
            return 1
        label = f"Custom ({args.since} -> {args.until or 'now'})"
    elif args.days is not None:
        end_utc = now
        start_utc = now - datetime.timedelta(days=args.days)
        label = f"Last {args.days:g} Days"
    elif args.cycle is not None:
        if args.cycle < 0 or args.cycle >= len(cycles):
            print(f"Error: cycle index {args.cycle} out of range (0..{max(0, len(cycles) - 1)}). Run `--cycles` to list.", file=sys.stderr)
            return 1
        c = cycles[args.cycle]
        start_utc = parse_iso_utc(c["start"])
        end_utc = min(parse_iso_utc(c["end"]), now) if args.cycle == 0 else parse_iso_utc(c["end"])
        label = f"Weekly Cycle #{args.cycle}"
    elif current_cycle is not None:
        start_utc = parse_iso_utc(current_cycle["start"])
        end_utc = now
        label = "Current Weekly Quota Cycle"
    elif cycles:
        c = cycles[0]
        start_utc = parse_iso_utc(c["start"])
        end_utc = min(parse_iso_utc(c["end"]), now)
        label = "Last Recorded Weekly Cycle (offline)"
    else:
        end_utc = now
        start_utc = now - datetime.timedelta(days=7)
        label = "Last 7 Days (quota unavailable)"

    report = scan_usage(
        data_dirs,
        start_utc,
        end_utc,
        weights,
        include_conversations=not args.share,
    )

    if args.json:
        if args.share:
            out_obj: dict[str, Any] = {
                "label": label,
                "quota": sanitize_buckets_for_share(buckets),
                "window": report["window"],
                "totals": report["totals"],
                "by_model": report["by_model"],
            }
        else:
            out_obj = {
                "label": label,
                "quota": buckets,
                "window": report["window"],
                "root_conversations": report["root_conversations"],
                "subagent_dirs": report["subagent_dirs"],
                "totals": report["totals"],
                "by_model": report["by_model"],
                "conversations": (
                    report["conversations"] if args.top <= 0 else report["conversations"][: args.top]
                ),
            }
        print(json.dumps(out_obj, ensure_ascii=False, indent=2))
        return 0

    print_report(
        report,
        buckets,
        label=label,
        top_n=args.top,
        share_mode=args.share,
        quota_error=quota_error,
        calibration_meta=state.get("weights"),
        effective_weights=weights,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
