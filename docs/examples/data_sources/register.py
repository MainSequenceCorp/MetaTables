"""Register a DataSource through the MetaTables client, optionally probing it."""

import argparse
import json
from pathlib import Path

from metatables import DataSource


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", type=Path, help="Registration JSON file")
    parser.add_argument("--validate", action="store_true", help="Connect from the API after registration")
    args = parser.parse_args()
    source = DataSource.register(**json.loads(args.configuration.read_text()))
    print(f"Registered {source.display_name}: {source.uid}")
    if args.validate:
        source.check_connection()
        print("Connection validated.")


if __name__ == "__main__":
    main()
