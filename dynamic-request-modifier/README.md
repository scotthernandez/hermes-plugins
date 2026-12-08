# dynamic-request-modifier (v1.2.0)

`llm_request` middleware that classifies reasoning effort (`none`/`low`/`medium`/`high`), injects per-request sampling parameters and thinking budgets for local/llama-server providers, and steps down effort on clean tool-loop follow-ups. See [SPEC.md](SPEC.md) for the full requirement set (DRM-01..DRM-18).

## Per-Profile Settings Matrix

Settings live in each profile's `$HERMES_HOME/config.yaml` under `plugins.entries.dynamic-request-modifier.settings` (design §4.1). The `config_schema` in `plugin.yaml` surfaces these fields in the Hermes Desktop/TUI Plugins settings UI.

| Profile | `agent.reasoning_effort` | `temp` | `top_p` | `top_k` | `min_p` | `pres` / `freq` | `max_tokens` | `x_priority` | Notes |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- | ---: | :--- | :--- |
| `default` | `""` *(dynamic)* | `0.70` | `0.95` | `40` | `0.05` | `0.05` / `—` | `20480` | `interactive` | Coordinator; `channels.cron` sets `temp=0.20`, `cache_prompt=false`, `x_priority=background` |
| `coder` | `""` *(dynamic)* | `0.15` | `0.92` | `20` | `0.03` | `0.05` / `—` | `20480` | `interactive` | Kanban/interactive coding |
| `light-coder` | `none` *(pinned)* | `0.15` | `0.92` | `20` | `0.03` | `0.05` / `—` | `12288` | `background` *(or interactive)* | Stage 2 sets `enable_thinking: false` (`0ms` classifier skip) |
| `reviewer` | `""` *(dynamic)* | `0.15` | `0.92` | `20` | `0.03` | `0.05` / `—` | `20480` | `interactive` | Code/diff review |
| `ops` | `none` *(pinned)* | `0.15` | `0.92` | `20` | `0.03` | `0.05` / `—` | `8192` | `interactive` | Stage 2 sets `enable_thinking: false` |
| `h-a` | `none` *(pinned)* | `0.15` | `0.92` | `20` | `0.03` | `0.05` / `—` | `8192` | `interactive` | Home Assistant profile; Stage 2 sets `enable_thinking: false` |
| `researcher` | `""` *(dynamic)* | `0.35` | `0.95` | `30` | `0.05` | `0.20` / `0.10` | `20480` | `interactive` | |
| `writer` | `low` *(pinned)* | `0.70` | `0.95` | `40` | `0.05` | `0.05` / `—` | `20480` | `interactive` | Stage 2 skips classifier (`budget=384`, `wire_effort="low"`) |
| `melia` | `low` *(pinned)* | `0.70` | `0.95` | `40` | `0.05` | `0.05` / `—` | `12288` | `interactive` | Stage 2 skips classifier (`budget=384`, `wire_effort="low"`) |
| `ultra` | `high` *(pinned)* | `0.35` | `0.95` | `30` | `0.05` | `0.05` / `—` | `20480` | `interactive` | Stage 2 skips classifier (`budget=2048`, `wire_effort="high"`) |

Example profile configuration (`coder`):

```yaml
plugins:
  enabled:
    - dynamic-request-modifier
  entries:
    dynamic-request-modifier:
      allow_tool_override: false
      llm:
        allow_task_override: true
      settings:
        temperature: 0.15
        top_p: 0.92
        top_k: 20
        min_p: 0.03
        presence_penalty: 0.05
        max_tokens: 20480
        classifier_mode: heuristic    # heuristic (0ms) | embedding (~10ms via :1236) | llm (:1237)
        default_turn1_effort: medium  # used when classifier_mode: heuristic
        x_priority: background        # optional: interactive (default) | background
        channels:
          cron:
            temperature: 0.20
            top_p: 0.90
            top_k: 20
            min_p: 0.05
            cache_prompt: false
            x_priority: background
```

**Hot-reload (DRM-15):** `config.yaml` is cached by `mtime_ns` under `_STATE_LOCK`; edits apply on the **next LLM call** with zero gateway restarts. Missing/malformed settings degrade to an empty dict without raising.

## Channel Overrides

`settings.channels.<name>` blocks deep-merge over the base settings (nested keys merge recursively). The channel is resolved from the request context:

- `platform == "cron"` or a cron `session_id`/`task_id` pattern → `cron`
- otherwise the lowercased platform name
- unknown channels fall back to base settings

Stage 1 sampling/`max_tokens`/`extra_body` overrides apply on **all non-skipped local calls**, including pinned-effort profiles (pinned profiles skip the classifier, not Stage 1).

## `classifier_mode` Guidance (DRM-18)

| Mode | Latency / Cost | Mechanism & Failure Policy | Best For |
| :--- | :--- | :--- | :--- |
| **`heuristic`** | `0 ms`, `$0`, `0` network | Keeps `fast_path` (`none`) + `bg_review` (`low`), adds a short-command regex tier (single-clause `<120`-char read/status/git asks → `low`), else `default_turn1_effort`. Retains tool-loop step-down. | `coder`, `reviewer`, `researcher` (and `default` if `0ms` determinism is preferred) |
| **`embedding`** | `~5–15 ms`, `$0`, `0 MiB` VRAM | Truncates Turn-1 prompt to `800` chars, POSTs `:1236` `nomic-embed-text-v1.5`, picks nearest `triage_centroids.json` centroid (memory-cached by `mtime_ns`). **Failure policy:** unreachable/error/`>500ms` timeout → degrade immediately to `heuristic`, never block the turn. | Calibrated `low`/`medium`/`high` routing without touching GPU |
| **`llm`** *(default)* | `~140 ms` p50 (`3s` tail) | Queries `:1237` Ministral 3B (`hermes-routing`) with 12 few-shot exemplars. | Legacy / A-B comparison |

**Calibration verdict (2026-12-08):** embedding-kNN LOO agreement is 64.1% vs recorded `llm` classifications — below the flip bar. **Keep `classifier_mode: llm` as the default for unpinned profiles.** The heuristic mode has a 40.6% false-positive rate on short verb prompts (structural; 0% on long prompts). Unknown modes fall back to `llm` with a warning.

Env overrides: `DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE`, `DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT`, `DYNAMIC_REQUEST_MODIFIER_EMBEDDING_ENDPOINT` (default `http://192.168.1.105:1236/embeddings`).

Audit telemetry: `dynamic_request_modifier_audit.jsonl` records `source` ∈ {`heuristic`, `embedding_knn`, `classifier_endpoint`}; turn1 log lines carry `classifier_mode`.

## Environment Variables

- `DYNAMIC_REQUEST_MODIFIER_ENDPOINT`: OpenAI-compatible `/v1/chat/completions` URL to bypass `ctx.llm`
- `DYNAMIC_REQUEST_MODIFIER_MODEL`: Optional model name when using `DYNAMIC_REQUEST_MODIFIER_ENDPOINT`
- `DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS`: Skipped models (default `hermes-routing,hermes-fast,hermes-ops,hermes-compact,hermes-vision-low`)
- `DYNAMIC_REQUEST_MODIFIER_CLEAN_FOLLOWUP`: Clean tool-loop follow-up effort (`step_down` default / `low` / `none`)
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_REMAP`: Static effort remapping rules (`pattern:from=to`, comma-separated)
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL`: Seconds before auto-detected remapping cache entries expire (default `3600`; CLI-added entries are TTL-exempt)
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH`: Override the effort remapping cache file location

## Effort Remapping Cache CLI

```bash
# Show cached remappings with metadata (age, manual/auto, reasoning level)
python3 dynamic-request-modifier/cli.py inspect
python3 dynamic-request-modifier/cli.py inspect --json   # raw JSON output

# Clear all cache entries (auto-detected and manual)
python3 dynamic-request-modifier/cli.py reset

# Add a manual override (TTL-exempt until `reset`)
python3 dynamic-request-modifier/cli.py add qwen4 high medium
```

Cached remappings are automatically invalidated when the active model identity changes (e.g. after a model switch or `/model` command).