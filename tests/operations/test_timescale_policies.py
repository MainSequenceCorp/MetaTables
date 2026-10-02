"""TimescaleDB policy rules that need no database (ADR 0015)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from metatables.api.backend.backends import timescale


@pytest.mark.parametrize(
    ("version", "supported"),
    [(None, False), ("2.10.3", False), ("2.11.0", True), ("2.17.2", True), ("3.0.0-dev", True)],
)
def test_minimum_timescale_version_is_2_11(version, supported):
    assert timescale.version_supported(version) is supported


@pytest.mark.parametrize(
    ("version", "hypertable", "reason"),
    [
        (None, False, "timescale_extension_missing"),
        ("2.10.0", True, "timescale_version_unsupported"),
        ("2.14.0", False, "timescale_not_hypertable"),
        ("2.14.0", True, None),
    ],
)
def test_eligibility_reports_the_first_missing_condition(version, hypertable, reason):
    result = timescale.eligibility(version, hypertable=hypertable)
    assert result == {"eligible": reason is None, "reason": reason, "timescale_version": version}


def test_compression_segments_by_identity_and_orders_by_time():
    assert timescale.compression_settings("observed_at", ("asset", "venue")) == {
        "segmentby": ["asset", "venue"], "orderby": "observed_at DESC",
    }


@pytest.mark.parametrize(
    ("scheduled", "stats", "status"),
    [
        (False, {"last_run_status": "Failed"}, "Paused"),
        (True, {"job_status": "Running", "last_run_status": "Failed"}, "Running"),
        (True, {"job_status": "Scheduled", "last_run_status": "Failed"}, "Failed"),
        (True, {"job_status": "Scheduled", "last_run_status": "Success"}, "Scheduled"),
        (True, None, "Scheduled"),
    ],
)
def test_job_status_prefers_paused_then_running_then_failed(scheduled, stats, status):
    job = {"job_id": 1000, "proc_name": "policy_retention", "scheduled": scheduled}
    assert timescale.job_payload(job, stats)["status"] == status


def test_job_payload_names_policy_kind_and_drops_infinite_times():
    payload = timescale.job_payload(
        {"job_id": 1001, "proc_name": "policy_compression", "scheduled": True,
         "hypertable_schema": "public", "hypertable_name": "prices", "schedule_interval": "12:00:00"},
        {"last_successful_finish": "-infinity", "next_start": "2026-10-03T00:00:00+00:00",
         "total_failures": 0},
        "boom",
    )
    assert payload["kind"] == "compression"
    assert payload["last_successful_finish"] is None
    assert payload["next_start"] == "2026-10-03T00:00:00+00:00"
    assert payload["last_error"] == "boom"
    assert timescale.job_payload({"job_id": 1, "proc_name": "custom"}, None)["kind"] == "other"


def test_policy_state_reads_after_from_the_job_config():
    job = {"job_id": 1002, "config": {"drop_after": "30 days", "hypertable_id": 3},
           "schedule_interval": "1 day", "initial_start": None}
    assert timescale.policy_state(job, "retention") == {
        "after": "30 days", "schedule_interval": "1 day", "initial_start": None,
        "timezone": None, "job_id": 1002,
    }
    assert timescale.policy_state(None, "compression")["after"] is None


def _source(kind):
    return SimpleNamespace(class_type=kind, connection=SimpleNamespace(default_schema="public"))


@pytest.mark.parametrize(
    ("kind", "strategy", "converted"),
    [
        ("timescale_db", "backend_default", True),
        ("timescale_db", "timescale_hypertable", True),
        ("timescale_db", "none", False),
        ("postgresql", "backend_default", False),
    ],
)
def test_time_index_tables_become_hypertables_only_on_timescale(kind, strategy, converted):
    calls = []
    table = SimpleNamespace(physical_schema=None, physical_table_name="prices")
    specialization = SimpleNamespace(
        time_index_name="observed_at", storage_layout={"partitioning": {"strategy": strategy}},
    )
    timescale.convert_time_index_table(
        _source(kind), table, specialization, convert=lambda **kwargs: calls.append(kwargs)
    )
    expected = [{"source": calls[0]["source"] if calls else None, "schema": "public",
                 "table": "prices", "time_index_name": "observed_at"}]
    assert calls == (expected if converted else [])
