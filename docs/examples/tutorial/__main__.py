"""Run one explicit tutorial step from the repository root."""

import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["preview", "connect", "seed", "update", "read"])
    parser.add_argument("--symbol", choices=["SPY", "QQQ", "IWM"], default="SPY")
    parser.add_argument(
        "--root", choices=["returns", "volatility", "average", "together"], default="returns",
        help=(
            "Producer to invoke for update/preparation, and published output to read. "
            "together runs volatility and average as one invocation"
        ),
    )
    parser.add_argument(
        "--node-job", metavar="NAME",
        help=(
            "Run every updater of the update in its own run of the Job with this name, "
            "independent ones at the same time. Needs a hosted runtime and a deployed node Job"
        ),
    )
    parser.add_argument("--development-client", type=Path, help="Private connection file from the running API/Admin launcher")
    parser.add_argument("--prepare-data", action="store_true", help="Seed instruments and run sample producers after migrations (example debugger launches)")
    args = parser.parse_args()
    print(f"MetaTables example: {args.step} ({args.symbol})", flush=True)
    if args.step != "preview" and args.development_client:
        from metatables.api.app.development_client import configure_development_client

        try:
            configure_development_client(args.development_client)
        except RuntimeError as exc:
            parser.error(str(exc))
    if args.step != "preview":
        from metatables import ApiResolutionError, resolve_api_endpoint

        try:
            target = resolve_api_endpoint()
        except ApiResolutionError as exc:
            parser.error(str(exc))
        print(f"MetaTables API: {target.url}", flush=True)
        if target.deployment_name:
            print(f"Deployment: {target.deployment_name} (from API workflow)", flush=True)
        if args.step == "connect":
            return
    if args.step not in {"preview", "connect"}:
        # Pin discovery for preparation and the requested step together. Hosted
        # deployments and the local launcher's selected storage use this path.
        from metatables import api_endpoint_scope
        from metatables.examples.scripts.setup_metatables import setup_metatables

        with api_endpoint_scope():
            setup_metatables()
            if args.prepare_data and args.step in {"update", "read"}:
                from .operations import seed_assets
                from .updaters import run_pipeline

                seed_assets()
                if args.step == "read":
                    run_pipeline(args.root)
                    print("Tutorial sample data ready.", flush=True)
            run_step(args)
    else:
        run_step(args)


def run_step(args):
    if args.step == "preview":
        from .frames import preview

        print(preview())
    elif args.step == "seed":
        from .operations import seed_assets

        print(json.dumps(seed_assets(), indent=2, default=str))
    elif args.step == "update":
        from .updaters import run_pipeline

        print(json.dumps(run_pipeline(args.root, node_job=args.node_job), indent=2))
    else:
        from . import operations

        outputs = ("volatility", "average") if args.root == "together" else (args.root,)
        for output in outputs:
            print(getattr(operations, f"read_{output}")(args.symbol).tail(6))


if __name__ == "__main__":
    main()
