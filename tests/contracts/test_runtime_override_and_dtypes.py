"""Applications reach the dtype tokens and the runtime context from `metatables` (#160)."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import BigInteger, DateTime, Float, String

import metatables
from metatables.contracts.runtime import RuntimeContext
from metatables.models import dtype_codec

TOKENS = ("DATE", "TIMESTAMP_TZ", "LOCAL_DATETIME_NAIVE", "STRING", "UUID_TOKEN", "JSON", "JSONB",
          "BOOL", "INT16", "INT32", "INT64", "FLOAT32", "FLOAT64", "NUMERIC")


def runtime(uid):
    return RuntimeContext(git_source=None, dialect="sqlite", paramstyle="qmark",
                          data_source={"uid": uid}, default_schema=None)


def test_the_dtype_tokens_and_their_mapping_are_public():
    for name in TOKENS:
        assert name in metatables.__all__
        assert getattr(metatables, name) == getattr(dtype_codec, name)
    to_token = metatables.sqlalchemy_type_to_token
    assert to_token(DateTime(timezone=True)) == metatables.TIMESTAMP_TZ
    assert to_token(Float()) == metatables.FLOAT64
    assert to_token(BigInteger()) == metatables.INT64
    assert to_token(String(16)) == metatables.STRING


def test_a_used_runtime_answers_every_lookup_without_asking_an_api(monkeypatch):
    from metatables.client import runtime_context
    from metatables.updaters import runner, updaters

    def ask(**_):
        raise AssertionError("no API may be asked inside use_runtime_context")

    monkeypatch.setattr(runtime_context, "_selected_runtime_context", ask)
    outer, inner = runtime("outer"), runtime("inner")
    with metatables.use_runtime_context(outer) as used:
        assert used is outer
        # Modules that bound the function at import time see it too, as does any thread.
        assert updaters.get_runtime_context() is outer
        assert runner.get_runtime_context(refresh=True) is outer
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(metatables.get_runtime_context).result() is outer
        with metatables.use_runtime_context(inner):
            assert metatables.get_runtime_context() is inner
        assert metatables.get_runtime_context() is outer
    with pytest.raises(AssertionError, match="no API"):
        metatables.get_runtime_context()


def test_a_used_runtime_must_be_a_runtime_context():
    with pytest.raises(TypeError), metatables.use_runtime_context({"dialect": "sqlite"}):
        pass
