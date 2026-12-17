---
name: agy-usage
description: >-
  Inspect local Antigravity token usage, weekly quota cycle alignment, per-model
  and per-conversation breakdowns, and privacy-safe family summaries. Activate
  whenever the user asks about token consumption, weekly quota share, session
  usage ranking, or family-plan usage reporting (especially in `agy remote-control`
  where interactive TUI commands like `/context` and `/usage` are unavailable).
---

# Antigravity Usage Inspector (`agy-usage`)

Use the local `agy-usage` CLI (`agy-usage` or `~/.local/bin/agy-usage`, or `../agy_usage.py` relative to this `SKILL.md`) to inspect local token usage aligned with the active weekly quota cycle.

## Command Quick Reference

Run via `run_command`. Resolve the executable as `agy-usage` if in `PATH`, otherwise `~/.local/bin/agy-usage` (or `python3` on the `agy_usage.py` next to this skill directory):

- **Current weekly quota cycle (default)**:
  ```bash
  ~/.local/bin/agy-usage
  ```
- **Last N days** (e.g., 7 days):
  ```bash
  ~/.local/bin/agy-usage --days 7
  ```
- **Custom date range**:
  ```bash
  ~/.local/bin/agy-usage --since 2026-12-10 --until 2026-12-17
  ```
- **List or inspect historical weekly cycles**:
  ```bash
  ~/.local/bin/agy-usage --cycles
  ~/.local/bin/agy-usage --cycle 1
  ```
- **Privacy-safe family summary** (omits all conversation IDs and titles):
  ```bash
  ~/.local/bin/agy-usage --share
  ```
- **Show more or all conversations**:
  ```bash
  ~/.local/bin/agy-usage --top 30   # or --top 0 for all
  ```
- **Calibrate estimated weekly % rate**:
  ```bash
  ~/.local/bin/agy-usage --calibrate          # dry run / record baseline
  ~/.local/bin/agy-usage --calibrate --apply  # save measured rate
  ```

## Reporting Guidelines

- Always distinguish **New In** (`input_tokens`, uncached), **Cache Read** (`cache_read_tokens`), and **Out+Think** (`output_tokens`) instead of quoting only raw total tokens.
- Clearly note that `Est.Wk%` is a weighted estimate of **this machine's** Gemini weekly quota share (accounting for `>200K` long-context steps), whereas the `Gemini Weekly` remaining percentage at the top reflects the entire account / family shared pool.
- In `--share` mode, never include conversation titles, IDs, or workspace paths in the reply.
