# agy-usage

[English](README.md) | [简体中文](README_ZH.md)

Zero-dependency (Python 3.9+ stdlib only) local token and weekly-quota-cycle usage inspector for **Google Antigravity**, supporting both `agy` CLI (including `agy remote-control`) and the Antigravity Desktop App / IDE.

Designed for individuals who want per-session / per-model visibility (especially when `/context` and `/usage` are unavailable in `remote-control`), and for **Google One Family Plan** members who share a pooled Antigravity quota while keeping conversation histories strictly local and private.

## Features

- **Automatic Weekly Cycle Alignment**: Queries `agy usage --json` for `gemini-weekly.reset_time` and slices every local step precisely by `created_at` (`reset_time - 7 days` to now), so multi-week conversations are split accurately across cycles.
- **Per-Model & Long-Context Breakdown**: Separates **New In** (uncached `input_tokens`), **Cache Read** (`cache_read_tokens`), **Out+Think** (`output_tokens`), `>200K` long-context share, and estimated weekly quota percentage (`Est.Wk%`).
- **Per-Conversation Ranking & Subagent Rollup**: Automatically rolls native subagents up into their root conversation via `conversation_summaries.db` (strictly read-only).
- **Historical Cycle Tracking**: Persists discovered `(cycle_start, reset_time)` boundaries to `~/.gemini/agy-usage-state.json` so you can revisit past cycles with `--cycles` and `--cycle <N>`.
- **Privacy-Safe Family Summary (`--share`)**: Prints only the time window, pool quota remaining, and per-model aggregates — **zero conversation IDs, titles, or content**.
- **Built-in Plan Calibration (`--calibrate`)**: Measures your actual weekly quota consumption rate against local weighted tokens for any subscription tier.
- **Cross-Surface & Cross-Platform**: Automatically scans both `~/.gemini/antigravity-cli/brain` (CLI / `remote-control`) and `~/.gemini/antigravity/brain` (Desktop App / IDE) on Linux, macOS, and Windows.

## Installation

Requires only Python 3.9+ (no `pip install`).

### macOS / Linux

```bash
git clone https://github.com/ZireaelK/agy-usage.git
cd agy-usage
chmod +x agy_usage.py

# 1. Install CLI command (ensure ~/.local/bin is in your PATH)
mkdir -p ~/.local/bin
ln -sf "$(pwd)/agy_usage.py" ~/.local/bin/agy-usage

# 2. Optional: install as an Antigravity Skill (triggers in `agy remote-control` chat)
mkdir -p ~/.gemini/config/skills
ln -sf "$(pwd)/skill" ~/.gemini/config/skills/agy-usage
```

### Windows (PowerShell)

Run directly with Python — no symlinks required:

```powershell
git clone https://github.com/ZireaelK/agy-usage.git
cd agy-usage
python .\agy_usage.py
python .\agy_usage.py --share
```

## Common Commands

```bash
# Current weekly quota cycle (default)
agy-usage

# Privacy-safe summary for family group sharing (no session IDs or titles)
agy-usage --share

# Rolling window or explicit date/time range
agy-usage --days 7
agy-usage --since "2026-12-13 11:10"
agy-usage --since 2026-12-10 --until 2026-12-17

# List recorded weekly cycles / inspect a previous cycle
agy-usage --cycles
agy-usage --cycle 1

# Show more (or all) conversations, or emit JSON
agy-usage --top 30
agy-usage --top 0
agy-usage --share --json

# Offline mode or custom `agy` binary path
agy-usage --no-quota --days 7
agy-usage --agy-bin /opt/homebrew/bin/agy

# Calibrate `Est.Wk%` for your specific subscription tier
agy-usage --calibrate           # dry run (or record baseline snapshot)
agy-usage --calibrate --apply   # save the measured rate locally

# Share or import calibrated weights across family members on the SAME tier
agy-usage --export-calibration
agy-usage --import-calibration /path/to/weights.json

# Full orthogonal benchmark (measures cache/output/>200K/Carbon/Helium ratios; ~0.1–0.2% Ultra cost)
python3 calibrate_bench.py --preflight
python3 calibrate_bench.py --start-at 03:30   # preflights immediately, then runs at 03:30 (auto-avoids :00..:17, :53..:59)
```

## Important: Plan Tiers & `Est.Wk%` Calibration

The built-in default `Est.Wk%` rate (`1.25e-9` weekly fraction per weighted Neon input-equivalent token, i.e., ~800M Neon input tokens per 100% weekly cycle) and token/model multipliers (`in=1x`, `cache=0.05x`, `out=5x`, `>200K=2x`; `Carbon=4x`, `Neon=1x` effort-invariant, `Helium=0.5x`) were empirically measured on a **high-quota Google AI Ultra** pool.

- **If you are on Google AI Pro or another tier / quota size**, the default `Est.Wk%` will **not** match your plan's absolute percentage until you calibrate it (the raw token columns `New In / Cache Read / Out+Think / Total / >200K` are always exact).
- **How to calibrate (takes ~1 minute)**:
  1. Run `agy-usage` (normal runs automatically record passive quota snapshots) or `agy-usage --calibrate` during a quiet moment when other family members are idle.
  2. Run a few turns in Antigravity.
  3. Run `agy-usage --calibrate --apply` — check that `ratio Δ5h/Δwk` is close to `4.00x` (indicating no concurrent usage from others), and your plan's exact rate is saved to `~/.gemini/agy-usage-state.json`.
- **Shared Family Plan Tip**: Even if quotas change silently over time, comparing family members by normalizing each member's `Est.Wk%` (or weighted tokens) against the pool's total `used %` remains fair and accurate as long as everyone shares the same pool.

## Notes & Limitations

- **Local transcripts only**: If a member uses multiple machines, run `agy-usage` on each machine and sum the results. Cloud-only Hosted Remote Agents do not write transcripts into local `brain/` directories.
- **Desktop App without `agy` CLI**: Automatic weekly-cycle detection calls `agy usage --json`. If a machine only has Antigravity Desktop App installed, either install the `agy` CLI (which shares login state with the App) or pass `--since "YYYY-MM-DD HH:MM"` manually.
- **Recording historical cycles**: Run `agy-usage` at least once per weekly cycle (or via a daily cron job) so each cycle boundary is persisted for future `--cycle` lookups.
