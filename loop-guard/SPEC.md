---
spec_version: 1
plugin: loop-guard
version: 1.0.0
kind: standalone
entrypoints:
  hooks:
    - pre_tool_call
  middleware: []
  commands:
    - loop-guard
  auxiliary_tasks: []
  tools: []
config:
  hermes_config_keys:
    - path: plugins.enabled
      required: true
      default: []
      description: Must include "loop-guard" for Hermes to load the plugin.
  env_vars: []
  files:
    - path: logs/loop_guard_events.jsonl
      mode: append
      scope: hermes_home
      description: Append-only JSONL log of blocked repeat calls; read by /loop-guard.
  hardcoded_defaults:
    max_sessions: 200
    window_size: 30
    consecutive_limit: 2
    window_limit: 3
expected_behavior:
  - id: LG-01
    level: MUST
    summary: Allow up to 2 consecutive identical (tool_name, args) calls per session and block the 3rd+ consecutive call with action="block".
    verified_by: test_lg_01_blocks_consecutive_repeats
  - id: LG-02
    level: MUST
    summary: Block the 4th+ identical (tool_name, args) call within the last 30 calls per session while isolating separate session IDs.
    verified_by: test_lg_02_blocks_window_repeats_and_isolates_sessions
  - id: LG-03
    level: MUST
    summary: Append blocked repeat events to logs/loop_guard_events.jsonl under get_hermes_home() and summarize totals plus last 5 blocks via /loop-guard.
    verified_by: test_lg_03_logs_events_and_summarizes_command
undefined_behavior:
  - id: LG-U01
    area: In-memory per-session state
    behavior: Per-session call history is stored solely in memory; it clears on gateway restart and LRU-evicts the oldest session past 200 concurrent sessions.
    impact: low
    status: by_design
---

## Overview

`loop-guard` is a zero-I/O `pre_tool_call` plugin that fingerprints `(tool_name, args)` per `session_id` using SHA-256 and blocks runaway identical tool-call loops without scanning the workspace.

## Configuration

Enable `"loop-guard"` in `plugins.enabled` (no environment variables or extra YAML keys). Blocked calls are appended to `$HERMES_HOME/logs/loop_guard_events.jsonl`.

## Expected Behavior

- **LG-01 (MUST):** Permits 2 consecutive identical calls per session and blocks attempt #3+.
- **LG-02 (MUST):** Permits 3 identical calls in the trailing 30-call window per session and blocks attempt #4+, keeping sessions isolated.
- **LG-03 (MUST):** Appends JSONL block metrics to `logs/loop_guard_events.jsonl` and reports counts + last 5 blocks in `/loop-guard`.

## Undefined & Unmanaged Behavior

- **LG-U01 (low, by_design):** History is in-memory only (resets on restart; LRU cap of 200 sessions).
