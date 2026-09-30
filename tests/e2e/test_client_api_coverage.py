"""Make missing public client routes fail the repository's phase exit suite."""

from scripts.check_client_api_coverage import check


def test_every_client_operation_has_a_tested_owner_and_route():
    gaps = check()
    assert not gaps, "Unfinished client-to-service contract:\n" + "\n".join(gaps)
