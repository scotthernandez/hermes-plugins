# Hermes Plugins

Custom plugins for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

## Plugins

- **`tool-clean-guard/`** — `pre_tool_call` / `post_tool_call` hygiene: strips leaked LLM XML/ChatML delimiters (`</content>`, `</parameter>`, `</tool_call>`, `<|im_end|>`) and SSH/LXC MOTD banners, validates multi-format syntax (Python AST, JSON, YAML, systemd units, `.env`) before `write_file`, and logs events to `$HERMES_HOME/logs/tool_clean_guard_events.jsonl` (`/tool-clean-guard` command).
- **`loop-guard/`** — Zero-I/O `pre_tool_call` guard that hashes `(tool_name, args)` per `session_id` in memory (no workspace scanning) and blocks on the 3rd consecutive identical call or 4th identical call in a 30-call window, logging blocks to `$HERMES_HOME/logs/loop_guard_events.jsonl` (`/loop-guard` command).
- **`memory-guard/`** — Reactive `MEMORY.md` guard: strips leaked LLM tokens and repairs mangled `?§` separators on `memory` writes (`pre_tool_call`), triggers lock-safe (`MEMORY.md.lock` + SHA-256 CAS) compaction via `ctx.llm` at high-water / cap-error / session end (`post_tool_call`, `on_session_end`), and archives demoted entries to Hindsight and/or a Membrane-compatible `drop_dir` before mutating (`fail_closed` by default; `/memory-guard` command).
- **`dynamic-request-modifier/`** — `llm_request` middleware that classifies reasoning effort (`none`/`low`/`medium`/`high`) via Hermes's auxiliary model (`auxiliary.dynamic_request_modifier`) when `reasoning_effort` is unset or `auto`, injects per-request `thinking_budget_tokens` + `chat_template_kwargs.enable_thinking` for local/llama-server providers, and steps down effort on clean tool-loop follow-ups while keeping/escalating effort after tool errors (`/triage` command). Since v1.1.0 it also persists an effort remapping cache with TTL expiration, invalidates cached remappings when the active model identity changes, and ships an `inspect`/`reset`/`add` CLI (see [SPEC.md](dynamic-request-modifier/SPEC.md)).

### Configuration (`dynamic-request-modifier`)

By default, `dynamic-request-modifier` registers an `auxiliary.dynamic_request_modifier` task (inheriting from `triage_specifier` when `plugins.entries.dynamic-request-modifier.llm.allow_task_override: true`, or configurable directly under `auxiliary.dynamic_request_modifier` in `config.yaml`) and routes through Hermes's configured auxiliary/active model via `ctx.llm`.

Optional direct-endpoint override:
- `DYNAMIC_REQUEST_MODIFIER_ENDPOINT`: OpenAI-compatible `/v1/chat/completions` URL (e.g. `http://localhost:1237/v1/chat/completions`) to bypass `ctx.llm`
- `DYNAMIC_REQUEST_MODIFIER_MODEL`: Optional model name to include when using `DYNAMIC_REQUEST_MODIFIER_ENDPOINT`
- `DYNAMIC_REQUEST_MODIFIER_CLEAN_FOLLOWUP`: Controls clean tool-loop follow-up effort (`step_down` default: `high/medium -> low`, `low -> none`; `low`: `high/medium -> low`, `low -> low`; `none`: always `none` on clean follow-ups)
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_REMAP`: Static effort remapping rules, comma-separated `pattern:from=to` entries (e.g. `qwen4:high=medium,gpt-oss:medium=low`). Patterns are case-insensitive substrings matched against the model name.
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL`: Seconds before auto-detected effort remapping cache entries expire (default `3600`). Manual entries added via the CLI are TTL-exempt.
- `DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH`: Override the effort remapping cache file location (default `$HERMES_HOME/cache/effort_remap.json`).

### Effort remapping cache CLI (v1.1.0)

The persistent effort remapping cache is managed from the repository root:

```bash
# Show cached remappings with metadata (age, manual/auto, reasoning level)
python3 dynamic-request-modifier/cli.py inspect
python3 dynamic-request-modifier/cli.py inspect --json   # raw JSON output

# Clear all cache entries (auto-detected and manual)
python3 dynamic-request-modifier/cli.py reset

# Add a manual override (TTL-exempt until `reset`)
python3 dynamic-request-modifier/cli.py add qwen4 high medium
```

Cached remappings are automatically invalidated when the active model identity changes (e.g. after a model switch or `/model` command), so stale per-model budgets are never reused across different models.

## Installation

Copy or symlink a plugin directory into `~/.hermes/plugins/` (or a profile's `plugins/` directory):

```bash
git clone https://github.com/scotthernandez/hermes-plugins.git
ln -sfn /path/to/hermes-plugins/tool-clean-guard ~/.hermes/plugins/tool-clean-guard
ln -sfn /path/to/hermes-plugins/loop-guard ~/.hermes/plugins/loop-guard
ln -sfn /path/to/hermes-plugins/memory-guard ~/.hermes/plugins/memory-guard
ln -sfn /path/to/hermes-plugins/dynamic-request-modifier ~/.hermes/plugins/dynamic-request-modifier
```
