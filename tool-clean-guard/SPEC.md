---
spec_version: 1
plugin: tool-clean-guard
version: 1.0.0
kind: standalone
entrypoints:
  hooks:
    - pre_tool_call
    - post_tool_call
  middleware: []
  commands:
    - tool-clean-guard
  auxiliary_tasks: []
  tools: []
config:
  hermes_config_keys:
    - path: plugins.enabled
      required: true
      default: []
      description: Must include "tool-clean-guard" for Hermes to load the plugin.
  env_vars: []
  files:
    - path: logs/tool_clean_guard_events.jsonl
      mode: append
      scope: hermes_home
      description: Append-only JSONL log of blocks, delimiter/MOTD strips, and post-exec SyntaxErrors; read by /tool-clean-guard.
  hardcoded_defaults:
    markup_extensions:
      - .htm
      - .html
      - .j2
      - .jinja
      - .jinja2
      - .md
      - .mdx
      - .svg
      - .xml
    systemd_extensions:
      - .container
      - .service
      - .timer
    yaml_extensions:
      - .yaml
      - .yml
    validated_write_file_formats:
      - .env / .env.* / *.env
      - .json
      - .py
      - .service / .container / .timer
      - .yaml / .yml
    leaked_trailing_delimiters:
      - </content>
      - </parameter>
      - </tool_call>
      - <|im_end|>
    motd_head_lines_scanned: 15
expected_behavior:
  - id: TCG-01
    level: MUST
    summary: Block write_file and patch calls when args["path"] contains leaked XML or ChatML delimiters and log path_blocked.
    verified_by: test_tcg_01_blocks_leaked_delimiters_in_path
  - id: TCG-02
    level: MUST
    summary: Strip leading Proxmox community-scripts MOTD banners and trailing leaked delimiters from non-markup write_file content while leaving markup extensions unmodified.
    verified_by: test_tcg_02_strips_motd_and_delimiters_non_markup_only
  - id: TCG-03
    level: MUST
    summary: Validate non-empty write_file content for .py, .json, dotenv (.env/.env.*/*.env), and systemd (.service/.container/.timer) files and block on syntax errors.
    verified_by: test_tcg_03_blocks_invalid_py_json_env_and_systemd_syntax
  - id: TCG-04
    level: MUST
    summary: Strip trailing leaked delimiters from execute_code args["code"] pre-call and return action="modify".
    verified_by: test_tcg_04_strips_trailing_delimiters_on_execute_code
  - id: TCG-05
    level: MUST
    summary: Strip trailing leaked delimiters from patch args["new_string"] and args["patch"] on non-markup paths and return action="modify".
    verified_by: test_tcg_05_strips_trailing_delimiters_on_patch_fields
  - id: TCG-06
    level: SHOULD
    summary: Record an execute_code_syntax_error audit event in post_tool_call when execute_code output contains "SyntaxError:".
    verified_by: test_tcg_06_records_execute_code_syntax_error_post_tool_call
  - id: TCG-07
    level: MUST
    summary: Resolve logs/tool_clean_guard_events.jsonl dynamically via get_hermes_home() and report totals plus last 5 events via /tool-clean-guard.
    verified_by: test_tcg_07_dynamic_events_file_and_command_summary
  - id: TCG-08
    level: MUST
    summary: 'Validate non-empty .yaml/.yml write_file content via PyYAML SafeLoader (multi-document, duplicate-key rejection, local !tag acceptance, and !!python rejection) while skipping raw Helm/Go or structural Jinja templates on parse error.'
    verified_by: test_tcg_08_validates_yaml_with_homelab_safeguards
undefined_behavior:
  - id: TCG-U01
    area: Additional systemd unit types unvalidated
    behavior: Additional systemd/Quadlet unit types (.socket, .mount, .network, .volume, .pod, .target) are not syntax-checked.
    impact: low
    status: known_gap
  - id: TCG-U02
    area: No pre-exec or post-patch syntax validation
    behavior: patch new_string/patch fragments are not validated for syntax, old_string and MOTD banners are not stripped on patch, and execute_code Python is only observed post-call via stderr text.
    impact: medium
    status: by_design
  - id: TCG-U03
    area: Trailing-only stripping & markup extension bypass
    behavior: Delimiters leaked mid-file/mid-script are untouched because _LEAKED_TRAILING_DELIMITERS_RE is end-anchored ($); trailing whitespace before a delimiter is trimmed while preserving a single trailing newline if present; markup extensions skip both MOTD and delimiter stripping.
    impact: low
    status: by_design
  - id: TCG-U04
    area: Terminal and MCP filesystem writes unmanaged
    behavior: File writes via terminal shell commands (cat/tee/sed) or MCP filesystem tools are never inspected.
    impact: medium
    status: upstream_constraint
  - id: TCG-U05
    area: Empty or whitespace-only files bypass validation
    behavior: Non-emptiness guards (content.strip()) allow empty .py, .json, .yaml/.yml, and systemd unit writes even though empty JSON is invalid JSON.
    impact: low
    status: known_gap
  - id: TCG-U06
    area: Dotenv validator quoting and filename scope
    behavior: Unclosed multiline quotes at EOF pass .env validation silently; any *.env file matches dotenv rules, while valid multi-token shell assignments may fail KEY=VALUE matching.
    impact: low
    status: known_gap
  - id: TCG-U07
    area: Narrow MOTD detection signature
    behavior: Only Proxmox community-scripts ORG banners appearing within the first 15 lines are stripped; generic Linux/SSH MOTD banners are unmanaged.
    impact: low
    status: known_gap
  - id: TCG-U08
    area: Partial args dict modification contract
    behavior: 'Pre-tool hooks return only modified keys ({"args": {"content": ...}}), assuming Hermes merges partial args instead of replacing the entire args object.'
    impact: medium
    status: upstream_constraint
  - id: TCG-U09
    area: Warning log volume, log growth & CLI args
    behavior: Every event (including benign strips) logs at WARNING; audit JSONL is never rotated; /tool-clean-guard ignores any subcommands or flags.
    impact: low
    status: known_gap
  - id: TCG-U10
    area: Templated YAML & optional PyYAML degradation
    behavior: 'YAML files detected as Helm/Go templates or raw structural Jinja templates bypass YAML validation after parse failure; if PyYAML is not installed in the runtime, YAML validation degrades to a no-op.'
    impact: low
    status: by_design
---

# `tool-clean-guard` Specification

## Overview

`tool-clean-guard` registers `pre_tool_call` and `post_tool_call` hooks to sanitize leaked LLM XML/ChatML delimiters and Proxmox LXC MOTD banners, block malformed writes before touching disk, and log guard events per `$HERMES_HOME`.

## Configuration

- `plugins.enabled`: must include `tool-clean-guard`.
- **No plugin settings or environment variables** exist; all extensions and regexes are defined in `tool-clean-guard/__init__.py`.
- **Audit file:** `$HERMES_HOME/logs/tool_clean_guard_events.jsonl` (resolved dynamically via `get_hermes_home()`).

## Expected Behavior

- **TCG-01 (Path guard):** `write_file` and `patch` MUST block (`action: "block"`) if `args["path"]` contains leaked XML/ChatML tags (`</?parameter|function|tool_call|content>`, `<|im_end|>`).
- **TCG-02 (Content sanitization):** Non-markup `write_file` payloads MUST strip leading `community-scripts ORG` LXC MOTD banners and trailing leaked delimiters while skipping markup extensions (`.html`, `.htm`, `.xml`, `.svg`, `.md`, `.mdx`, `.jinja`, `.jinja2`, `.j2`).
- **TCG-03 (Pre-write syntax validation):** Non-empty `.py`, `.json`, `.env`/`.env.*`/`*.env`, and `.service`/`.container`/`.timer` files MUST be syntax-checked pre-write and blocked on error.
- **TCG-04 (`execute_code` sanitization):** Trailing leaked delimiters MUST be stripped from `args["code"]` pre-call.
- **TCG-05 (`patch` sanitization):** Trailing leaked delimiters MUST be stripped from `new_string` and `patch` fields on non-markup paths pre-call.
- **TCG-06 (Post-exec telemetry):** `post_tool_call` SHOULD record `execute_code_syntax_error` whenever `execute_code` output contains `"SyntaxError:"`.
- **TCG-07 (Audit & CLI):** Audit writes MUST resolve `$HERMES_HOME` dynamically, and `/tool-clean-guard` MUST summarize counts by event type and show recent events.
- **TCG-08 (Pre-write YAML validation):** Non-empty `.yaml`/`.yml` files MUST be validated via PyYAML `SafeLoader` (multi-document, duplicate-key rejection, local `!tag` acceptance, `!!python` rejection) while skipping raw Helm/Go or structural Jinja templates on parse error.

## Undefined & Unmanaged Behavior

- **TCG-U01:** Additional systemd unit types (`.socket`, `.mount`, `.network`, `.volume`, `.pod`, `.target`) are not validated.
- **TCG-U02:** `patch` fragments and `execute_code` payloads do not undergo pre-call syntax validation; `patch` does not strip `old_string` or MOTD banners.
- **TCG-U03:** Mid-file/mid-script delimiters are untouched (regex is `$`-anchored); trailing whitespace before a delimiter is trimmed while preserving a single trailing newline if present; markup extensions bypass all sanitization.
- **TCG-U04:** Shell/MCP file writes (`terminal`, `mcp__filesystem__*`) are unmanaged.
- **TCG-U05:** Empty or whitespace-only files pass syntax validation unchanged (including empty `.json` and `.yaml`/`.yml`).
- **TCG-U06:** Unclosed quotes at EOF pass `.env` validation; all `*.env` filenames are treated as dotenv.
- **TCG-U07:** Only Proxmox `community-scripts ORG` MOTDs within the first 15 lines are matched.
- **TCG-U08:** Relies on Hermes merging partial `args` dicts returned by `action: "modify"`.
- **TCG-U09:** Logs all events at `WARNING`, never rotates `tool_clean_guard_events.jsonl`, and ignores `/tool-clean-guard` CLI arguments.
- **TCG-U10:** Raw Helm/Go and structural Jinja `.yaml`/`.yml` templates bypass validation after parse failure; missing `PyYAML` degrades YAML validation to a no-op.
