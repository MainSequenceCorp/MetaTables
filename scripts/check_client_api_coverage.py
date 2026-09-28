"""Check the owned public capability inventory against Python, CLI, and API code."""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = PROJECT_ROOT / "tests/contracts/capabilities.json"
RESOURCE_NAMES = (
    "DataSource", "MetaTable", "TimeIndexMetaTable", "TimeIndexTableUpdate",
    "TimeIndexTableUpdateDetails", "TableUpdateRun",
)
STATUSES = {"tested", "implemented", "unsupported", "internal", "sdk"}


def discover_client_methods():
    from metatables import models
    result = {}
    for name in RESOURCE_NAMES:
        cls = getattr(models, name)
        for parent in reversed(cls.__mro__):
            if parent.__module__ not in {
                "metatables.models", "mainsequence.client.base", "mainsequence.client.models_data_sources"
            }:
                continue
            for method, value in vars(parent).items():
                if not method.startswith("_") and (
                    inspect.isfunction(value) or isinstance(value, (classmethod, staticmethod))
                ):
                    result[(name, method)] = parent.__name__
    return result


def discover_cli():
    from typer.main import get_command

    from metatables.cli.app import app
    result = {}
    def visit(command, prefix="", hidden=False):
        hidden = hidden or command.hidden
        if hasattr(command, "commands"):
            for name, child in command.commands.items():
                visit(child, f"{prefix} {name}".strip(), hidden)
        else:
            result[prefix] = {"hidden": hidden}
    visit(get_command(app))
    return result


def test_exists(reference):
    file, separator, name = reference.partition("::")
    path = PROJECT_ROOT / file
    if not separator or not path.is_file():
        return False
    return name in {
        node.name for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def check() -> list[str]:
    import metatables
    from api.app.main import create_app
    from api.app.runtime import RuntimeConfig

    data = json.loads(MANIFEST.read_text())
    schema = create_app(RuntimeConfig(local_mode=False, profile="hosted")).openapi()
    routes = {(method.upper(), path) for path, operations in schema["paths"].items() for method in operations}
    actual = set(discover_client_methods())
    entries = data["python_methods"]
    recorded = {(entry["model"], entry["method"]) for entry in entries}
    errors = []
    if recorded != actual or len(recorded) != len(entries):
        errors.append(f"Python inventory changed: missing={sorted(actual-recorded)}, stale={sorted(recorded-actual)}")
    if data["exports"] != sorted(metatables.__all__):
        errors.append("Public package exports changed; review the inventory")
    cli = discover_cli()
    if {entry["command"] for entry in data["cli"]} != set(cli):
        errors.append("CLI command inventory changed")
    for entry in entries + data["cli"]:
        name = entry.get("command") or f"{entry['model']}.{entry['method']}"
        if entry.get("status") not in STATUSES or not entry.get("note"):
            errors.append(f"{name}: missing status or explanation")
        if entry["status"] == "tested" and not entry.get("tests"):
            errors.append(f"{name}: tested status needs behavior evidence")
        for reference in entry.get("tests", []):
            if not test_exists(reference):
                errors.append(f"{name}: missing test {reference}")
        for route in entry.get("routes", []):
            if (route["method"], route["path"]) not in routes:
                errors.append(f"{name}: route is not mounted: {route}")
        if "command" in entry and entry.get("hidden") != cli.get(name, {}).get("hidden"):
            errors.append(f"{name}: visibility changed")
    return errors


def main():
    errors = check()
    print(f"Capability inventory: {len(errors)} error(s)")
    for error in errors:
        print(f"- {error}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
