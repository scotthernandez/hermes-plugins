---
spec_version: 1
plugin: dynamic-request-modifier
version: 1.2.0
kind: standalone
entrypoints:
  hooks: []
  middleware:
    - llm_request
    - llm_execution
  commands:
    - triage
  auxiliary_tasks:
    - dynamic_request_modifier
  tools: []
config:
  hermes_config_keys:
    - path: plugins.enabled
      required: true
      default: []
      description: Must include "dynamic-request-modifier" for Hermes to load the plugin.
    - path: plugins.entries.dynamic-request-modifier.llm.allow_task_override
      required: false
      default: false
      description: Set true so auxiliary.dynamic_request_modifier inherits auxiliary.triage_specifier route.
    - path: auxiliary.dynamic_request_modifier
      required: false
      default:
        inherit_from: triage_specifier
        timeout: 2
      description: Optional explicit auxiliary model config when not using inheritance or direct endpoint env override.
    - path: agent.reasoning_effort
      required: false
      default: ""
      description: Profile-pinned reasoning effort. When unset (""/null/"auto") dynamic classification runs; a pinned level takes the DRM-16 Stage 2 bypass (no classifier, no audit JSONL).
    - path: plugins.entries.dynamic-request-modifier.settings
      required: false
      default: {}
      description: >-
        Per-profile plugin settings (DRM-15/DRM-17/DRM-18). Recognized keys: temperature, top_p,
        presence_penalty, frequency_penalty, max_tokens (top-level wire params); top_k, min_p,
        repeat_penalty (extra_body); x_priority, x_queue_timeout, cache_prompt (llama-gate
        engine hints, emitted for local providers only); classifier_mode (heuristic|embedding|llm)
        and default_turn1_effort (low|medium|high) for the Turn-1 classifier (DRM-18).
        Background-review threads/prompts force x_priority="background".
  env_vars:
    - name: DYNAMIC_REQUEST_MODIFIER_ENDPOINT
      required: false
      read_at: import
      default: ""
      description: Optional OpenAI-compatible /v1/chat/completions URL to bypass PluginContext.llm.
    - name: DYNAMIC_REQUEST_MODIFIER_MODEL
      required: false
      read_at: import
      default: ""
      description: Optional model name injected into direct-endpoint JSON payloads.
    - name: DYNAMIC_REQUEST_MODIFIER_CLEAN_FOLLOWUP
      required: false
      read_at: import
      default: step_down
      allowed_values:
        - step_down
        - low
        - none
      description: Clean tool-loop follow-up effort policy when trailing tool results have no detected error.
    - name: DYNAMIC_REQUEST_MODIFIER_THINKING_WITH_TOOLS
      required: false
      read_at: import
      default: auto
      allowed_values:
        - auto
        - "true"
        - "false"
      description: Controls chat_template_kwargs.auto_disable_thinking_with_tools on local/custom providers (auto omits it; "true" sets auto_disable_thinking_with_tools=false; "false" sets true).
    - name: DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS
      required: false
      read_at: import
      default: "hermes-routing,hermes-fast,hermes-ops,hermes-compact,hermes-vision-low"
      description: Comma-separated model names (matched raw or after stripping provider prefix) bypassed completely by the middleware.
    - name: DYNAMIC_REQUEST_MODIFIER_EFFORT_REMAP
      required: false
      read_at: import
      default: ""
      description: Comma-separated model-specific effort remapping rules in format `pattern:from_level=to_level` (e.g., `qwen4:medium=low,hermes-vision:medium=low`). Applied after classification to map unsupported effort levels to valid ones for specific models. Pattern matches as substring against raw or normalized model name.
    - name: DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL
      required: false
      read_at: import
      default: "3600"
      description: TTL in seconds for effort remapping cache entries. Entries older than this are expired on load. Manual overrides (added via CLI) are exempt from TTL expiration. Default 3600 (1 hour).
    - name: DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH
      required: false
      read_at: import
      default: ""
      description: Custom path for effort remapping cache file. Default is `$HERMES_HOME/cache/effort_remap.json`. If empty, uses default path.
    - name: DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE
      required: false
      read_at: runtime
      default: ""
      allowed_values:
        - heuristic
        - embedding
        - llm
      description: Env override for the Turn-1 classifier mode (settings key `classifier_mode` wins when set). Unknown values fall back to `llm` with a warning.
    - name: DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT
      required: false
      read_at: runtime
      default: ""
      allowed_values:
        - low
        - medium
        - high
      description: Env override for the heuristic-mode default effort (settings key `default_turn1_effort` wins when set). Unknown values fall back to `medium` with a warning.
    - name: DYNAMIC_REQUEST_MODIFIER_EMBEDDING_ENDPOINT
      required: false
      read_at: runtime
      default: "http://192.168.1.105:1236/embeddings"
      description: OpenAI-compatible /embeddings URL used by classifier_mode=embedding (nomic-embed-text-v1.5, CPU). Unreachable/error/>500ms degrades to heuristic immediately.
    - name: DYNAMIC_REQUEST_MODIFIER_EMBEDDING_MODEL
      required: false
      read_at: runtime
      default: "nomic-embed-text-v1.5"
      description: Model name sent in the embedding-mode request payload.
  files:
    - path: triage_few_shot.json
      mode: read
      scope: plugin_dir
      description: JSON list of {prompt, effort} exemplars; first 12 entries are prepended to the classifier user prompt.
    - path: triage_centroids.json
      mode: read
      scope: plugin_dir
      description: Per-effort centroid embeddings for classifier_mode=embedding k-NN; memory-cached by mtime_ns and regenerated when triage_few_shot.json changes.
    - path: logs/dynamic_request_modifier_audit.jsonl
      mode: append
      scope: hermes_home
      description: Append-only JSONL audit log for Turn-1 fast_path and classifier_endpoint decisions, read by /triage.
  hardcoded_defaults:
    effort_budgets:
      none: 0
      low: 384
      medium: 1024
      high: 2048
    classifier_timeout_seconds: 1.8
    classifier_max_tokens: 5
    classifier_temperature: 0.0
    max_few_shot_exemplars: 12
    max_classifier_prompt_chars: 800
    max_turn_cache_entries: 256
    min_classifier_prompt_chars: 8
    default_skip_models:
      - hermes-routing
      - hermes-fast
      - hermes-ops
      - hermes-compact
      - hermes-vision-low
    local_extra_body_providers:
      - ""
      - custom
      - llama_cpp
      - local
      - openai_compat
    fast_none_prompts:
      - clear
      - exit
      - help
      - hey
      - hi
      - hello
      - "no"
      - ok
      - okay
      - ping
      - quit
      - status
      - thank you
      - thanks
      - whoami
      - "yes"
expected_behavior:
  - id: DRM-01
    level: MUST
    summary: Skip modification (return None) whenever the active profile config.yaml pins agent.reasoning_effort to a non-empty, non-auto value.
    verified_by: test_drm_01_skips_when_profile_pins_effort
  - id: DRM-02
    level: MUST
    summary: Honor explicit wire reasoning_effort or extra_body.reasoning_effort overrides, while treating "medium" as overridable on local/custom providers.
    verified_by: test_drm_02_honors_explicit_wire_effort_except_local_default_medium
  - id: DRM-03
    level: MUST
    summary: Classify prompts in FAST_NONE_PROMPTS or shorter than 8 chars as "none" in 0ms without invoking the classifier model.
    verified_by: test_drm_03_fast_path_trivial_and_short_prompts
  - id: DRM-04
    level: MUST
    summary: Classify non-trivial Turn-1 prompts via ctx.llm.complete (or MODIFIER_ENDPOINT) with up to 12 few-shot exemplars, falling back to "medium" on error/timeout.
    verified_by: test_drm_04_classifies_turn1_and_falls_back_to_medium_on_error
  - id: DRM-05
    level: MUST
    summary: On local/custom providers, preserve KV prefix caching by keeping chat_template_kwargs.enable_thinking=true and modulating only thinking_budget_tokens plus optional auto_disable_thinking_with_tools per DYNAMIC_REQUEST_MODIFIER_THINKING_WITH_TOOLS, while normalizing wire reasoning_effort for Qwen4-35B-A3B compatibility ("auto"/"medium"/"minimal" map via cache/env remap or to "high" for _HIGH_REASONING_LOCAL_MODELS else "low"; "medium" is never emitted to Qwen4); on non-local providers, set request["reasoning_effort"] without mutating extra_body.
    verified_by: test_drm_05_mutates_request_and_injects_local_budgets
  - id: DRM-06
    level: MUST
    summary: Cache Turn-1 effort per (session_id, turn_id) and apply CLEAN_FOLLOWUP_MODE (step_down, low, or none) on clean tool-loop follow-ups without re-querying the classifier.
    verified_by: test_drm_06_caches_turn1_and_applies_clean_followup_modes
  - id: DRM-07
    level: MUST
    summary: 'Retain base_effort (or escalate "none" to "low") when trailing tool messages match _TOOL_ERROR_RE (including non-zero JSON "exit_code"), while ignoring "exit_code": 0 and JSON "error" values of null, false, or "".'
    verified_by: test_drm_07_tool_error_preserves_or_escalates_effort_and_ignores_null_false_empty
  - id: DRM-08
    level: MUST
    summary: Resolve the audit JSONL file dynamically per get_hermes_home() and support /triage summary and /triage test <prompt>.
    verified_by: test_drm_08_dynamic_audit_log_path_and_triage_command
  - id: DRM-09
    level: MUST
    summary: Skip non-reasoning models in DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS (or MODIFIER_MODEL) and requests with incoming chat_template_kwargs.enable_thinking=false; bypass classifier/audit for bg-review threads/prompts (applying KV-safe low budget on local providers, returning None on non-local).
    verified_by: test_drm_09_skips_non_reasoning_models_explicit_nothink_and_bg_review
  - id: DRM-10
    level: MUST
    summary: Strip Hermes <memory-context>, <system-reminder>, recalled-memory [System note], and leading gateway timestamps before fast_path matching and audit logging; truncate prompts to 800 chars before classifier calls; parse classifier output with word-boundary matching; evict _TURN_EFFORT_CACHE via LRU under a lock.
    verified_by: test_drm_10_strips_wrappers_truncates_classifier_input_and_word_boundary_parse
  - id: DRM-11
    level: MUST
    summary: Detect model identity changes in LLM responses (response["model"] differs from cached model) and invalidate effort remapping cache entries for the old model to prevent stale mappings after model switches.
    verified_by: test_drm_11_model_invalidation_on_identity_change
  - id: DRM-12
    level: MUST
    summary: Apply TTL-based expiration to effort remapping cache entries (default 3600s); manual overrides added via CLI are exempt from TTL expiration; expired entries are removed on cache load with audit logging.
    verified_by: test_drm_12_ttl_expiration_with_manual_exempt
  - id: DRM-13
    level: MUST
    summary: 'Provide CLI commands for manual cache inspection and control: `hermes drm inspect` (show cache with reasoning_level), `hermes drm reset` (clear all mappings), `hermes drm add <model> <from> <to>` (force manual override exempt from TTL).'
    verified_by: test_drm_13_cli_inspect_reset_add
  - id: DRM-14
    level: MUST
    summary: 'Sanitize local wire reasoning_effort for Qwen4-35B-A3B compatibility: strip nested reasoning dicts, drop reasoning_effort when enable_thinking=false, and normalize "auto"/"medium"/"minimal" via cache/env remap or to "high" for _HIGH_REASONING_LOCAL_MODELS else "low" (never emitting "medium"), on every early-return gate and in _apply_effort.'
    verified_by: test_drm_14_sanitizes_local_wire_effort_and_nested_reasoning
  - id: DRM-15
    level: MUST
    summary: 'Profile & channel settings (design §4.1/§4.3): _load_profile_config() reads plugins.entries.dynamic-request-modifier.settings from $HERMES_HOME/config.yaml, mtime_ns-cached under _STATE_LOCK (edits apply on the next LLM call, no gateway restart); channels.<name> overrides deep-merge over base settings with the channel resolved from context platform (cron platform or cron session/task pattern -> "cron"); Stage 1 sampling/max_tokens/extra_body overrides apply on all non-skipped local calls including pinned-effort profiles; missing/malformed settings degrade to empty dict without raising.'
    verified_by: test_drm_15_profile_channel_settings
  - id: DRM-16
    level: MUST
    summary: 'Stage 2 pinned-effort bypass (design §4.2): explicit wire overrides win first; a pinned profile effort then skips the triage classifier and audit JSONL entirely — none/off sets chat_template_kwargs.enable_thinking=false and strips reasoning_effort (Qwen4 thinking-disable path); minimal/low/medium/high run the DRM-14 sanitizer then inject thinking_budget_tokens 384/384/1024/2048 with enable_thinking=true (minimal maps to 384); unknown levels degrade to sanitize-only; unpinned requests keep the unchanged wrapper-strip/classifier/LRU flow.'
    verified_by: test_drm_16_pinned_stage2_bypass
  - id: DRM-17
    level: MUST
    summary: 'Stage 1 parameter injection + llama-gate engine hints (design §4.3/§6): sampling params present in plugins.entries.dynamic-request-modifier.settings are injected — top-level temperature/top_p/presence_penalty/frequency_penalty/max_tokens for all providers, extra_body top_k/min_p/repeat_penalty for all providers; gate hints x_priority/x_queue_timeout/cache_prompt are emitted ONLY for local providers (_LOCAL_EXTRA_BODY_PROVIDERS) and never for remote/cloud providers; background-review threads/prompts force extra_body.x_priority="background" (local only, applied last so it wins over settings); absent settings keys are silently skipped; SKIP_MODELS keeps its env-overridable default.'
    verified_by: test_drm_17_stage1_injection
  - id: DRM-18
    level: MUST
    summary: 'Pluggable Turn-1 classifier (design §4.3/§4.4): classifier_mode (heuristic|embedding|llm) and default_turn1_effort come from profile settings with env overrides; heuristic keeps fast_path/bg_review tiers plus a short-command regex tier (single-clause <120-char read/status/git asks -> low) else default_turn1_effort; embedding truncates to 800 chars, POSTs the :1236 embeddings endpoint, and picks the nearest triage_centroids.json centroid (memory-cached by mtime_ns); any :1236 unreachable/error/>500ms timeout degrades immediately to heuristic without blocking the turn; llm keeps the unchanged :1237 path; audit JSONL records source in {heuristic, embedding_knn, classifier_endpoint} and turn1 log lines carry classifier_mode.'
    verified_by: test_drm_18_classifier_modes
undefined_behavior:
  - id: DRM-U01
    area: Explicit /reasoning medium on local providers
    behavior: Wire reasoning_effort="medium" on local/custom providers is indistinguishable from Hermes CustomProfile's pre-filled default and is overridden via thinking_budget_tokens.
    impact: medium
    status: by_design
  - id: DRM-U02
    area: Per-model agent.reasoning_overrides
    behavior: _profile_pinned_reasoning_effort() inspects only agent.reasoning_effort and ignores per-model agent.reasoning_overrides entries.
    impact: low
    status: known_gap
  - id: DRM-U03
    area: Direct-endpoint authentication
    behavior: POSTs to DYNAMIC_REQUEST_MODIFIER_ENDPOINT send Content-Type only with no Authorization header; authenticated endpoints must route via ctx.llm.
    impact: low
    status: by_design
  - id: DRM-U04
    area: Import-time configuration and hardcoded constants
    behavior: Env vars are read once at module import; invalid CLEAN_FOLLOWUP_MODE or THINKING_WITH_TOOLS strings silently fall back to step_down/auto; budgets, truncation limits, and FAST_NONE_PROMPTS are hardcoded.
    impact: low
    status: known_gap
  - id: DRM-U05
    area: Shared module state under multiplex/concurrency
    behavior: _PLUGIN_CTX is a module global overwritten by the last profile calling register(); _TURN_EFFORT_CACHE and _PROFILE_CONFIG_CACHE are guarded by _STATE_LOCK with 256-entry LRU eviction on _TURN_EFFORT_CACHE.
    impact: medium
    status: known_gap
  - id: DRM-U06
    area: Missing turn_id in middleware context
    behavior: When turn_id is empty, caching is disabled so every tool-loop call re-runs Turn-1 classification and never steps down.
    impact: low
    status: by_design
  - id: DRM-U07
    area: Non-messages API payload shapes
    behavior: Payloads without request["messages"] (e.g. OpenAI Responses "input" or Anthropic format) extract an empty user_prompt and return None untouched.
    impact: medium
    status: upstream_constraint
  - id: DRM-U08
    area: Non-local provider effort clamping
    behavior: Cloud/non-local providers receive request["reasoning_effort"] verbatim without translating or clamping levels like "none" or updating extra_body budgets.
    impact: low
    status: by_design
  - id: DRM-U09
    area: Classifier output parsing & error heuristic
    behavior: _parse_effort() matches whole words via \b(NONE|LOW|MEDIUM|HIGH)\b and defaults unmatched output to "medium"; _TOOL_ERROR_RE can still false-positive on code/log snippets containing tracebacks or "error" keys or miss unformatted plain-text failures.
    impact: low
    status: known_gap
  - id: DRM-U10
    area: Audit log coverage & growth
    behavior: Classifier fallbacks, bg_review turns, and Turn-2+ follow-ups log only to agent.log (excluded from audit JSONL and /triage counts); audit JSONL has no size cap or rotation.
    impact: low
    status: known_gap
---

# `dynamic-request-modifier` Specification

## Overview

`dynamic-request-modifier` intercepts outbound Hermes Agent LLM calls via `llm_request` middleware, classifies Turn-1 reasoning complexity when no static/session override or skipped model is active, and translates `none` / `low` / `medium` / `high` into provider-appropriate parameters. On local `llama-server` routes, it preserves KV prefix caching by keeping `reasoning_effort` and `chat_template_kwargs.enable_thinking=true` invariant across turns while modulating `extra_body.thinking_budget_tokens` (`0`/`384`/`1024`/`2048`) and optionally `auto_disable_thinking_with_tools`. Clean tool-loop follow-ups reuse LRU-cached Turn-1 classifications and step down reasoning budget without extra classifier calls.

**Version 1.1.0 additions:** The plugin now includes automatic effort remapping detection with model identity change invalidation, TTL-based cache expiration (default 3600s), and CLI commands for manual cache inspection and control (`hermes drm inspect`, `hermes drm reset`, `hermes drm add`). These features enable adaptive handling of unsupported reasoning effort levels (e.g., Qwen4's `medium` → `low` remapping) while providing manual override capabilities for edge cases.

## Configuration

- **Hermes profile keys:**
  - `plugins.enabled`: must contain `dynamic-request-modifier`.
  - `plugins.entries.dynamic-request-modifier.llm.allow_task_override: true`: inherits `auxiliary.triage_specifier` for the registered `dynamic_request_modifier` auxiliary task.
  - `agent.reasoning_effort`: when unset (`""`, `null`, or `"auto"`) dynamic classification runs; a pinned level takes the DRM-16 Stage 2 bypass (no classifier, no audit JSONL).
  - `plugins.entries.dynamic-request-modifier.settings` (default `{}`): per-profile Stage 1 injection settings (DRM-15/DRM-17) plus Turn-1 classifier settings (DRM-18). Recognized keys: `temperature`, `top_p`, `presence_penalty`, `frequency_penalty`, `max_tokens` (top-level wire params, all providers); `top_k`, `min_p`, `repeat_penalty` (`extra_body`, all providers); `x_priority`, `x_queue_timeout`, `cache_prompt` (llama-gate engine hints — local providers only); `classifier_mode` (`heuristic` | `embedding` | `llm`) and `default_turn1_effort` (`low` | `medium` | `high`). Background-review threads/prompts force `extra_body.x_priority = "background"`.
- **Environment variables (read at import time):**
  - `DYNAMIC_REQUEST_MODIFIER_ENDPOINT` (default `""`): direct OpenAI-compatible `/v1/chat/completions` URL bypassing `ctx.llm`.
  - `DYNAMIC_REQUEST_MODIFIER_MODEL` (default `""`): optional `model` field when using `DYNAMIC_REQUEST_MODIFIER_ENDPOINT` (also skipped if targeted directly).
  - `DYNAMIC_REQUEST_MODIFIER_CLEAN_FOLLOWUP` (default `"step_down"`): `step_down` (`high`/`medium` -> `low`, `low`/`none` -> `none`), `low` (`high`/`medium` -> `low`, `low` unchanged), or `none` (always `none` on clean tool results).
  - `DYNAMIC_REQUEST_MODIFIER_THINKING_WITH_TOOLS` (default `"auto"`): `"auto"` omits `auto_disable_thinking_with_tools`; `"true"` injects `auto_disable_thinking_with_tools: false` (enabling thinking on tool-equipped calls); `"false"` injects `auto_disable_thinking_with_tools: true`.
  - `DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS` (default `"hermes-routing,hermes-fast,hermes-ops,hermes-compact,hermes-vision-low"`): comma-separated model names bypassed by the middleware.
  - `DYNAMIC_REQUEST_MODIFIER_EFFORT_REMAP` (default `""`): comma-separated model-specific effort remapping rules in format `pattern:from_level=to_level` (e.g., `qwen4:medium=low`). Applied after classification to map unsupported effort levels to valid ones for specific models. Pattern matches as substring against raw or normalized model name.
  - `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL` (default `"3600"`): TTL in seconds for effort remapping cache entries. Entries older than this are expired on load. Manual overrides (added via CLI) are exempt from TTL expiration.
  - `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH` (default `""`): custom path for effort remapping cache file. Default is `$HERMES_HOME/cache/effort_remap.json`. If empty, uses default path.
  - `DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE` (default `""`): env override for the Turn-1 classifier mode; profile settings `classifier_mode` wins when set. `heuristic` (0ms) | `embedding` (~10ms) | `llm` (unchanged :1237 path). Unknown values fall back to `llm` with a warning.
  - `DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT` (default `""`): env override for the heuristic-mode default effort; profile settings `default_turn1_effort` wins when set. `low` | `medium` | `high`; unknown values fall back to `medium` with a warning.
  - `DYNAMIC_REQUEST_MODIFIER_EMBEDDING_ENDPOINT` (default `"http://192.168.1.105:1236/embeddings"`): OpenAI-compatible /embeddings URL for `classifier_mode=embedding` (nomic-embed-text-v1.5, CPU `-ngl 0`). Unreachable/error/>500ms timeout degrades immediately to heuristic.
  - `DYNAMIC_REQUEST_MODIFIER_EMBEDDING_MODEL` (default `"nomic-embed-text-v1.5"`): model name sent in the embedding-mode request payload.
- **Files & hardcoded defaults:** reads up to `12` exemplars from `triage_few_shot.json`; truncates classifier prompts to `800` chars (`600` head + `200` tail); writes `$HERMES_HOME/logs/dynamic_request_modifier_audit.jsonl`; maps efforts to `{none: 0, low: 384, medium: 1024, high: 2048}` tokens with a `1.8s` classifier timeout and `256`-entry LRU turn cache guarded by `_STATE_LOCK`.

## Expected Behavior

- **DRM-01 (Profile gate):** If active `config.yaml` pins `agent.reasoning_effort`, middleware MUST return `None` unmodified.
- **DRM-02 (Wire gate):** Explicit wire `reasoning_effort` or `extra_body.reasoning_effort` overrides MUST be honored; on local/custom providers, `"medium"` is treated as Hermes `CustomProfile`'s unset default and remains overridable.
- **DRM-03 (Fast path):** Trivial prompts in `FAST_NONE_PROMPTS` (ignoring trailing `!.?,`) or `< 8` characters MUST resolve to `none` in `0ms` without calling the classifier.
- **DRM-04 (Classifier + fallback):** Other Turn-1 prompts MUST query `ctx.llm.complete` (or `MODIFIER_ENDPOINT`) and fall back cleanly to `medium` on failure/timeout.
- **DRM-05 (KV-safe wire mutation):** On local/custom providers, middleware MUST keep `chat_template_kwargs.enable_thinking=true` and modulate only `extra_body.thinking_budget_tokens` and optional `auto_disable_thinking_with_tools`, while normalizing wire `reasoning_effort` for Qwen4-35B-A3B compatibility: `"auto"`/`"medium"`/`"minimal"` map via the persisted cache/env remap or to `"high"` for `_HIGH_REASONING_LOCAL_MODELS` (`hermes-brain`, `hermes-code`, `hermes-research`, `hermes-reasoner`) else `"low"` — `"medium"` is never emitted to Qwen4; non-local providers MUST receive `request["reasoning_effort"]` without `extra_body` mutation.
- **DRM-06 / DRM-07 (Tool-loop phase awareness):** Subsequent calls sharing `(session_id, turn_id)` MUST skip the classifier, apply `CLEAN_FOLLOWUP_MODE` on clean tool outputs, and hold/escalate effort on trailing tool errors (matching non-zero JSON `"exit_code"` while ignoring `"exit_code": 0` and benign `"error": null/false/""` JSON fields).
- **DRM-08 (Per-profile audit & CLI):** Audit JSONL MUST resolve `$HERMES_HOME` dynamically, and `/triage` / `/triage test <prompt>` MUST report stats and live classifications.
- **DRM-09 (Target-model, no-think & bg-review gates):** Skipped models (`SKIP_MODELS` / `MODIFIER_MODEL`) and requests with `enable_thinking: false` MUST return `None`; `bg-review` threads/prompts MUST skip classifier/audit (applying `low` budget on local providers, returning `None` on non-local).
- **DRM-10 (Wrapper stripping, bounded input & LRU cache):** Hermes `<memory-context>`, `<system-reminder>`, recalled-memory `[System note: ...]`, and leading timestamps MUST be stripped before fast-path/audit; classifier inputs MUST be bounded to `800` chars; `_parse_effort()` MUST use word-boundary matching; `_TURN_EFFORT_CACHE` MUST evict LRU entries under `_STATE_LOCK`.
- **DRM-11 (Model identity invalidation):** When `response["model"]` differs from the cached model for an effort remapping entry, the plugin MUST invalidate and purge cache entries for the old model to prevent stale mappings after model switches (e.g., Qwen4 → Swift).
- **DRM-12 (TTL expiration):** Effort remapping cache entries MUST expire after `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL` seconds (default `3600`); manual overrides added via `hermes drm add` are exempt from TTL; expired entries MUST be removed on cache load with audit logging.
- **DRM-13 (CLI control):** Plugin MUST provide CLI commands for manual cache inspection and control: `hermes drm inspect` (show all mappings with reasoning_level), `hermes drm reset` (clear all mappings), `hermes drm add <model> <from_level> <to_level>` (force manual override, exempt from TTL).
- **DRM-14 (Local wire effort sanitization):** On local/custom providers, middleware MUST sanitize wire `reasoning_effort` for Qwen4-35B-A3B compatibility on every early-return gate (pinned profile, skipped model, non-default wire/extra_body effort, `enable_thinking: false`, empty user prompt) and inside `_apply_effort`: strip nested `reasoning` dicts, drop `reasoning_effort` entirely when thinking is explicitly disabled, and normalize `"auto"`/`"medium"`/`"minimal"` via the persisted cache/env remap or to `"high"` for `_HIGH_REASONING_LOCAL_MODELS` else `"low"` — never emitting `"medium"` to Qwen4.
- **DRM-15 (Profile & channel settings):** `_load_profile_config()` MUST read `plugins.entries.dynamic-request-modifier.settings` from `$HERMES_HOME/config.yaml` and cache it by `mtime_ns` under `_STATE_LOCK` so config edits apply on the next LLM call without a gateway restart; `channels.<name>` overrides MUST deep-merge over base settings with the channel resolved from the request context (`platform == "cron"` or a cron `session_id`/`task_id` pattern → `cron`, else the lowercased platform); Stage 1 sampling/`max_tokens`/`extra_body` overrides MUST apply on all non-skipped local calls including pinned-effort profiles; missing, malformed, or wrong-typed settings MUST degrade to an empty dict without raising.
- **DRM-16 (Stage 2 pinned-effort bypass):** Gate order is strict — (1) an explicit non-default wire `reasoning_effort`/`extra_body.reasoning_effort` or `enable_thinking: false` wins and is sanitize-only; (2) skipped models are sanitize-only; (3) a pinned `agent.reasoning_effort` takes the Stage 2 bypass with NO triage classifier call and NO audit JSONL write: `none`/`off` sets `chat_template_kwargs.enable_thinking = false` and strips `reasoning_effort` (Qwen4 thinking-disable path), `minimal`/`low`/`medium`/`high` run the DRM-14 sanitizer then inject `thinking_budget_tokens` of exactly 384/384/1024/2048 with `enable_thinking: true` (`minimal`→384 per design §4.2; the repo spec lists no override), and unknown levels degrade to sanitize-only; (4) unpinned requests keep the unchanged wrapper-strip → 800-char bound → classifier → LRU step-down flow. `SKIP_MODELS` keeps its env-overridable default (not shrunk by this card).
- **DRM-17 (Stage 1 injection + llama-gate hints):** Sampling params present in `plugins.entries.dynamic-request-modifier.settings` MUST be injected — top-level `temperature`/`top_p`/`presence_penalty`/`frequency_penalty`/`max_tokens` for all providers, `extra_body` `top_k`/`min_p`/`repeat_penalty` for all providers. Gate hints `x_priority`/`x_queue_timeout`/`cache_prompt` MUST be emitted ONLY for local providers (`_LOCAL_EXTRA_BODY_PROVIDERS`) and never for remote/cloud providers (llama-gate v0.2.1 consumes them upstream; the plugin only propagates). Background-review threads/prompts MUST force `extra_body.x_priority = "background"` (local only, applied last so it wins over any settings value). Absent settings keys are silently skipped; `SKIP_MODELS` keeps its env-overridable default.
- **DRM-18 (Pluggable Turn-1 classifier):** `classifier_mode` (`heuristic` | `embedding` | `llm`) and `default_turn1_effort` MUST be read from profile settings with env overrides (`DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE` / `DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT`); unknown modes fall back to `llm` with a warning. `heuristic` MUST keep the fast_path (`none`) and bg_review (`low`) tiers, add a short-command regex tier (single-clause <120-char read/status/git asks → `low`), and otherwise use `default_turn1_effort` at 0ms. `embedding` MUST truncate the Turn-1 prompt to 800 chars, POST `DYNAMIC_REQUEST_MODIFIER_EMBEDDING_ENDPOINT` (default `http://192.168.1.105:1236/embeddings`, nomic-embed-text-v1.5), and select the nearest `triage_centroids.json` centroid (memory-cached by `mtime_ns`, refreshed when `triage_few_shot.json` changes); any unreachable/error/>500ms timeout MUST degrade immediately to `heuristic` without blocking the turn. `llm` MUST keep the unchanged `:1237` classifier path. Audit JSONL entries MUST record `source` ∈ {`heuristic`, `embedding_knn`, `classifier_endpoint`} and turn1 log lines MUST carry `classifier_mode`.

## CLI Commands

The plugin provides three CLI commands for manual cache inspection and control:

### `hermes drm inspect`

Displays the current effort remapping cache with metadata:

```bash
hermes drm inspect
{
  "qwen4": {
    "mappings": {"medium": "low"},
    "manual": false,
    "reasoning_level": "medium",
    "created_at": 1733500000.0
  }
}
```

- **mappings:** Dictionary of `{from_effort: to_effort}` remappings
- **manual:** `true` if added via CLI (exempt from TTL), `false` if auto-detected
- **reasoning_level:** The original effort level that triggered the remapping
- **created_at:** Unix timestamp when the entry was created

### `hermes drm reset`

Clears all effort remapping cache entries:

```bash
hermes drm reset
Cache reset: removed 3 entries
```

- Removes all mappings (both auto-detected and manual)
- Useful for forcing re-detection after model updates or configuration changes

### `hermes drm add <model> <from_level> <to_level>`

Manually adds a remapping override:

```bash
hermes drm add qwen4 medium low
Added manual override: qwen4 medium → low
```

- Creates a manual entry exempt from TTL expiration
- Overrides any auto-detected mappings for the same model/effort combination
- Persists across plugin restarts until `hermes drm reset` is called

**Note:** Slash command integration (`/drm inspect`, `/drm reset`, `/drm add`) is **not currently supported** by Hermes core. CLI commands are the only interface for manual cache control. Future Hermes updates may add plugin slash command support.

## Undefined & Unmanaged Behavior

- **DRM-U01:** Explicit `/reasoning medium` on local/custom providers cannot be distinguished from Hermes's auto-injected `"medium"` default and gets overridden via `thinking_budget_tokens`.
- **DRM-U02:** Per-model `agent.reasoning_overrides` are ignored by `_profile_pinned_reasoning_effort()`.
- **DRM-U03:** Direct `DYNAMIC_REQUEST_MODIFIER_ENDPOINT` requests carry no `Authorization` header.
- **DRM-U04:** Env vars are read once at import time; unknown `CLEAN_FOLLOWUP_MODE` / `THINKING_WITH_TOOLS` values silently fall back to `step_down` / `auto`; budgets, truncation limits, and `FAST_NONE_PROMPTS` are hardcoded.
- **DRM-U05:** `_PLUGIN_CTX` is a single module global across multiplexed profiles; `_TURN_EFFORT_CACHE` and `_PROFILE_CONFIG_CACHE` are guarded by `_STATE_LOCK` with 256-entry LRU eviction on `_TURN_EFFORT_CACHE`.
- **DRM-U06:** Requests missing `turn_id` bypass caching and re-classify every iteration.
- **DRM-U07:** Payloads without `messages` (e.g., Responses `input`) extract an empty user prompt and return `None`.
- **DRM-U08:** Non-local providers receive `reasoning_effort` verbatim without capability clamping or budget translation.
- **DRM-U09:** `_parse_effort()` uses word-boundary matching (`\b(NONE|LOW|MEDIUM|HIGH)\b`); `_TOOL_ERROR_RE` can still false-positive on read files containing tracebacks or `"error"` keys, or miss unformatted plain-text failure messages.
- **DRM-U10:** Fallback events, `bg_review` turns, and Turn-2+ follow-ups are written only to `agent.log`, and the audit JSONL file is unrotated.
