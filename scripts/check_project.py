"""Run the documentation, capability, generated-reference, and boundary gates."""
from scripts import build_reference, check_boundaries, check_client_api_coverage, check_docs


def main():
    failures = []
    for name, check in (
        ('Dependency boundaries', check_boundaries.check),
        ('Capabilities', check_client_api_coverage.check),
        ('Documentation', check_docs.check),
        ('Generated references', build_reference.check),
    ):
        errors = check()
        print(f'{name}: {len(errors)} error(s)')
        failures.extend(f'{name}: {error}' for error in errors)
    for failure in failures:
        print(failure)
    return int(bool(failures))


if __name__ == '__main__':
    raise SystemExit(main())
