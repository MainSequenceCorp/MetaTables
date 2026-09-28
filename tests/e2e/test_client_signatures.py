"""Preserve the declared public HTTP model method interface from the SDK."""

from __future__ import annotations

import ast
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASELINE = PROJECT_ROOT / "docs/testing/client_signature_baseline.json"
CLIENT_MODELS = PROJECT_ROOT / "src/metatables/models.py"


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


def test_declared_http_model_method_signatures_match_sdk_baseline():
    baseline = json.loads(BASELINE.read_text())["methods"]
    current = _declared_public_methods(CLIENT_MODELS.read_text())
    missing = sorted(set(baseline) - set(current))
    changed = sorted(name for name in baseline.keys() & current.keys() if baseline[name] != current[name])
    assert len(baseline) == 84
    assert not missing and not changed, f"Missing methods: {missing}; changed signatures: {changed}"
