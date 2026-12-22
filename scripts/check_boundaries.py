"""Enforce SDK integration ownership and the client/API dependency direction."""
from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
# Keep historical framework/product terms confined to this boundary rule.
RETIRED_TERMS = (
    'djan' + 'go', 'TS ' + 'Manager', 'metatables_' + 'stage1',
    'docs/python_' + 'package/', 'docs/testing/' + 'client_operation_ledger',
    'docs/operations/' + 'phase1', 'mainsequence ' + 'migrations ',
)
SDK_MODULES = frozenset({
    'mainsequence.scaffold_skills',
    'mainsequence.client', 'mainsequence.client.agent_runtime_models', 'mainsequence.client.base', 'mainsequence.client.exceptions',
    'mainsequence.client.models_helpers',
    'mainsequence.client.models_user', 'mainsequence.client.utils', 'mainsequence.client.value_sets',
    'mainsequence.cli.config', 'mainsequence.code_repository_context',
    'mainsequence.instrumentation', 'mainsequence.logconf', 'mainsequence.server.caller_assertions',
    'mainsequence.server.fastapi',
})
# The client code the API may import (ADR 0030): two packages and the Analyst's tools.
# `metatables.analyst.local` loads the client, so the API imports only the tools module.
SHARED_PACKAGES = ('metatables.contracts', 'metatables.local')
SHARED_MODULES = frozenset({'metatables.analyst.analysis'})
# `src/metatables/` holds packages; only these modules live at its root (ADR 0030).
ROOT_MODULES = frozenset({'__init__.py', '_build.py'})
# Read-only platform provenance for initialization and endpoint discovery. These exact
# identifiers are allowed only at the SDK admission/display/discovery boundary; catalog
# models, constraints and storage policy remain forbidden from owning them.
DISPLAY_PROVENANCE = {
    "src/metatables/client/endpoint.py": {"environment_uid", "organization_environment_uid", "resolve_organization_environment_uid"},
    "src/metatables/cli/local.py": {"sdk_session_environment", "vite_environment"},
    "src/metatables/contracts/sdk.py": {"is_organization_admin"},
    'src/metatables/api/app/auth/boundary.py': {'environment_uid', 'organization_environment_uid', 'is_organization_admin'},
    'src/metatables/api/app/runtime.py': {'environment_cache'},
    'src/metatables/api/app/routes/runtime_context.py': {'environment', 'environment_uid', 'hosted_environment',
                                         'verified_environment', 'OrganizationEnvironment',
                                         'organization_environment_uid', 'cached_environment', 'environment_cache'},
    'src/metatables/contracts/runtime.py': {'hosted_environment'},
}
PLATFORM_PATH = re.compile(r'/(?:orm/api|auth/jwt-token|api/v1/data[-_]sources)(?:/|$)')


def check(project: Path = PROJECT) -> list[str]:
    errors = []
    roots = [project / root for root in ('api', 'src/metatables', 'docs', 'tests', '.agents/skills',
                                         '.tau/skills/discover-tables', '.tau/skills/analyze-with-sql')]
    files = [project / 'README.md', project / 'pyproject.toml']
    files += [p for root in roots for p in root.rglob('*') if p.suffix in {'.py', '.md', '.json', '.toml'}]
    managed = project / '.agents/skills/ms_tau_sdk'  # Written by `ms-tau skills sync`, not by this repository.
    files = [p for p in files if not p.is_relative_to(managed)]
    for path in files:
        if not path.is_file(): continue
        name = path.relative_to(project).as_posix()
        source = path.read_text()
        for term in RETIRED_TERMS:
            if name == "docs/adr/api/0010-import-external-tables-and-views.md" and term == RETIRED_TERMS[0]:
                continue  # Historical source evidence, not a runtime dependency.
            if term.lower() in source.lower(): errors.append(f'{name}: retired project reference')
        if path.suffix != '.py' or not name.startswith(('src/metatables/', 'api/')): continue
        is_api = name.startswith(('src/metatables/api/', 'api/'))
        is_client = name.startswith('src/metatables/') and not name.startswith(('src/metatables/api/', 'src/metatables/examples/'))
        if name.startswith('src/metatables/examples/'):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            errors.append(f'{name}: {exc}')
            continue
        for node in ast.walk(tree):
            identifier = (
                node.attr if isinstance(node, ast.Attribute) else
                node.id if isinstance(node, ast.Name) else
                node.arg if isinstance(node, (ast.arg, ast.keyword)) else
                node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ''
            )
            display_identifier = identifier in DISPLAY_PROVENANCE.get(name, set())
            if identifier and 'organization' in identifier.lower() and not display_identifier:
                errors.append(f'{name}:{node.lineno}: platform ownership must not enter application models or policy')
            # OS configuration and Alembic execution environments are not
            # platform tenancy. Block domain fields and their former aliases.
            if identifier and not display_identifier and (
                re.search(r'(^|_)environment(_|$)', identifier)
                and identifier not in {'from_environment', '_setup_execution_environment'}
                or identifier in {'EnvironmentPolicy', 'scope_uid', 'scope_kind'}
            ):
                errors.append(f'{name}:{node.lineno}: platform Environment must not enter application models or policy')
            modules = []
            if isinstance(node, ast.Import): modules = [a.name for a in node.names]
            if isinstance(node, ast.ImportFrom) and not node.level and node.module: modules = [node.module]
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {'import_module', '__import__'} and node.args and isinstance(node.args[0], ast.Constant):
                modules = [node.args[0].value] if isinstance(node.args[0].value, str) else []
            for module in modules:
                shared_database_workflow = name.startswith(('src/metatables/api/app/routes/', 'src/metatables/api/backend/operations/'))
                if shared_database_workflow and (module.startswith('metatables.api.backend.backends.adapters') or module.split('.')[0] in {'psycopg2', 'pymysql', 'pyodbc', 'sqlite3'}):
                    errors.append(f'{name}:{node.lineno}: physical database mechanics belong behind DatabaseBackend')
                if module.startswith('mainsequence') and module not in SDK_MODULES:
                    errors.append(f'{name}:{node.lineno}: SDK import needs ownership review: {module}')
                if module.split('.')[0] == 'duckdb':
                    errors.append(f'{name}:{node.lineno}: removed database adapter is not supported')
                if is_client and module.split('.')[0] in {'sqlite3', 'psycopg2'}:
                    errors.append(f'{name}:{node.lineno}: ordinary client code must not open databases')
                if module.startswith('metatables.api.ontology') and not name.startswith('src/metatables/api/ontology/') and name != 'src/metatables/api/app/main.py':
                    errors.append(f'{name}:{node.lineno}: only main.py may import the Auto Ontology package (ADR 0038)')
                if is_api:
                    # One module calls Auto Ontology, a service that is not the platform (ADR 0038).
                    calls_auto_ontology = name == 'src/metatables/api/ontology/client.py' and module.split('.')[0] == 'httpx'
                    if (module.split('.')[0] in {'jwt', 'httpx', 'requests'} or module == 'urllib.request') and not calls_auto_ontology:
                        errors.append(f'{name}:{node.lineno}: platform HTTP/authentication belongs to SDK')
                    shared = module in SHARED_MODULES or module in SHARED_PACKAGES or module.startswith(tuple(p + '.' for p in SHARED_PACKAGES))
                    if module.startswith('metatables') and not module.startswith('metatables.api') and not shared:
                        errors.append(f'{name}:{node.lineno}: API must not import client execution: {module}')
                if module.split('.')[0] in {'api', 'examples'}:
                    errors.append(f'{name}:{node.lineno}: shipped modules must use the MetaTables namespace')
                if is_client and module.startswith('metatables.api') and name not in {'src/metatables/cli/app.py', 'src/metatables/cli/local.py', 'src/metatables/cli/project.py'}:
                    errors.append(f'{name}:{node.lineno}: client must not import API internals')
            if is_client and isinstance(node, ast.ImportFrom):
                if node.module == 'mainsequence.code_repository_context' and any(a.name == 'require_code_repository_branch_context' for a in node.names):
                    errors.append(f'{name}:{node.lineno}: MetaTables must use effective API context, not require a registered branch')
            if is_client and '/migrations/' not in name and name != 'src/metatables/cli/migrations.py':
                if isinstance(node, ast.Call) and ((isinstance(node.func, ast.Name) and node.func.id == 'create_engine') or (isinstance(node.func, ast.Attribute) and node.func.attr == 'create_engine')):
                    errors.append(f'{name}:{node.lineno}: only the authorized migration adapter may open a client database')
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and PLATFORM_PATH.search(node.value):
                errors.append(f'{name}:{node.lineno}: platform route must be owned by SDK')
    for path in sorted((project / 'src/metatables').glob('*.py')):
        if path.name not in ROOT_MODULES:
            errors.append(f'src/metatables/{path.name}: a module belongs in a package, not at the package root')
    config = project / 'pyproject.toml'
    if config.is_file():
        project_config = tomllib.loads(config.read_text()).get('project', {})
        dependencies = project_config.get('dependencies', [])
        optional = [item for values in project_config.get('optional-dependencies', {}).values() for item in values]
        if any(item.lower().startswith(('duckdb', 'pyarrow')) for item in dependencies + optional):
            errors.append('pyproject.toml: removed storage dependencies must not return')
        if any(item.lower().startswith(('fastembed', 'py-rust-stemmers')) for item in dependencies + optional):
            errors.append('pyproject.toml: MetaTables has no search of its own (ADR 0038)')
        if any('git+' in value for value in dependencies):
            errors.append('pyproject.toml: mutable VCS dependencies are not supported')
        # cryptography is API-owned local credential protection (ADR 0009),
        # while platform JWT authentication remains supplied only by the SDK.
        if any(value.lower().startswith(('pyjwt', RETIRED_TERMS[0])) for value in dependencies):
            errors.append('pyproject.toml: platform authentication dependencies belong to the SDK extra')
    return errors


if __name__ == '__main__':
    problems = check()
    print('\n'.join(problems) if problems else 'Dependency and project-reference boundaries passed.')
    raise SystemExit(bool(problems))
