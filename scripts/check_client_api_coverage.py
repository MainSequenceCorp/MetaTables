"""Phase 1–3 exit gate for the public client-to-service operation ledger."""

from __future__ import annotations

import json
from pathlib import Path

from api.app.main import app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEDGER = PROJECT_ROOT / "docs/testing/client_operation_ledger.json"
SOURCE_INVENTORY = PROJECT_ROOT / "docs/python_package/http_operation_map.md"


def inventory_operations() -> set[tuple[str, str]]:
    result = set()
    for line in SOURCE_INVENTORY.read_text().splitlines():
        if not line.startswith("| `"):
            continue
        fields = [value.strip().strip("`") for value in line.strip("|").split("|")]
        if len(fields) == 4:
            result.add((fields[0], fields[1]))
    return result


def check() -> list[str]:
    data = json.loads(LEDGER.read_text())
    operations = data["operations"]
    expected = inventory_operations()
    recorded = {(entry["model"], entry["method"]) for entry in operations}
    gaps = []
    if expected != recorded or len(recorded) != len(operations):
        gaps.append(f"ledger mismatch: source={len(expected)}, ledger={len(recorded)}")
    routes = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }
    for entry in operations:
        name = f"{entry['model']}.{entry['method']}"
        method = entry.get("http_method")
        route = entry.get("route")
        test = entry.get("test")
        if not method or not route or not test:
            gaps.append(f"{name}: no tested route/client mapping")
            continue
        if entry["scope"] == "service" and (method, route) not in routes:
            gaps.append(f"{name}: {method} {route} is not mounted")
        test_file, _, test_name = test.partition("::")
        path = PROJECT_ROOT / test_file
        if not path.is_file() or test_name not in path.read_text():
            gaps.append(f"{name}: test {test} is missing")
    if not data["inherited_crud_reviewed"]:
        gaps.append("inherited BaseObjectOrm CRUD methods are not reviewed")
    if not data["public_method_parity_reviewed"]:
        gaps.append("all 84 declared HTTP model methods are not behavior-verified")
    return gaps


def main() -> int:
    gaps = check()
    print(f"Client-to-service gate: {len(gaps)} gap(s) across {len(inventory_operations())} explicit call sites")
    for gap in gaps[:12]:
        print("-", gap)
    if len(gaps) > 12:
        print(f"- ... and {len(gaps) - 12} more")
    return 1 if gaps else 0


if __name__ == "__main__":
    raise SystemExit(main())
