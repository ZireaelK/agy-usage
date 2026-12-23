#!/usr/bin/env python3
"""
calibrate_bench.py: Low-cost orthogonal quota calibration benchmark for agy-usage.

Measures per-token weekly quota consumption for:
  - Gemini Neon (<=200K uncached input, cache read, output+thinking)
  - Gemini Neon (>200K long-context input and cache read)
  - Gemini Neon effort check (xhigh vs medium)
  - Gemini Carbon relative multiplier
  - Gemini Helium relative multiplier

Guards:
  - Top-of-hour avoidance (default safe window: minutes 18..52) to avoid hourly jobs.
  - Pre-run 60s idle verification (Δweekly == 0 and Δ5h == 0).
  - Per-probe Δ5h / Δweekly cleanliness check (clean single-user window ≈ 4.0x).
  - Uses `--input-format stream-json` over stdin (avoids Linux 128KB argv limit).
  - Reads exact token columns from local `transcript.jsonl` to match `agy_usage.py`.

Zero third-party dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

# Import shared helpers from sibling agy_usage.py
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agy_usage as au  # noqa: E402

# 128 distinct common English words (~1.0-1.05 tokens per word+space in SentencePiece)
WORD_POOL = [
    "amber", "anchor", "apple", "arch", "arrow", "aspen", "atlas", "autumn",
    "badge", "bamboo", "banner", "barrel", "basin", "beacon", "birch", "blade",
    "bloom", "boulder", "branch", "breeze", "bridge", "brook", "cabin", "cactus",
    "candle", "canyon", "canvas", "cedar", "chalk", "cinder", "citrus", "cliff",
    "cloud", "clover", "cobalt", "comet", "compass", "copper", "coral", "crane",
    "creek", "crest", "crown", "crystal", "cypress", "dagger", "dawn", "delta",
    "desert", "dewdrop", "dolphin", "drift", "dune", "eagle", "ember", "falcon",
    "feather", "fern", "fjord", "flame", "flint", "forest", "fossil", "fountain",
    "frost", "garden", "garnet", "geyser", "glacier", "granite", "grove", "harbor",
    "harvest", "hazel", "hearth", "heather", "helmet", "horizon", "island", "ivory",
    "jasper", "juniper", "kayak", "kettle", "lagoon", "lantern", "larch", "laurel",
    "ledge", "lemon", "lichen", "linden", "lotus", "lumber", "magnet", "maple",
    "marble", "marsh", "meadow", "meteor", "mineral", "mirror", "moss", "mountain",
    "nectar", "needle", "north", "oak", "oasis", "ocean", "ochre", "olive",
    "opal", "orchard", "orchid", "osprey", "otter", "pebble", "pelican", "pepper",
    "petal", "pillar", "pine", "planet", "plaza", "plume", "pocket", "poplar",
]

MODEL_ID_RE = re.compile(r"\b(gemini-[a-z0-9._-]+)\b", re.I)


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def generate_payload(num_words: int, tag: str) -> str:
    """Generate unique, incompressible common-English payload to avoid prefix cache hits."""
    nonce = uuid.uuid4().hex
    rng = random.Random(nonce)
    lines = [
        f"[agy-usage-calib:{tag}:{nonce}]",
        "Below is synthetic reference data for a latency/accounting test.",
        "Do NOT call any tools, do NOT summarize the data, and do NOT explain anything.",
        "Reply with ONLY the single word: OK",
        "",
        "BEGIN_DATA",
    ]
    chunk_size = 24
    full_lines = num_words // chunk_size
    rem = num_words % chunk_size
    for _ in range(full_lines):
        lines.append(" ".join(rng.choices(WORD_POOL, k=chunk_size)))
    if rem:
        lines.append(" ".join(rng.choices(WORD_POOL, k=rem)))
    lines.append("END_DATA")
    lines.append("Remember: Do NOT call any tools. Reply with ONLY the single word: OK")
    return "\n".join(lines)


def generate_output_prompt() -> str:
    nonce = uuid.uuid4().hex
    return (
        f"[agy-usage-calib:output:{nonce}]\n"
        "Do NOT call any tools.\n"
        "Write an exhaustive, textbook-depth systems engineering treatise on designing a "
        "distributed, fault-tolerant write-ahead log and replicated state machine in Go.\n"
        "Cover ALL 12 sections below in full prose with concrete algorithms, invariants, "
        "failure scenarios, and complete Go pseudocode (aim for at least 6,000 words total; "
        "do not stop early or abbreviate sections):\n"
        "1. Storage layout, segment rotation, CRC framing, and torn-write recovery\n"
        "2. Group commit batching, fsync pipelining, and io_uring vs pwrite trade-offs\n"
        "3. Raft leader election, PreVote, CheckQuorum, and split-brain edge cases\n"
        "4. Log replication pipelining, flow control, and slow-follower catch-up\n"
        "5. Snapshot streaming, copy-on-write state machines, and compaction barriers\n"
        "6. Linearizable reads (ReadIndex vs leader lease) and clock-skew hazards\n"
        "7. Joint consensus membership changes and learner promotion safety\n"
        "8. Backpressure, bounded queues, and tail-latency isolation under disk stalls\n"
        "9. Checksum scrubbing, bit-rot detection, and rolling cluster repair\n"
        "10. Deterministic simulation testing with fault injection (network partitions, crashes)\n"
        "11. Observability metrics, lock contention profiling, and production runbooks\n"
        "12. End-to-end Go reference implementation sketch of the core log & consensus loop\n"
    )


def fetch_available_models(agy_bin: str) -> list[str]:
    try:
        proc = subprocess.run(
            [agy_bin, "models"],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except Exception:
        return []
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    seen: list[str] = []
    for m in MODEL_ID_RE.findall(combined):
        ml = m.lower()
        if ml not in seen:
            seen.append(ml)
    return seen


def pick_model(available: list[str], family: str, preferred_efforts: tuple[str, ...], fallback: str) -> str:
    fam = family.lower()
    candidates = [m for m in available if fam in m and "orchestrator" not in m]
    if not candidates:
        return fallback
    for eff in preferred_efforts:
        for c in candidates:
            if c.endswith(f"-{eff}") or f"-{eff}-" in c:
                return c
    return candidates[0]


def resolve_models(agy_bin: str, args: argparse.Namespace) -> tuple[dict[str, str], list[str]]:
    avail = fetch_available_models(agy_bin)
    resolved = {
        "neon_base": args.neon_model
        or pick_model(avail, "neon", ("medium", "high", "low"), "gemini-4-neon-medium"),
        "neon_xhigh": args.neon_xhigh_model
        or pick_model(avail, "neon", ("xhigh", "high"), "gemini-4-neon-xhigh"),
        "carbon": args.carbon_model
        or pick_model(avail, "carbon", ("high", "medium"), "gemini-4-carbon-high"),
        "helium": args.helium_model
        or pick_model(avail, "helium", ("high", "medium", "xhigh"), "gemini-helium-high"),
    }
    return resolved, avail


def read_quota_snapshot(agy_bin: str) -> tuple[dict[str, Any] | None, str | None]:
    payload, err = au.fetch_agy_usage(timeout=30, agy_bin_override=agy_bin)
    if err or not payload:
        return None, err or "empty usage payload"
    buckets = au.extract_quota_buckets(payload)
    gw = buckets.get("gemini-weekly")
    g5 = buckets.get("gemini-5h")
    if not gw or not isinstance(gw.get("remaining_fraction"), (int, float)):
        return None, "gemini-weekly remaining_fraction missing in agy usage output"
    return {
        "ts": au.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "weekly_rem": float(gw["remaining_fraction"]),
        "weekly_reset": gw.get("reset_time"),
        "h5_rem": float(g5["remaining_fraction"]) if g5 and isinstance(g5.get("remaining_fraction"), (int, float)) else None,
        "h5_reset": g5.get("reset_time") if g5 else None,
    }, None


def parse_start_at(value: str, now: datetime.datetime | None = None) -> datetime.datetime:
    """Parse local start time as 'HH:MM' (next occurrence) or 'YYYY-MM-DD HH:MM'."""
    now = now or datetime.datetime.now()
    s = value.strip()
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        hh, mm = (int(x) for x in s.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"invalid HH:MM time: {value!r}")
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        return target
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"unsupported --start-at format {value!r}; use 'HH:MM' or 'YYYY-MM-DD HH:MM'")


def wait_until(target: datetime.datetime) -> None:
    while True:
        now = datetime.datetime.now()
        rem = (target - now).total_seconds()
        if rem <= 0:
            log(f"Reached scheduled start time {target.strftime('%Y-%m-%d %H:%M:%S')}.")
            return
        time.sleep(min(rem, 30.0))


def wait_for_safe_minute(safe_start: int, safe_end: int, enabled: bool) -> None:
    if not enabled:
        return
    while True:
        now = datetime.datetime.now()
        if safe_start <= now.minute <= safe_end:
            return
        # Compute next safe_start minute
        if now.minute < safe_start:
            target = now.replace(minute=safe_start, second=5, microsecond=0)
        else:
            target = (now + datetime.timedelta(hours=1)).replace(
                minute=safe_start, second=5, microsecond=0
            )
        wait_s = max(5, int((target - now).total_seconds()))
        log(
            f"Top-of-hour guard active (minute=:{now.minute:02d}, safe window :{safe_start:02d}..:{safe_end:02d}). "
            f"Sleeping {wait_s}s until {target.strftime('%H:%M:%S')}..."
        )
        time.sleep(min(wait_s, 30))


def wait_for_idle(agy_bin: str, idle_seconds: int, max_attempts: int = 5) -> dict[str, Any]:
    for attempt in range(1, max_attempts + 1):
        s1, err = read_quota_snapshot(agy_bin)
        if err or not s1:
            raise RuntimeError(f"Quota read failed during idle check: {err}")
        log(
            f"Idle check {attempt}/{max_attempts}: weekly={s1['weekly_rem']*100:.4f}% "
            f"5h={s1['h5_rem']*100 if s1['h5_rem'] is not None else -1:.4f}%, waiting {idle_seconds}s..."
        )
        time.sleep(idle_seconds)
        s2, err = read_quota_snapshot(agy_bin)
        if err or not s2:
            raise RuntimeError(f"Quota read failed during idle check: {err}")
        dw = s1["weekly_rem"] - s2["weekly_rem"]
        d5 = (s1["h5_rem"] - s2["h5_rem"]) if (s1["h5_rem"] is not None and s2["h5_rem"] is not None) else 0.0
        if abs(dw) < 1e-9 and abs(d5) < 1e-9:
            log("Idle check PASSED (zero background quota movement).")
            return s2
        log(
            f"Background activity detected (Δweekly={dw*100:.5f}%, Δ5h={d5*100:.5f}%). "
            "Waiting 30s before retrying idle check..."
        )
        time.sleep(30)
    raise RuntimeError("Background quota activity did not settle after maximum idle checks.")


def read_transcript_slice(
    data_dirs: list[Path], conv_id: str, min_step_index: int
) -> tuple[dict[str, Any], int]:
    """Read exact token counts from transcript.jsonl for steps with step_index > min_step_index."""
    tp = None
    for d in data_dirs:
        cand = d / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if cand.is_file():
            tp = cand
            break
    out = {
        "steps": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "max_prompt_tokens": 0,
        "models": [],
        "transcript_found": tp is not None,
    }
    max_idx = min_step_index
    if tp is None:
        return out, max_idx

    models_seen: list[str] = []
    with tp.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            idx = obj.get("step_index")
            if isinstance(idx, int) and idx > max_idx:
                max_idx = idx
            if not isinstance(idx, int) or idx <= min_step_index:
                continue
            if "input_tokens" not in obj:
                continue
            inp = int(obj.get("input_tokens") or 0)
            cac = int(obj.get("cache_read_tokens") or 0)
            ot = int(obj.get("output_tokens") or 0)
            out["steps"] += 1
            out["input_tokens"] += inp
            out["cache_read_tokens"] += cac
            out["output_tokens"] += ot
            out["max_prompt_tokens"] = max(out["max_prompt_tokens"], inp + cac)
            m = obj.get("model")
            if m and m not in models_seen:
                models_seen.append(str(m))
    out["models"] = models_seen
    return out, max_idx


class StreamSession:
    """Persistent `agy --input-format stream-json --output-format stream-json` process."""

    def __init__(self, agy_bin: str, model: str, cwd: str) -> None:
        cmd = [
            agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--disable-slash-commands",
        ]
        self.model = model
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.conversation_id: str | None = None

    def send_turn(self, content: str, timeout: int = 360) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        msg = {"event": "user", "message": {"content": content}}
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() > deadline:
                self.close(force=True)
                raise TimeoutError(f"Turn timed out after {timeout}s on model {self.model}")
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"agy stream-json closed unexpectedly (rc={self.proc.poll()}): {err[:300]}")
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            etype = ev.get("event")
            if etype == "init":
                cid = (ev.get("init") or {}).get("conversation_id") or ev.get("conversation_id")
                if cid:
                    self.conversation_id = str(cid)
            elif etype == "result":
                res = ev.get("result") or ev
                cid = res.get("conversation_id")
                if cid:
                    self.conversation_id = str(cid)
                return res

    def close(self, force: bool = False) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        if force:
            try:
                self.proc.kill()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=15)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def evaluate_quota_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    dw = before["weekly_rem"] - after["weekly_rem"]
    weekly_rolled = before.get("weekly_reset") != after.get("weekly_reset")
    h5_rolled = before.get("h5_reset") != after.get("h5_reset")
    d5 = None
    ratio = None
    if before.get("h5_rem") is not None and after.get("h5_rem") is not None and not h5_rolled:
        d5 = before["h5_rem"] - after["h5_rem"]
        if dw > 0:
            ratio = d5 / dw

    contaminated = False
    reason = ""
    if weekly_rolled:
        contaminated = True
        reason = "weekly_window_rolled"
    elif dw <= 0:
        contaminated = True
        reason = "zero_or_negative_weekly_delta"
    elif ratio is not None and not (3.4 <= ratio <= 4.6):
        contaminated = True
        reason = f"ratio_5h_to_wk_out_of_range({ratio:.2f}x)"

    return {
        "delta_weekly": dw,
        "delta_5h": d5,
        "ratio_5h_to_wk": ratio,
        "weekly_rolled": weekly_rolled,
        "h5_rolled": h5_rolled,
        "contaminated": contaminated,
        "contamination_reason": reason,
    }


def read_stable_quota(
    agy_bin: str, expected_near: float | None = None, attempts: int = 3
) -> tuple[dict[str, Any] | None, str | None]:
    """Read quota and guard against transient stale-replica/reservation jumps."""
    last_snap = None
    for i in range(attempts):
        snap, err = read_quota_snapshot(agy_bin)
        if err or not snap:
            return None, err
        last_snap = snap
        if expected_near is None or abs(snap["weekly_rem"] - expected_near) <= 0.0005:
            return snap, None
        log(
            f"  Quota read jumped ({expected_near*100:.4f}% -> {snap['weekly_rem']*100:.4f}%, "
            f"attempt {i+1}/{attempts}); waiting 8s to confirm stable reading..."
        )
        time.sleep(8)
        snap2, err2 = read_quota_snapshot(agy_bin)
        if not err2 and snap2:
            if abs(snap2["weekly_rem"] - snap["weekly_rem"]) <= 1e-6 or abs(snap2["weekly_rem"] - expected_near) <= 0.0005:
                return snap2, None
            last_snap = snap2
    return last_snap, None


def read_after_settled(
    agy_bin: str, before: dict[str, Any], settle_seconds: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    time.sleep(settle_seconds)
    after, err = read_stable_quota(agy_bin, expected_near=before["weekly_rem"])
    if err or not after:
        raise RuntimeError(f"Failed reading post-probe quota: {err}")
    ev = evaluate_quota_delta(before, after)
    # If backend settlement lagged slightly, wait once more and re-check.
    if ev["delta_weekly"] <= 0 and not ev["weekly_rolled"]:
        log(f"  Δweekly=0 after {settle_seconds}s; waiting another {settle_seconds}s for settlement...")
        time.sleep(settle_seconds)
        after2, err2 = read_stable_quota(agy_bin, expected_near=before["weekly_rem"])
        if not err2 and after2:
            after = after2
            ev = evaluate_quota_delta(before, after)
    return after, ev


def run_probe_group(
    agy_bin: str,
    data_dirs: list[Path],
    cwd: str,
    model: str,
    probe_name: str,
    turn_prompts: list[str],
    settle_seconds: int,
    split_after_first: bool = False,
    second_probe_name: str | None = None,
    warmup_turns: int = 0,
) -> tuple[list[dict[str, Any]], str | None]:
    """Run 1 or more turns in a single stream-json session, measuring quota delta cleanly.

    Reads q_before BEFORE starting StreamSession (or after optional warmup_turns settle)
    to avoid transient quota reservation skew from session startup.
    """
    results: list[dict[str, Any]] = []
    # Capture baseline quota BEFORE spawning a new agy process when no warmup is used.
    pre_session_q: dict[str, Any] | None = None
    if warmup_turns == 0:
        pre_session_q, err = read_stable_quota(agy_bin)
        if err or not pre_session_q:
            raise RuntimeError(f"Pre-probe quota read failed: {err}")

    sess = StreamSession(agy_bin, model, cwd)
    last_step_idx = -1
    try:
        # Optional warmup turns (e.g. to accumulate >200K context across multiple <=192KB user messages)
        if warmup_turns > 0:
            log(f"Running {warmup_turns} warmup turn(s) for {probe_name} on {model} to build context...")
            for wi in range(warmup_turns):
                res = sess.send_turn(turn_prompts[wi])
                if res.get("status") != "SUCCESS":
                    raise RuntimeError(f"{probe_name} warmup turn {wi+1} failed: {res.get('error') or res}")
            time.sleep(settle_seconds)
            cid_w = sess.conversation_id or ""
            tp_w, last_step_idx = read_transcript_slice(data_dirs, cid_w, last_step_idx)
            log(f"  Warmup complete: max_ctx={tp_w['max_prompt_tokens']:,} tokens")
            pre_session_q, err = read_stable_quota(agy_bin)
            if err or not pre_session_q:
                raise RuntimeError(f"Post-warmup quota read failed: {err}")

        remaining_prompts = turn_prompts[warmup_turns:]
        phase1_prompts = [remaining_prompts[0]] if split_after_first else remaining_prompts
        q_before = pre_session_q
        assert q_before is not None

        log(f"Running {probe_name} on {model} ({len(phase1_prompts)} turn(s))...")
        headless_turns = []
        for p in phase1_prompts:
            res = sess.send_turn(p)
            headless_turns.append(
                {
                    "status": res.get("status"),
                    "duration_seconds": res.get("duration_seconds"),
                    "usage": res.get("usage"),
                    "error": res.get("error"),
                }
            )
            if res.get("status") != "SUCCESS":
                raise RuntimeError(f"{probe_name} turn failed: {res.get('error') or res}")

        # For single-phase probes, close session BEFORE reading settled quota so any hold is released.
        if not (split_after_first and len(remaining_prompts) > 1):
            sess.close()

        q_after, q_eval = read_after_settled(agy_bin, q_before, settle_seconds)
        cid = sess.conversation_id or ""
        tp_stats, last_step_idx = read_transcript_slice(data_dirs, cid, last_step_idx)
        p1_rec = {
            "name": probe_name,
            "model": model,
            "conversation_id": cid,
            "quota_before": q_before,
            "quota_after": q_after,
            "quota_delta": q_eval,
            "transcript": tp_stats,
            "headless_turns": headless_turns,
        }
        results.append(p1_rec)
        ratio_s = f"{q_eval['ratio_5h_to_wk']:.2f}x" if q_eval["ratio_5h_to_wk"] is not None else "N/A"
        status_s = (
            f"[CONTAMINATED: {q_eval['contamination_reason']}]"
            if q_eval["contaminated"]
            else "[CLEAN]"
        )
        log(
            f"  {probe_name}: in={tp_stats['input_tokens']:,} cache={tp_stats['cache_read_tokens']:,} "
            f"out={tp_stats['output_tokens']:,} max_ctx={tp_stats['max_prompt_tokens']:,} | "
            f"Δwk={q_eval['delta_weekly']*100:.5f}% ratio={ratio_s} {status_s}"
        )

        # Phase 2: remaining turns on the SAME open session (cache-hit probe)
        if split_after_first and len(remaining_prompts) > 1:
            p2_name = second_probe_name or f"{probe_name}_cache"
            q_before2 = q_after
            log(f"Running {p2_name} on same session {cid[:8]} ({len(remaining_prompts) - 1} cache-hit turn(s))...")
            headless_turns2 = []
            for p in remaining_prompts[1:]:
                res = sess.send_turn(p)
                headless_turns2.append(
                    {
                        "status": res.get("status"),
                        "duration_seconds": res.get("duration_seconds"),
                        "usage": res.get("usage"),
                        "error": res.get("error"),
                    }
                )
                if res.get("status") != "SUCCESS":
                    raise RuntimeError(f"{p2_name} turn failed: {res.get('error') or res}")

            sess.close()
            q_after2, q_eval2 = read_after_settled(agy_bin, q_before2, settle_seconds)
            tp_stats2, last_step_idx = read_transcript_slice(data_dirs, cid, last_step_idx)
            p2_rec = {
                "name": p2_name,
                "model": model,
                "conversation_id": cid,
                "quota_before": q_before2,
                "quota_after": q_after2,
                "quota_delta": q_eval2,
                "transcript": tp_stats2,
                "headless_turns": headless_turns2,
            }
            results.append(p2_rec)
            ratio_s2 = f"{q_eval2['ratio_5h_to_wk']:.2f}x" if q_eval2["ratio_5h_to_wk"] is not None else "N/A"
            status_s2 = (
                f"[CONTAMINATED: {q_eval2['contamination_reason']}]"
                if q_eval2["contaminated"]
                else "[CLEAN]"
            )
            log(
                f"  {p2_name}: in={tp_stats2['input_tokens']:,} cache={tp_stats2['cache_read_tokens']:,} "
                f"out={tp_stats2['output_tokens']:,} max_ctx={tp_stats2['max_prompt_tokens']:,} | "
                f"Δwk={q_eval2['delta_weekly']*100:.5f}% ratio={ratio_s2} {status_s2}"
            )

        return results, sess.conversation_id
    finally:
        sess.close()


def solve_3x3(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting for 3x3 linear system Ax = b."""
    m = [row[:] + [rhs] for row, rhs in zip(a, b)]
    n = 3
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-18:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        div = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= div
        for r in range(n):
            if r != col:
                factor = m[r][col]
                for j in range(col, n + 1):
                    m[r][j] -= factor * m[col][j]
    return [m[i][n] for i in range(n)]


def fit_calibration(
    probes: list[dict[str, Any]],
    fixed_baseline: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Solve orthogonal probes into exact per-token rates and relative multipliers."""
    by_name: dict[str, dict[str, Any]] = {}
    for p in probes:
        # Prefer clean attempt if a probe was retried
        name = p["name"]
        if name not in by_name or (
            by_name[name]["quota_delta"]["contaminated"] and not p["quota_delta"]["contaminated"]
        ):
            by_name[name] = p

    warnings: list[str] = []
    analysis: dict[str, Any] = {"warnings": warnings, "solved": {}}

    def get_t(name: str) -> tuple[float, float, float, float, int, bool] | None:
        p = by_name.get(name)
        if not p:
            return None
        tp = p["transcript"]
        qd = p["quota_delta"]
        if qd["contaminated"]:
            warnings.append(f"Probe `{name}` was flagged contaminated ({qd['contamination_reason']}).")
        return (
            float(tp["input_tokens"]),
            float(tp["cache_read_tokens"]),
            float(tp["output_tokens"]),
            float(qd["delta_weekly"]),
            int(tp["max_prompt_tokens"]),
            bool(qd["contaminated"]),
        )

    p1 = get_t("P1_neon_in_le200k")
    p2 = get_t("P2_neon_cache_le200k")
    p3 = get_t("P3_neon_out_le200k")

    if fixed_baseline is not None and not (p1 and p2 and p3):
        r_in = float(fixed_baseline["rate_per_weighted_token"])
        w_cache = float(fixed_baseline["cache_read"])
        w_out = float(fixed_baseline["output"])
        r_cache = r_in * w_cache
        r_out = r_in * w_out
    else:
        if not (p1 and p2 and p3):
            warnings.append("Missing one of P1/P2/P3 core probes; cannot solve baseline rates.")
            return analysis

        if p1[5] or p2[5] or p3[5]:
            warnings.append(
                "Core probe(s) P1/P2/P3 were contaminated; refusing to emit importable weights."
            )
            return analysis

        for label, p in (("P1", p1), ("P2", p2), ("P3", p3)):
            if p[4] > 200_000:
                warnings.append(f"{label} exceeded 200K context ({p[4]:,}); <=200K baseline may be skewed.")

        sol = solve_3x3(
            [
                [p1[0], p1[1], p1[2]],
                [p2[0], p2[1], p2[2]],
                [p3[0], p3[1], p3[2]],
            ],
            [p1[3], p2[3], p3[3]],
        )
        if sol is None or sol[0] <= 0:
            warnings.append("3x3 system for P1/P2/P3 was singular or gave non-positive r_neon_in.")
            return analysis

        r_in, r_cache, r_out = sol
        w_cache = r_cache / r_in
        w_out = r_out / r_in

    solved: dict[str, Any] = {
        "r_neon_in": r_in,
        "r_neon_cache": r_cache,
        "r_neon_out": r_out,
        "cache_read_ratio": round(w_cache, 4),
        "output_ratio": round(w_out, 4),
        "pct_per_1m_neon_in": round(r_in * 1e6 * 100, 4),
        "pct_per_1m_neon_cache": round(r_cache * 1e6 * 100, 4),
        "pct_per_1m_neon_out": round(r_out * 1e6 * 100, 4),
    }

    def baseline_pred(inp: float, cac: float, out: float) -> float:
        return inp * r_in + cac * r_cache + out * r_out

    # P4a: >200K input multiplier
    p4a = get_t("P4a_neon_in_gt200k")
    gt200k_in_mult = None
    if p4a and not p4a[5]:
        if p4a[4] <= 200_000:
            warnings.append(f"P4a did NOT exceed 200K context (max_ctx={p4a[4]:,})!")
        else:
            pred = baseline_pred(p4a[0], p4a[1], p4a[2])
            if pred > 0:
                gt200k_in_mult = p4a[3] / pred
                solved["gt200k_in_mult"] = round(gt200k_in_mult, 4)

    # P4b: >200K cache multiplier
    p4b = get_t("P4b_neon_cache_gt200k")
    if p4b and not p4b[5]:
        if p4b[4] <= 200_000:
            warnings.append(f"P4b did NOT exceed 200K context (max_ctx={p4b[4]:,})!")
        else:
            in_m = gt200k_in_mult if gt200k_in_mult else 1.0
            rem_dw = p4b[3] - in_m * (p4b[0] * r_in + p4b[2] * r_out)
            if p4b[1] > 0 and r_cache > 0:
                solved["gt200k_cache_mult"] = round(rem_dw / (p4b[1] * r_cache), 4)

    # P5: Neon xhigh vs medium
    p5 = get_t("P5_neon_xhigh_le200k")
    if p5 and not p5[5]:
        pred = baseline_pred(p5[0], p5[1], p5[2])
        if pred > 0:
            solved["neon_xhigh_vs_base_mult"] = round(p5[3] / pred, 4)

    # P6: Carbon relative multiplier
    p6 = get_t("P6_carbon_le200k")
    if p6 and not p6[5]:
        pred = baseline_pred(p6[0], p6[1], p6[2])
        if pred > 0:
            solved["carbon_mult"] = round(p6[3] / pred, 4)

    # P7: Helium relative multiplier
    p7 = get_t("P7_helium_le200k")
    if p7 and not p7[5]:
        pred = baseline_pred(p7[0], p7[1], p7[2])
        if pred > 0:
            solved["helium_mult"] = round(p7[3] / pred, 4)

    analysis["solved"] = solved

    if not (0.001 <= w_cache <= 1.0) or not (0.5 <= w_out <= 30.0):
        warnings.append(
            f"Solved ratios look implausible (cache={w_cache:.4f}, out={w_out:.4f}); refusing to emit weights."
        )
        return analysis

    # Build ready-to-import weights payload for agy_usage.py
    rec_weights: dict[str, Any] = {
        "rate_per_weighted_token": r_in,
        "cache_read": round(w_cache, 4),
        "output": round(w_out, 4),
        "gt200k_mult": round(gt200k_in_mult, 4) if (gt200k_in_mult and gt200k_in_mult > 0) else 1.0,
        "model_mult": {
            "neon": 1.0,
        },
    }
    if "carbon_mult" in solved and solved["carbon_mult"] > 0:
        rec_weights["model_mult"]["carbon"] = solved["carbon_mult"]
    if "helium_mult" in solved and solved["helium_mult"] > 0:
        rec_weights["model_mult"]["helium"] = solved["helium_mult"]

    analysis["weights"] = rec_weights
    analysis["calibrated_at"] = au.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    return analysis


def print_summary(analysis: dict[str, Any], out_path: Path, conv_ids: list[str]) -> None:
    solved = analysis.get("solved") or {}
    defaults = au.DEFAULT_WEIGHTS
    print("\n================ CALIBRATION BENCHMARK SUMMARY ================")
    if not solved:
        print("Solver could not produce calibrated weights.")
    else:
        rows = [
            ["r_neon_in (<=200K)", f"{defaults['rate_per_weighted_token']:.3e}", f"{solved['r_neon_in']:.3e}", f"{solved['pct_per_1m_neon_in']:.4f}% / 1M tok"],
            ["cache_read ratio", f"{defaults['cache_read']}x", f"{solved['cache_read_ratio']}x", f"{solved['pct_per_1m_neon_cache']:.4f}% / 1M tok"],
            ["output ratio", f"{defaults['output']}x", f"{solved['output_ratio']}x", f"{solved['pct_per_1m_neon_out']:.4f}% / 1M tok"],
            [">200K input mult", f"{defaults['gt200k_mult']}x", f"{solved.get('gt200k_in_mult', 'N/A')}x", "vs <=200K Neon"],
            [">200K cache mult", f"{defaults['gt200k_mult']}x", f"{solved.get('gt200k_cache_mult', 'N/A')}x", "vs <=200K cache"],
            ["Neon xhigh / base", "1.0x", f"{solved.get('neon_xhigh_vs_base_mult', 'N/A')}x", "per-token effort check"],
            ["Carbon / Neon", f"{defaults['model_mult']['carbon']}x", f"{solved.get('carbon_mult', 'N/A')}x", "relative price"],
            ["Helium / Neon", f"{defaults['model_mult']['helium']}x", f"{solved.get('helium_mult', 'N/A')}x", "relative price"],
        ]
        print(au.render_table(["Parameter", "Old Guess", "Measured", "Notes"], rows, right_align={1, 2}))

    if analysis.get("warnings"):
        print("\nWarnings:")
        for w in analysis["warnings"]:
            print(f"  - {w}")

    print(f"\nFull run log saved to: {out_path}")
    if analysis.get("weights"):
        print("\nTo apply these calibrated weights locally:")
        print(f"  agy-usage --import-calibration {out_path}")
        print("To export for family members on the same plan tier:")
        print("  agy-usage --export-calibration")
    if conv_ids:
        print("\nTemporary probe conversation IDs created (clean up anytime with `agy conversations clean`):")
        for cid in conv_ids:
            print(f"  {cid}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="calibrate_bench",
        description="Run low-cost orthogonal probes to calibrate agy-usage token/model weights.",
    )
    parser.add_argument("--preflight", action="store_true", help="Verify agy auth, quota API, models, and safe time window (0 tokens spent).")
    parser.add_argument("--agy-bin", type=str, help="Explicit path to agy CLI binary.")
    parser.add_argument("--neon-model", type=str, help="Override Neon base model ID (default: auto-detected medium).")
    parser.add_argument("--neon-xhigh-model", type=str, help="Override Neon xhigh model ID.")
    parser.add_argument("--carbon-model", type=str, help="Override Carbon model ID.")
    parser.add_argument("--helium-model", type=str, help="Override Helium model ID.")
    parser.add_argument("--words-le200k", type=int, default=27_000, help="Word count per user turn (default: 27000, ~175KB, safely under agy's 192KB single-message truncation cap).")
    parser.add_argument("--gt200k-warmup-turns", type=int, default=7, help="Number of ~27K-word warmup turns to accumulate >200K context before P4a/P4b (default: 7).")
    parser.add_argument("--only-gt200k", action="store_true", help="Only run P4a/P4b (>200K long-context probes) against current saved/default <=200K Neon baseline.")
    parser.add_argument("--idle-seconds", type=int, default=60, help="Seconds for pre-run idle check (default: 60).")
    parser.add_argument("--settle-seconds", type=int, default=8, help="Seconds to wait after each probe for quota settlement (default: 8).")
    parser.add_argument("--safe-min-start", type=int, default=18, help="Safe minute window start (default: 18, avoids :00 hourly jobs).")
    parser.add_argument("--safe-min-end", type=int, default=52, help="Safe minute window end (default: 52).")
    parser.add_argument("--no-hour-guard", action="store_true", help="Disable top-of-hour minute guard.")
    parser.add_argument("--start-at", type=str, help="Wait until local time before running probes (e.g. '03:30' or '2026-12-22 03:30'). Runs preflight immediately first.")
    parser.add_argument("--skip-effort", action="store_true", help="Skip P5 (Neon xhigh vs base effort check).")
    parser.add_argument("--out-dir", type=str, default=str(SCRIPT_DIR / "calibration-runs"), help="Directory for saving raw calibration logs.")
    parser.add_argument("--apply-run", type=str, metavar="RUN_JSON", help="Re-solve and print summary from an existing saved run JSON without calling any models.")
    args = parser.parse_args(argv)

    if args.apply_run:
        run_path = Path(args.apply_run).expanduser()
        raw = json.loads(run_path.read_text(encoding="utf-8"))
        analysis = fit_calibration(raw.get("probes") or [])
        print_summary(analysis, run_path, raw.get("conversation_ids") or [])
        return 0

    start_target: datetime.datetime | None = None
    if args.start_at:
        try:
            start_target = parse_start_at(args.start_at)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    agy_bin = au.find_agy_binary(args.agy_bin)
    if not agy_bin:
        print("Error: agy CLI binary not found. Pass --agy-bin or add agy to PATH.", file=sys.stderr)
        return 1

    snap, err = read_quota_snapshot(agy_bin)
    if err or not snap:
        print(f"Preflight FAILED: could not read quota via `{agy_bin} usage --json`: {err}", file=sys.stderr)
        return 1

    models, avail = resolve_models(agy_bin, args)
    now_local = datetime.datetime.now()
    in_safe = args.safe_min_start <= now_local.minute <= args.safe_min_end

    print("=== Calibration Preflight ===")
    print(f"agy binary       : {agy_bin}")
    print(f"Local time       : {now_local.strftime('%Y-%m-%d %H:%M:%S')} (safe window :{args.safe_min_start:02d}..:{args.safe_min_end:02d} -> {'OK' if in_safe else 'WAIT'})")
    print(f"Gemini weekly    : {snap['weekly_rem']*100:.4f}% remaining (resets {snap['weekly_reset']})")
    if snap["h5_rem"] is not None:
        print(f"Gemini 5-hour    : {snap['h5_rem']*100:.4f}% remaining (resets {snap['h5_reset']})")
    print(f"Models discovered: {len(avail)}")
    for k, v in models.items():
        tag = "✓" if (not avail or v in avail) else "⚠ not in `agy models` list"
        print(f"  {k:12s} -> {v} ({tag})")

    if args.preflight:
        return 0

    hour_guard = not args.no_hour_guard
    if start_target is not None:
        rem_s = max(0, int((start_target - datetime.datetime.now()).total_seconds()))
        hrs, rem_m = divmod(rem_s // 60, 60)
        log(
            f"Preflight PASSED. Waiting until {start_target.strftime('%Y-%m-%d %H:%M:%S')} "
            f"(in {hrs}h {rem_m}m) before starting probes..."
        )
        if hour_guard and not (args.safe_min_start <= start_target.minute <= args.safe_min_end):
            log(
                f"Note: target minute :{start_target.minute:02d} is outside safe window "
                f":{args.safe_min_start:02d}..:{args.safe_min_end:02d}; hour guard will defer to :{args.safe_min_start:02d}."
            )
        wait_until(start_target)

    data_dirs = au.default_data_dirs()
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = out_dir / f"calib-{run_id}.json"

    wait_for_safe_minute(args.safe_min_start, args.safe_min_end, hour_guard)
    idle_snap = wait_for_idle(agy_bin, args.idle_seconds)

    all_probes: list[dict[str, Any]] = []
    conv_ids: list[str] = []

    with tempfile.TemporaryDirectory(prefix="agy-calib-empty-") as empty_cwd:
        def execute_with_retry(
            model: str,
            name: str,
            prompts: list[str],
            split: bool = False,
            second_name: str | None = None,
            retries: int = 1,
            warmup_turns: int = 0,
        ) -> None:
            for attempt in range(retries + 1):
                wait_for_safe_minute(args.safe_min_start, args.safe_min_end, hour_guard)
                recs, cid = run_probe_group(
                    agy_bin=agy_bin,
                    data_dirs=data_dirs,
                    cwd=empty_cwd,
                    model=model,
                    probe_name=name,
                    turn_prompts=prompts,
                    settle_seconds=args.settle_seconds,
                    split_after_first=split,
                    second_probe_name=second_name,
                    warmup_turns=warmup_turns,
                )
                if cid:
                    conv_ids.append(cid)
                all_probes.extend(recs)
                any_bad = any(r["quota_delta"]["contaminated"] for r in recs)
                if not any_bad or attempt >= retries:
                    return
                log(f"Probe {name} flagged contaminated; waiting 45s and retrying once...")
                time.sleep(45)
                wait_for_idle(agy_bin, min(30, args.idle_seconds))

        if not args.only_gt200k:
            # P1 + P2: Neon <=200K uncached input + 3x cache-hit turns
            execute_with_retry(
                model=models["neon_base"],
                name="P1_neon_in_le200k",
                prompts=[
                    generate_payload(args.words_le200k, "P1_neon_in"),
                    "Do NOT call any tools. Reply with ONLY: OK2",
                    "Do NOT call any tools. Reply with ONLY: OK3",
                    "Do NOT call any tools. Reply with ONLY: OK4",
                ],
                split=True,
                second_name="P2_neon_cache_le200k",
            )

            # P3: Neon <=200K output+thinking dominant probe
            execute_with_retry(
                model=models["neon_base"],
                name="P3_neon_out_le200k",
                prompts=[generate_output_prompt()],
            )

        # P4a + P4b: Build >200K context across multiple ~27K-word (<192KB) warmup turns,
        # then measure one fresh ~27K-word >200K input turn (P4a) + 2x >200K cache-hit turns (P4b).
        p4_prompts = [
            generate_payload(args.words_le200k, f"P4_warm_{i+1}")
            for i in range(args.gt200k_warmup_turns)
        ] + [
            generate_payload(args.words_le200k, "P4a_gt200k_in"),
            "Do NOT call any tools. Reply with ONLY: OK2",
            "Do NOT call any tools. Reply with ONLY: OK3",
        ]
        execute_with_retry(
            model=models["neon_base"],
            name="P4a_neon_in_gt200k",
            prompts=p4_prompts,
            split=True,
            second_name="P4b_neon_cache_gt200k",
            warmup_turns=args.gt200k_warmup_turns,
        )

        if not args.only_gt200k:
            # P5: Neon xhigh vs base effort check
            if not args.skip_effort and models["neon_xhigh"] != models["neon_base"]:
                execute_with_retry(
                    model=models["neon_xhigh"],
                    name="P5_neon_xhigh_le200k",
                    prompts=[generate_payload(args.words_le200k, "P5_neon_xhigh")],
                )

            # P6: Carbon relative multiplier
            execute_with_retry(
                model=models["carbon"],
                name="P6_carbon_le200k",
                prompts=[generate_payload(args.words_le200k, "P6_carbon")],
            )

            # P7: Helium relative multiplier
            execute_with_retry(
                model=models["helium"],
                name="P7_helium_le200k",
                prompts=[generate_payload(args.words_le200k, "P7_helium")],
            )

    fixed_bl = au.get_effective_weights(au.load_state()) if args.only_gt200k else None
    analysis = fit_calibration(all_probes, fixed_baseline=fixed_bl)
    run_doc = {
        "run_id": run_id,
        "started_after_idle": idle_snap,
        "models": models,
        "probes": all_probes,
        "conversation_ids": conv_ids,
        "analysis": analysis,
        # Top-level weights & calibrated_at so `agy-usage --import-calibration <file>` works directly!
        "weights": analysis.get("weights"),
        "calibrated_at": analysis.get("calibrated_at"),
    }
    out_path.write_text(json.dumps(run_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print_summary(analysis, out_path, conv_ids)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
