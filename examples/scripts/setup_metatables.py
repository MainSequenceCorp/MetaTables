"""Create/migrate tutorial tables on the selected API runtime."""

import argparse
from pathlib import Path


def setup_metatables():
    from mainsequence.client.exceptions import raise_for_response
    from mainsequence.client.utils import make_request

    from metatables.endpoint import api_endpoint_scope, resolve_api_endpoint
    from metatables.models import _MetaTablesBaseObjectOrm

    class MigrationResource(_MetaTablesBaseObjectOrm):
        ENDPOINT = "application-migrations/upgrade/"

    with api_endpoint_scope():
        print(f"Preparing tutorial on MetaTables API: {resolve_api_endpoint().url}", flush=True)
        response = make_request(s=MigrationResource.build_session(), loaders=MigrationResource.LOADERS,
            r_type="POST", url=MigrationResource.get_object_url(),
            payload={"json": {"provider": "market-tutorial"}}, time_out=(5, 120))
        raise_for_response(response)
        result = response.json()
        print(f"Tutorial DataSource: {result['data_source_uid']}; revision: {result['revision']} "
              f"({'migrated' if result['migrated'] else 'already current'})", flush=True)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-client", type=Path,
                        help="Use the private connection from the running local API/Admin launcher")
    args = parser.parse_args()
    if args.development_client:
        from api.app.development_client import configure_development_client

        configure_development_client(args.development_client)
    setup_metatables()


if __name__ == "__main__":
    main()
