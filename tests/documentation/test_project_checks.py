"""Maintained docs, supported capabilities, and import ownership are release gates."""
import ast
from pathlib import Path

from scripts.build_reference import check as check_reference
from scripts.check_boundaries import RETIRED_TERMS
from scripts.check_boundaries import check as check_boundaries
from scripts.check_client_api_coverage import check as check_capabilities
from scripts.check_docs import check as check_docs


def test_documentation_links_and_python_snippets():
    assert check_docs() == []


def test_generated_reference_matches_current_application():
    assert check_reference() == []


def test_equal_literals_share_one_member_order():
    # Literal equality ignores order and typing caches unions, so `Literal[...] | None`
    # reuses whichever order the process built first and the OpenAPI enum would
    # depend on import order.
    orders = {}
    for path in sorted((Path(__file__).resolve().parents[2] / 'src/metatables').rglob('*.py')):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Subscript) and getattr(node.value, 'id', None) == 'Literal':
                members = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                if all(isinstance(member, ast.Constant) for member in members):
                    values = tuple(member.value for member in members)
                    orders.setdefault(frozenset(values), {}).setdefault(values, f'{path}:{node.lineno}')
    assert [sites for sites in orders.values() if len(sites) > 1] == []


def test_dependency_ownership():
    assert check_boundaries() == []


def test_database_backend_boundary_rejects_driver_and_adapter_imports(tmp_path):
    for directory in ('src/metatables/api/app/routes', 'src/metatables/api/backend/operations'):
        source = tmp_path / directory
        source.mkdir(parents=True, exist_ok=True)
        for code in ('import pymysql', 'import psycopg2', 'import pyodbc', 'import sqlite3',
                     'from metatables.api.backend.backends.adapters.postgresql_sql import execute_postgresql_sql'):
            (source / 'coupled.py').write_text(code + '\n')
            assert any('behind DatabaseBackend' in item for item in check_boundaries(tmp_path))
        (source / 'coupled.py').write_text('from metatables.api.backend.backends.registry import backend_for\n')
    assert check_boundaries(tmp_path) == []


def test_supported_capabilities_match_routes_methods_and_behavior_evidence():
    assert check_capabilities() == []


def test_boundary_guard_rejects_platform_transport_and_client_execution(tmp_path):
    source = tmp_path / 'src/metatables/api/app'
    source.mkdir(parents=True)
    (source / 'coupled.py').write_text(
        'import httpx\nfrom metatables.updaters import TimeIndexTableUpdater\n'
        'from mainsequence.private_storage import connect\n'
    )
    errors = check_boundaries(tmp_path)
    assert any('platform HTTP/authentication' in error for error in errors)
    assert any('client execution' in error for error in errors)
    assert any('ownership review' in error for error in errors)


def test_boundary_guard_lets_the_api_import_only_the_shared_client_packages(tmp_path):
    """ADR 0030: `contracts` and `local` as packages, and the Analyst's tools module alone."""
    source = tmp_path / 'src/metatables/api/app'
    source.mkdir(parents=True)
    (source / 'shared.py').write_text(
        'from metatables.contracts.transfer import DEFAULT_LIMITS\nfrom metatables.local import files\n'
        'from metatables.analyst.analysis import TOOLS\n'
    )
    assert check_boundaries(tmp_path) == []
    (source / 'coupled.py').write_text(
        'from metatables.client.endpoint import get_api_url\nfrom metatables.analyst.local import local_api\n'
        'from metatables.models.meta_table import MetaTable\n'
    )
    assert [error.split(': ', 1)[1] for error in check_boundaries(tmp_path)] == [
        f'API must not import client execution: {module}'
        for module in ('metatables.client.endpoint', 'metatables.analyst.local', 'metatables.models.meta_table')]


def test_boundary_guard_rejects_a_module_at_the_package_root(tmp_path):
    """ADR 0030: `src/metatables/` holds packages, so the root cannot fill up again."""
    root = tmp_path / 'src/metatables'
    root.mkdir(parents=True)
    for name in ('__init__.py', '_build.py'):
        (root / name).write_text('')
    assert check_boundaries(tmp_path) == []
    (root / 'helpers.py').write_text('')
    assert check_boundaries(tmp_path) == [
        'src/metatables/helpers.py: a module belongs in a package, not at the package root']


def test_boundary_guard_keeps_auto_ontology_in_its_package(tmp_path):
    """ADR 0038: one package knows Auto Ontology, and only main.py imports it."""
    api = tmp_path / 'src/metatables/api'
    (api / 'ontology').mkdir(parents=True)
    (api / 'app/routes').mkdir(parents=True)
    (api / 'ontology/client.py').write_text('import httpx\n')
    (api / 'ontology/routes.py').write_text('from metatables.api.ontology.client import OntologyClient\n')
    (api / 'app/main.py').write_text('from metatables.api import ontology\nfrom metatables.api.ontology import register\n')
    assert check_boundaries(tmp_path) == []
    (api / 'ontology/routes.py').write_text('import httpx\n')
    (api / 'app/routes/tables.py').write_text('from metatables.api.ontology.client import OntologyClient\n')
    (tmp_path / 'pyproject.toml').write_text('[project]\ndependencies = ["fastembed>=0.8"]\n')
    assert sorted(check_boundaries(tmp_path)) == [
        'pyproject.toml: MetaTables has no search of its own (ADR 0038)',
        'src/metatables/api/app/routes/tables.py:1: only main.py may import the Auto Ontology package (ADR 0038)',
        'src/metatables/api/ontology/routes.py:1: platform HTTP/authentication belongs to SDK',
    ]


def test_documentation_guard_rejects_broken_links_and_invalid_examples(tmp_path):
    (tmp_path / 'README.md').write_text('[Missing](missing.md)\n```python\ndef (\n```\n')
    errors = check_docs(tmp_path)
    assert any('missing link' in error for error in errors)
    assert any('Python block' in error for error in errors)


def test_documentation_and_boundary_guards_cover_the_analyst_skills_in_tau(tmp_path):
    names = [f'.tau/skills/{skill}/SKILL.md' for skill in ('discover-tables', 'analyze-with-sql')]
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text(f'[Missing](missing.md) and `docs/missing.md`, {RETIRED_TERMS[1]}.\n')
    errors = check_docs(tmp_path)
    for name in names:
        assert f'{name}: missing link missing.md' in errors
        assert f'{name}: missing skill reference docs/missing.md' in errors
    assert sorted(check_boundaries(tmp_path)) == sorted(f'{name}: retired project reference' for name in names)


def test_client_skills_cite_the_documentation_site_and_installed_examples(tmp_path):
    site = 'https://docs.example.test'
    (tmp_path / 'pyproject.toml').write_text(f'[project]\nname = "x"\n[project.urls]\nDocumentation = "{site}/"\n')
    (tmp_path / 'docs/client').mkdir(parents=True)
    (tmp_path / 'docs/client/guide.md').write_text('# Guide\n')
    (tmp_path / 'src/metatables/examples').mkdir(parents=True)
    (tmp_path / 'src/metatables/examples/tables.py').write_text('')
    name = 'src/metatables/_client_skills/example/SKILL.md'
    (tmp_path / name).parent.mkdir(parents=True)
    (tmp_path / name).write_text(
        f'[Guide]({site}/client/guide/) and `metatables/examples/tables.py`.\n'
        f'[Gone]({site}/client/gone/), `metatables/examples/gone.py`, `docs/client/guide.md`.\n'
    )
    assert sorted(check_docs(tmp_path)) == sorted([
        f'{name}: client skill cites repository path docs/client/guide.md',
        f'{name}: documentation link has no page /client/gone',
        f'{name}: missing installed example metatables/examples/gone.py',
    ])

def test_boundary_guard_rejects_client_database_and_registered_branch_dependency(tmp_path):
    source = tmp_path / 'src/metatables'
    source.mkdir(parents=True)
    (source / 'bypass.py').write_text(
        'import sqlite3\nfrom sqlalchemy import create_engine\n'
        'from mainsequence.code_repository_context import require_code_repository_branch_context\n'
        'engine = create_engine("sqlite:///bypass.sqlite")\n'
    )
    errors = check_boundaries(tmp_path)
    assert any('must not open databases' in error for error in errors)
    assert any('registered branch' in error for error in errors)
    assert any('authorized migration adapter' in error for error in errors)
def test_boundary_guard_rejects_replicated_ownership_policy(tmp_path):
    source = tmp_path / 'src/metatables/api/backend'
    source.mkdir(parents=True)
    (source / 'bad_scope.py').write_text(
        'def check(source, organization_uid):\n'
        '    return source.organization_uid == organization_uid\n'
    )
    assert any('platform ownership' in error for error in check_boundaries(tmp_path))


def test_boundary_guard_rejects_platform_environment_fields_and_scope_aliases(tmp_path):
    source = tmp_path / 'src/metatables/api/backend'
    source.mkdir(parents=True)
    for field in ('environment_uid', 'environment_name', 'scope_uid', 'scope_kind'):
        (source / 'bad_scope.py').write_text(f'def check(source, {field}):\n    return source.{field}\n')
        assert any('platform Environment' in error for error in check_boundaries(tmp_path))


def test_endpoint_discovery_can_read_environment_without_replicating_catalog_policy(tmp_path):
    source = tmp_path / "src/metatables/client"
    source.mkdir(parents=True)
    code = (
        "from mainsequence.code_repository_context import resolve_organization_environment_uid\n"
        "def select_release(branch):\n"
        "    environment_uid = resolve_organization_environment_uid('API discovery')\n"
        "    return branch.organization_environment_uid == environment_uid\n"
    )
    (source / "endpoint.py").write_text(code)
    assert check_boundaries(tmp_path) == []
    (source / "transport.py").write_text(code)
    assert any("platform Environment" in error for error in check_boundaries(tmp_path))
