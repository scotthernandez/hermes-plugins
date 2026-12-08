#!/usr/bin/env python3
"""Validate Hermes plugin manifests, SPEC.md schemas, and code-to-spec parity."""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "plugin-spec.schema.json"
TESTS_PATH = ROOT / "tests" / "test_plugin_specs.py"

KNOWN_HERMES_MANIFEST_FIELDS = {
    "name", "version", "description", "author", "requires_env", "provides_tools",
    "provides_hooks", "kind", "hooks", "label", "optional_env", "platforms",
    "external_dependencies", "pip_dependencies", "provides_browser_providers",
    "provides_web_providers", "manifest_version", "api_version", "requires_plugins",
    "python_dependencies", "config_schema", "license", "homepage", "tags",
    "capabilities", "emits", "listens", "hermes", "depends", "requires_hermes",
    "python_runtime", "provides_locales", "requires_auth", "oauth", "config_keys",
    "enabled",
}

REQUIRED_SPEC_HEADINGS = (
    "## Overview",
    "## Configuration",
    "## Expected Behavior",
    "## Undefined & Unmanaged Behavior",
)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate Draft 2020-12 subset natively, plus python jsonschema if available."""
    errors: list[str] = []

    if "type" in schema:
        expected_types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(value, t) for t in expected_types):
            return [f"{path}: expected type {expected_types}, got {type(value).__name__}"]

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in {schema['enum']!r}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string length < {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: {value!r} does not match pattern {schema['pattern']!r}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: expected at least {schema['minItems']} items")
        if schema.get("uniqueItems"):
            seen: list[Any] = []
            for item in value:
                if item in seen:
                    errors.append(f"{path}: duplicate item {item!r}")
                seen.append(item)
        if "items" in schema:
            for idx, item in enumerate(value):
                errors.extend(_validate_against_schema(item, schema["items"], f"{path}[{idx}]"))

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            if req not in value:
                errors.append(f"{path}: missing required key {req!r}")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value.keys()) - set(props.keys()))
            if extra:
                errors.append(f"{path}: unexpected key(s) {extra}")
        for key, sub_schema in props.items():
            if key in value:
                errors.extend(_validate_against_schema(value[key], sub_schema, f"{path}.{key}"))

    return errors


def _parse_frontmatter(spec_path: Path) -> tuple[dict[str, Any], str]:
    raw = spec_path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError(f"{spec_path}: missing opening YAML frontmatter '---'")
    parts = raw.split("\n---\n", 1)
    if len(parts) != 2:
        raise ValueError(f"{spec_path}: missing closing YAML frontmatter '---'")
    fm = yaml.safe_load(parts[0][4:])
    if not isinstance(fm, dict):
        raise ValueError(f"{spec_path}: frontmatter must be a YAML mapping")
    return fm, parts[1]


def _extract_env_vars_from_ast(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: set[str] = set()

    def _is_os_environ(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr == "environ"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "get" and _is_os_environ(fn.value):
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    found.add(node.args[0].value)
            elif (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "os"
                and fn.attr == "getenv"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found.add(node.args[0].value)
        elif isinstance(node, ast.Subscript) and _is_os_environ(node.value):
            slc = node.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                found.add(slc.value)
    return found


def _collect_test_methods(test_path: Path) -> set[str]:
    if not test_path.exists():
        return set()
    tree = ast.parse(test_path.read_text(encoding="utf-8"), filename=str(test_path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            names.add(node.name)
    return names


class _MockPluginCtx:
    def __init__(self) -> None:
        self.hooks: set[str] = set()
        self.middleware: set[str] = set()
        self.commands: set[str] = set()
        self.auxiliary_tasks: set[str] = set()
        self.tools: set[str] = set()
        self.llm = types.SimpleNamespace(complete=lambda *a, **kw: types.SimpleNamespace(text="NONE"))

    def register_hook(self, name: str, *_a: Any, **_kw: Any) -> None:
        self.hooks.add(name)

    def register_middleware(self, kind: str, *_a: Any, **_kw: Any) -> None:
        self.middleware.add(kind)

    def register_command(self, name: str, *_a: Any, **_kw: Any) -> None:
        self.commands.add(name)

    def register_auxiliary_task(self, key: str, *_a: Any, **_kw: Any) -> None:
        self.auxiliary_tasks.add(key)

    def register_tool(self, name: str, *_a: Any, **_kw: Any) -> None:
        self.tools.add(name)


def _inspect_registered_entrypoints(plugin_dir: Path) -> dict[str, set[str]]:
    init_path = plugin_dir / "__init__.py"
    with tempfile.TemporaryDirectory() as tmpdir:
        prev = sys.modules.get("hermes_constants")
        sys.modules["hermes_constants"] = types.SimpleNamespace(get_hermes_home=lambda: tmpdir)
        try:
            mod_name = f"_validate_{plugin_dir.name.replace('-', '_')}"
            spec = importlib.util.spec_from_file_location(mod_name, init_path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Could not build import spec for {init_path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            ctx = _MockPluginCtx()
            mod.register(ctx)
        finally:
            if prev is None:
                sys.modules.pop("hermes_constants", None)
            else:
                sys.modules["hermes_constants"] = prev
    return {
        "hooks": ctx.hooks,
        "middleware": ctx.middleware,
        "commands": ctx.commands,
        "auxiliary_tasks": ctx.auxiliary_tasks,
        "tools": ctx.tools,
    }


def main() -> int:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        import jsonschema  # type: ignore
    except ImportError:
        jsonschema = None

    plugin_dirs = sorted(p.parent for p in ROOT.glob("*/plugin.yaml"))
    if not plugin_dirs:
        print("ERROR: No plugins found (expected */plugin.yaml)", file=sys.stderr)
        return 1

    test_methods = _collect_test_methods(TESTS_PATH)
    errors: list[str] = []

    for plugin_dir in plugin_dirs:
        name = plugin_dir.name
        manifest_path = plugin_dir / "plugin.yaml"
        spec_path = plugin_dir / "SPEC.md"
        init_path = plugin_dir / "__init__.py"

        if not spec_path.exists():
            errors.append(f"{name}: missing {spec_path.name}")
            continue
        if not init_path.exists():
            errors.append(f"{name}: missing {init_path.name}")
            continue

        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            errors.append(f"{name}: plugin.yaml must be a mapping")
            continue

        unknown_manifest = sorted(set(manifest.keys()) - KNOWN_HERMES_MANIFEST_FIELDS)
        if unknown_manifest:
            errors.append(f"{name}: unknown Hermes manifest field(s) in plugin.yaml: {unknown_manifest}")

        try:
            fm, body = _parse_frontmatter(spec_path)
        except Exception as exc:
            errors.append(str(exc))
            continue

        schema_errs = _validate_against_schema(fm, schema)
        if jsonschema is not None:
            validator = jsonschema.Draft202012Validator(schema)
            for err in validator.iter_errors(fm):
                schema_errs.append(f"jsonschema: {list(err.path)}: {err.message}")
        for err in schema_errs:
            errors.append(f"{name}/SPEC.md: {err}")

        for heading in REQUIRED_SPEC_HEADINGS:
            if heading not in body:
                errors.append(f"{name}/SPEC.md: missing Markdown section {heading!r}")

        if schema_errs:
            continue

        # Cross-check manifest <-> SPEC.md
        if manifest.get("name") != fm["plugin"] or fm["plugin"] != name:
            errors.append(f"{name}: name mismatch dir={name!r}, manifest={manifest.get('name')!r}, spec={fm['plugin']!r}")
        if str(manifest.get("version") or "") != fm["version"]:
            errors.append(f"{name}: version mismatch manifest={manifest.get('version')!r} vs spec={fm['version']!r}")
        if manifest.get("kind", "standalone") != fm["kind"]:
            errors.append(f"{name}: kind mismatch manifest={manifest.get('kind')!r} vs spec={fm['kind']!r}")

        manifest_hooks = set(manifest.get("provides_hooks") or [])
        manifest_tools = set(manifest.get("provides_tools") or [])
        if manifest_hooks != set(fm["entrypoints"]["hooks"]):
            errors.append(f"{name}: provides_hooks {sorted(manifest_hooks)} != spec {sorted(fm['entrypoints']['hooks'])}")
        if manifest_tools != set(fm["entrypoints"]["tools"]):
            errors.append(f"{name}: provides_tools {sorted(manifest_tools)} != spec {sorted(fm['entrypoints']['tools'])}")

        manifest_envs = {
            (e["name"] if isinstance(e, dict) else str(e))
            for e in (manifest.get("requires_env") or []) + (manifest.get("optional_env") or [])
        }
        spec_envs = {item["name"] for item in fm["config"]["env_vars"]}
        if manifest_envs != spec_envs:
            errors.append(f"{name}: manifest env vars {sorted(manifest_envs)} != spec env_vars {sorted(spec_envs)}")

        # Code <-> SPEC.md AST env var parity
        ast_envs = _extract_env_vars_from_ast(init_path)
        if ast_envs != spec_envs:
            errors.append(f"{name}: AST os.environ keys {sorted(ast_envs)} != spec env_vars {sorted(spec_envs)}")

        # Runtime register() entrypoint parity
        try:
            reg = _inspect_registered_entrypoints(plugin_dir)
            for ep_kind, actual_set in reg.items():
                expected_set = set(fm["entrypoints"][ep_kind])
                if actual_set != expected_set:
                    errors.append(f"{name}: registered {ep_kind} {sorted(actual_set)} != spec {sorted(expected_set)}")
        except Exception as exc:
            errors.append(f"{name}: failed running register() parity check: {exc}")

        # Requirement ID uniqueness and verified_by test existence
        seen_ids: set[str] = set()
        for item in fm["expected_behavior"]:
            if item["id"] in seen_ids:
                errors.append(f"{name}: duplicate requirement id {item['id']!r}")
            seen_ids.add(item["id"])
            if item["verified_by"] not in test_methods:
                errors.append(f"{name}: {item['id']} verified_by {item['verified_by']!r} not found in {TESTS_PATH.name}")

        for item in fm["undefined_behavior"]:
            if item["id"] in seen_ids:
                errors.append(f"{name}: duplicate undefined_behavior id {item['id']!r}")
            seen_ids.add(item["id"])

    if errors:
        print("VALIDATION FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"OK: validated {len(plugin_dirs)} plugin(s): {', '.join(p.name for p in plugin_dirs)}")
    print(f"  schema={SCHEMA_PATH.relative_to(ROOT)} (jsonschema={'yes' if jsonschema else 'builtin-subset'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
