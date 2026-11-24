"""Check intentional compatibility of declared MetaTables client signatures."""

from __future__ import annotations

import ast
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASELINE = PROJECT_ROOT / "tests/contracts/client_signatures.json"
# The resource classes and their records, one module per concept (ADR 0030).
CLIENT_MODELS = [PROJECT_ROOT / "src/metatables/models" / f"{name}.py" for name in (
    "base", "payloads", "impact", "data_source", "namespace", "meta_table", "statistics", "time_index", "updates", "search")]


def _declared_public_methods(source: str) -> dict[str, dict[str, str | None]]:
    signatures = {}
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ClassDef):
            continue
        for method in node.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if method.name.startswith("_"):
                continue
            signatures[f"{node.name}.{method.name}"] = {
                "parameters": ast.unparse(method.args),
                "returns": ast.unparse(method.returns) if method.returns else None,
            }
    return signatures


def test_declared_http_model_method_signatures_match_public_contract():
    baseline = json.loads(BASELINE.read_text())["methods"]
    current = {name: signature for path in CLIENT_MODELS for name, signature in _declared_public_methods(path.read_text()).items()}
    missing = sorted(set(baseline) - set(current))
    changed = sorted(name for name in baseline.keys() & current.keys() if baseline[name] != current[name])
    assert not missing and not changed, f"Missing methods: {missing}; changed signatures: {changed}"
