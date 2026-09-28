"""Run one explicit tutorial step from the repository root."""

import argparse
import json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["preview", "seed", "update", "read"])
    parser.add_argument("--symbol", choices=["SPY", "QQQ", "IWM"], default="SPY")
    args = parser.parse_args()
    if args.step == "preview":
        from .frames import preview

        print(preview())
    elif args.step == "seed":
        from .operations import seed_assets

        print(json.dumps(seed_assets(), indent=2, default=str))
    elif args.step == "update":
        from .updaters import run_pipeline

        print(json.dumps(run_pipeline(), indent=2))
    else:
        from .operations import read_returns

        print(read_returns(args.symbol).tail(6))


if __name__ == "__main__":
    main()
