"""Caller SQL has no parser or declared table-scope authorization layer."""

import ast
from pathlib import Path


def test_public_sql_path_contains_no_sql_analysis():
    root = Path(__file__).resolve().parents[2]
    for name in ("src/metatables/api/app/routes/table_sql.py", "src/metatables/api/backend/backends/restricted_sql.py"):
        tree = ast.parse((root / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert "sqlglot" not in (node.module or "")
                assert "sql_authorization" not in (node.module or "")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "authorize",
                    "prepare",
                    "validate_relations",
                    "paginate_sql",
                }
    assert not (root / "src/metatables/api/backend/backends/sql_authorization.py").exists()
