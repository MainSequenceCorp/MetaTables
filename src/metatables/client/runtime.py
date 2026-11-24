"""Public API-mediated runtime inspection, bootstrap and application-owned migrations."""

from metatables.client.endpoint import pin_api_endpoint


@pin_api_endpoint
def _request(endpoint: str, method: str, payload: dict | None = None, *, timeout: float | None = None) -> dict:
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.models.base import _MetaTablesBaseObjectOrm

    class RuntimeResource(_MetaTablesBaseObjectOrm):
        ENDPOINT = endpoint

    options = {} if timeout is None else {'time_out': timeout}
    response = make_request(s=RuntimeResource.build_session(), loaders=RuntimeResource.LOADERS,
                            r_type=method, url=RuntimeResource.get_object_url(),
                            payload={} if payload is None else {'json': payload}, **options)
    raise_for_response(response)
    return response.json()


def get_runtime_status() -> dict:
    """Read runtime state even before catalog initialization or DataSource selection."""
    return _request('runtime-context/', 'GET')


def initialize_runtime(*, timeout: float | None = 120) -> dict:
    """Explicitly apply system migrations under the API's current admission rules."""
    return _request('runtime-bootstrap/migrate/', 'POST', {}, timeout=timeout)


def upgrade_application(provider: str | None = None, *, revision: str = 'head', timeout: float | None = 300) -> dict:
    """Run an application-local provider using the selected environment connection."""
    from metatables.migrations.runner import run_migration

    return run_migration(provider, revision=revision, timeout=timeout)
