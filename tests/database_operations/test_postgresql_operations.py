"""PostgreSQL database operation behavior."""

import csv
import json
from io import StringIO
from types import SimpleNamespace
from unittest import TestCase as SimpleTestCase
from unittest.mock import MagicMock, Mock, patch

import pandas as pd

from metatables.api.backend.backends.adapters.maintenance.postgresql import (
    PostgreSQLOperations,
    direct_table_update,
)


class PostgreSQLMultiIndexWriteTests(SimpleTestCase):
    def setUp(self):
        # libpq refuses a MagicMock connection for quote_ident. Exercise the
        # generated SQL with a quoting stub; physical tests use libpq itself.
        quoted = patch(
            "psycopg2.extensions.quote_ident",
            side_effect=lambda value, _connection: '"' + value.replace('"', '""') + '"',
        )
        quoted.start()
        self.addCleanup(quoted.stop)

    def setUp(self):
        # The connection is a mock; libpq quote_ident otherwise rejects it.
        quoting = patch('psycopg2.extensions.quote_ident',
                        side_effect=lambda name, _context: '"' + name.replace('"', '""') + '"')
        quoting.start()
        self.addCleanup(quoting.stop)

    def test_insert_into_multi_index_table_passes_time_indexed_dtype_registry(self):
        column_types_by_name = {
            "time_index": "datetime64[ns, UTC]",
            "account_uid": "uuid",
            "unique_identifier": "object",
            "quantity": "decimal",
        }
        connection_resource = SimpleNamespace(connection_uri="postgres://test")
        data_source = SimpleNamespace(
            get_concrete_instance=Mock(return_value=connection_resource)
        )
        metadata = SimpleNamespace(
            table_name="account_holdings",
            data_source=data_source,
        )
        time_indexed_profile = SimpleNamespace(
            related_table=metadata,
            table_name=metadata.table_name,
            data_source=data_source,
            time_index_name="time_index",
            index_names=["time_index", "account_uid", "unique_identifier"],
            get_time_indexed_column_types_by_name=Mock(return_value=column_types_by_name),
            _multi_index_stats_file=object(),
        )

        with patch(
            "metatables.api.backend.backends.adapters.maintenance.postgresql.direct_table_update"
        ) as mocked_direct_update:
            PostgreSQLOperations().insert_into_multi_index_table(
                time_indexed_profile=time_indexed_profile,
                chunk_stats={},
                records=[
                    {
                        "time_index": "2026-05-20T12:00:00Z",
                        "account_uid": "8e61d5da-4c01-46a8-a482-dd405f0da121",
                        "unique_identifier": "BTC",
                        "quantity": "1.0",
                    }
                ],
                overwrite=True,
            )

        self.assertEqual(
            mocked_direct_update.call_args.kwargs["column_types_by_name"],
            column_types_by_name,
        )

    @patch("metatables.api.backend.backends.adapters.maintenance.postgresql.execute_values")
    @patch("metatables.api.backend.backends.adapters.maintenance.postgresql.psycopg2.connect")
    def test_direct_table_update_casts_multi_index_delete_values_from_dtype_map(
        self,
        mocked_connect,
        mocked_execute_values,
    ):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        conn.closed = False
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.__exit__.return_value = False
        conn.cursor.return_value = cursor
        mocked_connect.return_value = conn

        serialized_data_frame = pd.DataFrame(
            [
                {
                    "time_index": pd.Timestamp("2026-05-20T12:00:00Z"),
                    "account_uid": "8e61d5da-4c01-46a8-a482-dd405f0da121",
                    "unique_identifier": "BTC",
                    "quantity": "1.0",
                }
            ]
        )
        grouped_dates = serialized_data_frame.groupby(
            ["account_uid", "unique_identifier"]
        )["time_index"].agg(["min", "max"])

        direct_table_update(
            table_name="account_holdings",
            serialized_data_frame=serialized_data_frame,
            overwrite=True,
            grouped_dates=grouped_dates,
            time_index_name="time_index",
            index_names=["time_index", "account_uid", "unique_identifier"],
            table_is_empty=False,
            time_series_orm_db_connection="postgres://test",
            use_chunks=False,
            column_types_by_name={
                "time_index": "datetime64[ns, UTC]",
                "account_uid": "uuid",
                "unique_identifier": "object",
                "quantity": "decimal",
            },
        )

        delete_sql = mocked_execute_values.call_args.args[1]
        self.assertIn(
            't."account_uid" = CAST(d."account_uid" AS UUID)',
            delete_sql,
        )
        self.assertIn(
            't."unique_identifier" = CAST(d."unique_identifier" AS TEXT)',
            delete_sql,
        )
        self.assertIn(
            't."time_index" >= CAST(d."start_time" AS TIMESTAMP WITH TIME ZONE)',
            delete_sql,
        )
        self.assertIn(
            't."time_index" <= CAST(d."end_time" AS TIMESTAMP WITH TIME ZONE)',
            delete_sql,
        )

    @patch("metatables.api.backend.backends.adapters.maintenance.postgresql.psycopg2.connect")
    def test_direct_table_update_json_encodes_jsonb_columns_before_copy(
        self,
        mocked_connect,
    ):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.__exit__.return_value = False
        conn.cursor.return_value = cursor
        mocked_connect.return_value = conn

        serialized_data_frame = pd.DataFrame(
            [
                {
                    "time_index": pd.Timestamp("2026-05-20T12:00:00Z"),
                    "account_uid": "8e61d5da-4c01-46a8-a482-dd405f0da121",
                    "unique_identifier": "__schema_bootstrap__",
                    "extra_details": {
                        "_mainsequence_reserved": "schema_bootstrap",
                        "semantic": False,
                    },
                }
            ]
        )

        direct_table_update(
            table_name="account_holdings",
            serialized_data_frame=serialized_data_frame,
            overwrite=False,
            grouped_dates=None,
            time_index_name="time_index",
            index_names=["time_index", "account_uid", "unique_identifier"],
            table_is_empty=True,
            time_series_orm_db_connection="postgres://test",
            use_chunks=False,
            column_types_by_name={
                "time_index": "datetime64[ns, UTC]",
                "account_uid": "uuid",
                "unique_identifier": "object",
                "extra_details": "jsonb",
            },
        )

        copy_buffer = cursor.copy_expert.call_args.args[1]
        copy_payload = copy_buffer.getvalue()
        copied_row = next(csv.reader(StringIO(copy_payload)))
        copied_extra_details = json.loads(copied_row[-1])

        self.assertEqual(
            copied_extra_details,
            {
                "_mainsequence_reserved": "schema_bootstrap",
                "semantic": False,
            },
        )
        self.assertNotIn("{'_mainsequence_reserved'", copy_payload)
        self.assertNotIn("False", copy_payload)

    @patch("metatables.api.backend.backends.adapters.maintenance.postgresql.psycopg2.connect")
    def test_direct_table_update_json_encodes_mapping_values_when_dtype_map_is_stale(
        self,
        mocked_connect,
    ):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.__exit__.return_value = False
        conn.cursor.return_value = cursor
        mocked_connect.return_value = conn

        serialized_data_frame = pd.DataFrame(
            [
                {
                    "time_index": pd.Timestamp("2026-05-20T12:00:00Z"),
                    "account_uid": "8e61d5da-4c01-46a8-a482-dd405f0da121",
                    "unique_identifier": "__schema_bootstrap__",
                    "extra_details": {
                        "_mainsequence_reserved": "schema_bootstrap",
                        "semantic": False,
                    },
                }
            ]
        )

        direct_table_update(
            table_name="account_holdings",
            serialized_data_frame=serialized_data_frame,
            overwrite=False,
            grouped_dates=None,
            time_index_name="time_index",
            index_names=["time_index", "account_uid", "unique_identifier"],
            table_is_empty=True,
            time_series_orm_db_connection="postgres://test",
            use_chunks=False,
            column_types_by_name={
                "time_index": "datetime64[ns, UTC]",
                "account_uid": "uuid",
                "unique_identifier": "object",
                "extra_details": "object",
            },
        )

        copy_buffer = cursor.copy_expert.call_args.args[1]
        copy_payload = copy_buffer.getvalue()
        copied_row = next(csv.reader(StringIO(copy_payload)))
        copied_extra_details = json.loads(copied_row[-1])

        self.assertEqual(
            copied_extra_details,
            {
                "_mainsequence_reserved": "schema_bootstrap",
                "semantic": False,
            },
        )
        self.assertNotIn("{'_mainsequence_reserved'", copy_payload)
        self.assertNotIn("False", copy_payload)

    @patch("metatables.api.backend.backends.adapters.maintenance.postgresql.psycopg2.connect")
    def test_direct_table_update_serializes_temporal_columns_before_copy(
        self,
        mocked_connect,
    ):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.__exit__.return_value = False
        conn.cursor.return_value = cursor
        mocked_connect.return_value = conn

        serialized_data_frame = pd.DataFrame(
            [
                {
                    "time_index": "2026-05-20T12:00:00+02:00",
                    "observed_on": "2026-05-20",
                    "observed_at": "2026-05-20T12:00:00+02:00",
                    "unique_identifier": "BTC",
                }
            ]
        )

        direct_table_update(
            table_name="temporal_table",
            serialized_data_frame=serialized_data_frame,
            overwrite=False,
            grouped_dates=None,
            time_index_name="time_index",
            index_names=["time_index", "unique_identifier"],
            table_is_empty=True,
            time_series_orm_db_connection="postgres://test",
            use_chunks=False,
            column_types_by_name={
                "time_index": "datetime64[ns, UTC]",
                "observed_on": "date",
                "observed_at": "timestamp with time zone",
                "unique_identifier": "object",
            },
        )

        copy_buffer = cursor.copy_expert.call_args.args[1]
        copied_row = next(csv.reader(StringIO(copy_buffer.getvalue())))

        self.assertEqual(copied_row[1], "2026-05-20")
        self.assertEqual(copied_row[2], "2026-05-20T10:00:00Z")

    def test_direct_table_update_rejects_naive_temporal_columns(self):
        from metatables.api.backend.backends.adapters.maintenance.temporal import TemporalValueError

        serialized_data_frame = pd.DataFrame(
            [
                {
                    "time_index": "2026-05-20T12:00:00Z",
                    "observed_at": "2026-05-20T12:00:00",
                    "unique_identifier": "BTC",
                }
            ]
        )

        with self.assertRaises(TemporalValueError) as context:
            direct_table_update(
                table_name="temporal_table",
                serialized_data_frame=serialized_data_frame,
                overwrite=False,
                grouped_dates=None,
                time_index_name="time_index",
                index_names=["time_index", "unique_identifier"],
                table_is_empty=True,
                time_series_orm_db_connection="postgres://test",
                use_chunks=False,
                column_types_by_name={
                    "time_index": "datetime64[ns, UTC]",
                    "observed_at": "timestamp with time zone",
                    "unique_identifier": "object",
                },
            )

        self.assertEqual(context.exception.column_name, "observed_at")
