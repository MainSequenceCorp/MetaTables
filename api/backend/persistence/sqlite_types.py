"""Allow one SQLite DB-API connection to serve ORM and physical adapters."""
from datetime import date, datetime

from sqlalchemy import types
from sqlalchemy.dialects.sqlite import DATE, DATETIME, JSON


class NativeDateTime(DATETIME):
    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)
        return lambda value: value if value is None or isinstance(value, datetime) else process(value)

class NativeDate(DATE):
    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)
        return lambda value: value if value is None or isinstance(value, date) else process(value)

class NativeJSON(JSON):
    def result_processor(self, dialect, coltype):
        # PARSE_DECLTYPES has already decoded JSON, including scalar JSON strings.
        return lambda value: value

def install_native_result_types(engine):
    engine.dialect.colspecs = dict(engine.dialect.colspecs)
    engine.dialect.colspecs.update({types.DateTime: NativeDateTime, types.Date: NativeDate, types.JSON: NativeJSON})
