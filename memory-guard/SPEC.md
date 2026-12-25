---
spec_version: 1
plugin: memory-guard
version: 0.1.0
kind: standalone
entrypoints:
  hooks:
    - pre_tool_call
    - post_tool_call
    - on_session_end
  middleware: []
  commands:
    - memory-guard
  auxiliary_tasks: []
  tools: []
config:
  hermes_config_keys:
    - path: plugins.enabled
      required: true
      default: []
      description: Must include "memory-guard" for Hermes to load the plugin.
    - path: plugins.entries.memory-guard.settings
      required: false
      default: {}
      description: Per-profile overrides matching plugin.yaml config_schema.
    - path: memory.memory_char_limit
      required: false
      default: 2200
      description: Character limit used to compute high_water_pct and target_pct thresholds.
  env_vars:
    - name: MEMORY_GUARD_ENABLED
      required: false
      read_at: runtime
      default: true
      description: Enable or disable background reactive MEMORY.md compaction.
    - name: MEMORY_GUARD_HIGH_WATER_PCT
      required: false
      read_at: runtime
      default: 85
      description: Percentage of memory_char_limit that triggers compaction.
    - name: MEMORY_GUARD_TARGET_PCT
      required: false
      read_at: runtime
      default: 68
      description: Target percentage of memory_char_limit after compaction.
    - name: MEMORY_GUARD_COOLDOWN_SECONDS
      required: false
      read_at: runtime
      default: 300
      description: Minimum seconds between automatic compaction runs per profile.
    - name: MEMORY_GUARD_ARCHIVE_MODE
      required: false
      read_at: runtime
      default: hindsight
      allowed_values:
        - hindsight
        - drop_dir
        - both
        - none
      description: Archive destination for demoted entries before MEMORY.md is rewritten.
    - name: MEMORY_GUARD_ARCHIVE_DROP_DIR
      required: false
      read_at: runtime
      default: ""
      description: Absolute path to a Membrane-compatible inbox folder for drop_dir/both archive modes.
    - name: MEMORY_GUARD_FAIL_CLOSED
      required: false
      read_at: runtime
      default: true
      description: Refuse MEMORY.md mutation if archiving demoted entries fails.
    - name: MEMORY_GUARD_DRY_RUN
      required: false
      read_at: runtime
      default: false
      description: Plan compaction without archiving or rewriting MEMORY.md.
  files:
    - path: memories/MEMORY.md
      mode: read_write
      scope: hermes_home
      description: Active profile MEMORY.md checked, compacted, and atomically replaced (0600).
    - path: memories/MEMORY.md.lock
      mode: read_write
      scope: hermes_home
      description: Exclusive flock file matching Hermes MemoryStore locking protocol.
    - path: config.yaml
      mode: read
      scope: hermes_home
      description: Supplies memory.memory_char_limit and plugins.entries.memory-guard.settings.
    - path: hindsight/config.json
      mode: read
      scope: hermes_home
      description: Supplies Hindsight api_url and bank_id for hindsight/both archive modes.
    - path: logs/memory_guard_events.jsonl
      mode: append
      scope: hermes_home
      description: Append-only JSONL log of sanitization and compaction events; read by /memory-guard.
  hardcoded_defaults:
    default_char_limit: 2200
    high_water_pct: 85
    target_pct: 68
    cooldown_seconds: 300
    archive_mode: hindsight
    fail_closed: true
    strip_corrupt_tokens: true
    dry_run: false
expected_behavior:
  - id: MG-01
    level: MUST
    summary: Strip leaked XML/ChatML stop tokens and repair mangled '?§' separators in memory tool content/new_text/operations while preserving old_text anchors.
    verified_by: test_mg_01_sanitizes_memory_writes_preserving_anchors
  - id: MG-02
    level: MUST
    summary: Compact MEMORY.md under MEMORY.md.lock with SHA-256 CAS abort on concurrent writes, preserve pinned entries, and write atomically with mode 0600.
    verified_by: test_mg_02_compacts_with_cas_and_preserves_pinned
  - id: MG-03
    level: MUST
    summary: Secret-scan and archive demoted entries to Hindsight and/or drop_dir before rewriting MEMORY.md, refusing mutation when fail_closed is true and archiving fails.
    verified_by: test_mg_03_archives_fail_closed_before_write
  - id: MG-04
    level: MUST
    summary: Trigger background compaction on memory cap errors while honoring cooldown_seconds for non-forced runs, and report status via /memory-guard.
    verified_by: test_mg_04_post_tool_trigger_cooldown_and_command
undefined_behavior:
  - id: MG-U01
    area: File scope
    behavior: Only compacts memories/MEMORY.md; USER.md and SOUL.md are not compacted by memory-guard.
    impact: low
    status: by_design
  - id: MG-U02
    area: Cooldown and LLM availability
    behavior: Per-profile cooldown state is in-memory (resets on gateway restart) and compaction requires ctx.llm to be available.
    impact: low
    status: by_design
---

## Overview

`memory-guard` protects Hermes's `MEMORY.md` reactively: it sanitizes leaked stop/XML tokens pre-call, monitors high-water / cap-exceeded / session-end events, compacts entries via `ctx.llm` under `MEMORY.md.lock` + SHA-256 CAS, and archives demoted entries to Hindsight and/or a Membrane-compatible `drop_dir` inbox before mutating the file.

## Configuration

Configured under `plugins.entries.memory-guard.settings` in each profile's `$HERMES_HOME/config.yaml` and overridable at runtime via `MEMORY_GUARD_*` environment variables. Reads `memory.memory_char_limit` (default `2200`) and `hindsight/config.json`.

## Expected Behavior

- **MG-01 (MUST):** Pre-call sanitization cleans `content`, `new_text`, and nested `operations` on `memory` calls without altering `old_text` anchors.
- **MG-02 (MUST):** Compaction acquires `MEMORY.md.lock`, aborts on SHA-256 CAS mismatch, retains pinned entries even if omitted by the LLM, and writes atomically (`0600`).
- **MG-03 (MUST):** Demoted entries are secret-scanned and archived before `MEMORY.md` changes; failures abort mutation when `fail_closed: true`.
- **MG-04 (MUST):** Cap-exceeded responses trigger background compaction immediately, non-forced high-water checks obey `cooldown_seconds`, and `/memory-guard` reports status/events.

## Undefined & Unmanaged Behavior

- **MG-U01 (low, by_design):** Only `memories/MEMORY.md` is managed; `USER.md` and `SOUL.md` are untouched.
- **MG-U02 (low, by_design):** Cooldown state resets on restart and compaction requires `ctx.llm`.
