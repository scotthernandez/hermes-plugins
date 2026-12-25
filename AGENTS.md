# AGENTS.md — `hermes-plugins`

Directives for coding agents working in this repository.

## 1. Testing & Validation
- Run tests with `/usr/bin/python3 -m pytest -q tests` (the Hermes venv lacks `pytest` and `pyyaml`).
- Validate plugin manifests and `SPEC.md` schemas with `/usr/bin/python3 scripts/validate_plugins.py`.
- Note: keep new plugins clean of Hermes runtime imports inside core logic modules so unit tests run standalone under `/usr/bin/python3`.

## 2. Deployment Rule — Immutable Pinned Snapshots Only
- **Never** symlink `~/.hermes/plugins/<plugin>` (or any profile's `plugins/<plugin>`) into a live working git repo (`~/projects/*`). Branch switches, rebases, or partial edits must never mutate the running Hermes gateway.
- **Published plugins:** merge to `main`, push to `origin`, then install or upgrade at an exact 40-character commit SHA:
  ```bash
  hermes plugins install --ref <40-char-SHA> [--force] --enable --yes-deps \
    https://github.com/scotthernandez/hermes-plugins.git#<plugin>
  ```
- **Pre-PR / local fork PoCs:** commit cleanly and install an immutable copy via `file:///path/to/repo --ref <40-char-SHA>`, then migrate to the official catalog/GitHub source once merged upstream.
- **Live reload:** Let `hermes plugins install` reload plugins via the gateway control socket. Never manually restart `hermes-gateway.service` without explicit user approval.

## 3. Memory-Touching Plugin Contracts
- Acquire Hermes's `MEMORY.md.lock` (`fcntl.flock`, owner-only `0600`) around reads/writes and guard writes with a SHA-256 compare-and-swap (CAS) check plus atomic `0600` temp-file replacement (`fsync` + `os.replace`).
- Secret-scan and archive retired/demoted entries **fail-closed** (to Hindsight and/or a Membrane-compatible `drop_dir` inbox) **before** mutating `MEMORY.md`. Refuse the write if archiving fails or a secret is detected.
- Clean up any dropped archive note if the subsequent write or post-write verification fails.
- Avoid double-bulleting archived lines that already begin with `- ` or `* `.
