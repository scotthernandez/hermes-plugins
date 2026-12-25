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

### Memory Hygiene Stack

`memory-guard` composes cleanly with `dream-cycle` (`hermes-oneiros` with `archive_drop`), `membrane`, and `memory-rewind`:
- All writers acquire Hermes's `MEMORY.md.lock` (`fcntl.flock`), verify SHA-256 compare-and-swap (CAS), and write atomically (`0600`).
- `memory-guard` handles reactive token sanitization and LLM compaction on high-water / cap-error / session end; `dream-cycle` handles deterministic proposal-based trims/replaces.
- Retired or demoted entries are secret-scanned and archived **fail-closed** to Hindsight and/or a `hermes-membrane` `inbox/` folder before `MEMORY.md` is modified; `memory-rewind` keeps bare-git diff/restore history across all edits.

## Installation

**Use immutable pinned installs — never symlink `~/.hermes/plugins/<name>` into a live working checkout** (`~/projects/hermes-plugins`). Symlinks expose the running Hermes gateway directly to branch switches, rebases, and half-written edits.

### Published Plugins (`main`)

Merge changes to `main` and push to `origin`, then install or upgrade at an exact 40-character commit SHA (add `--force` when upgrading an existing install; `hermes plugins install` reloads hooks/commands live via the gateway control socket without restarting `hermes-gateway.service`):

```bash
SHA=$(git -C /path/to/hermes-plugins rev-parse HEAD)
hermes plugins install --ref "$SHA" --enable --yes-deps \
  https://github.com/scotthernandez/hermes-plugins.git#memory-guard
hermes plugins install --ref "$SHA" --enable --yes-deps \
  https://github.com/scotthernandez/hermes-plugins.git#loop-guard
hermes plugins install --ref "$SHA" --enable --yes-deps \
  https://github.com/scotthernandez/hermes-plugins.git#tool-clean-guard
hermes plugins install --ref "$SHA" --enable --yes-deps \
  https://github.com/scotthernandez/hermes-plugins.git#dynamic-request-modifier
```

### Pre-PR / Local Fork PoCs

For unmerged local plugin branches, commit cleanly and install an immutable snapshot via `file://` pinned to the exact commit SHA, then reinstall from the catalog/GitHub source once merged upstream:

```bash
SHA=$(git -C /path/to/local-repo rev-parse HEAD)
hermes plugins install --ref "$SHA" --enable --yes-deps file:///path/to/local-repo
```
