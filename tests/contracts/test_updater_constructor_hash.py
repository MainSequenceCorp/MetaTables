"""One configuration gives one update_hash, passed by position or by keyword (issue #130).

The pinned hashes are the ones 0.1.73 computes for these keyword calls.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import DateTime, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import (
    PlatformTimeIndexMetaTable,
    TimeIndexMetaTable,
    TimeIndexTableUpdateConfig,
    TimeIndexTableUpdater,
)


class Base(DeclarativeBase):
    metadata = MetaData()


class Series(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "constructor_hash__series"
    __metatable_identifier__ = "constructor_hash.series"
    __metatable_namespace__ = "constructor_hash"
    __metatable_description__ = "A series."
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "key"]

    time_index: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)


class Other(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "constructor_hash__other"
    __metatable_identifier__ = "constructor_hash.other"
    __metatable_namespace__ = "constructor_hash"
    __metatable_description__ = "Another series."
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "key"]

    time_index: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)


for number, model in enumerate((Series, Other), start=1):
    model._bind_meta_table(
        TimeIndexMetaTable.model_construct(
            uid=f"00000000-0000-4000-8000-00000000000{number}",
            data_source_uid="00000000-0000-4000-8000-000000000009",
            identifier=model.__metatable_identifier__,
        )
    )


class Implementation:
    def dependencies(self):
        return {}

    def update(self):
        return None


def updater(name, parent, init=None):
    """A class with a fixed import path, which is part of its hash."""
    body = {"__module__": "constructor_hash", "__qualname__": name}
    if init is not None:
        body["__init__"] = init
    bases = (Implementation, parent) if parent is TimeIndexTableUpdater else (parent,)
    return type(name, bases, body)


def shared_init(self, config, output_table=None, *, hash_namespace=None):
    TimeIndexTableUpdater.__init__(
        self, config=config, output_table=output_table or Series, hash_namespace=hash_namespace
    )


Shared = updater("Shared", TimeIndexTableUpdater, shared_init)
Inherited = updater("Inherited", Shared)
Abstract = updater("Abstract", TimeIndexTableUpdater)  # no constructor of its own


def specific_init(self, series_config, **kwargs):
    Shared.__init__(self, config=series_config, **kwargs)


def concrete_init(self, series_config, **kwargs):
    Abstract.__init__(self, config=series_config, output_table=Series, **kwargs)


def direct_init(self, series_config, **kwargs):
    TimeIndexTableUpdater.__init__(self, config=series_config, output_table=Series, **kwargs)


def same_name_init(self, config, *, level=2, **kwargs):
    Shared.__init__(self, config=config, **kwargs)


def positional_only_init(self, config, /, flag=1):
    TimeIndexTableUpdater.__init__(self, config, Series)


def passed_through_init(self, *args, extra=1, **kwargs):
    TimeIndexTableUpdater.__init__(self, *args, **kwargs)


def tagged_init(self, tag, *args, **kwargs):
    Shared.__init__(self, *args, **kwargs)


def symbols_init(self, *symbols, **kwargs):
    Shared.__init__(self, config=TimeIndexTableUpdateConfig(), **kwargs)


Specific = updater("Specific", Shared, specific_init)
SpecificChild = updater("SpecificChild", Specific)
Concrete = updater("Concrete", Abstract, concrete_init)
Direct = updater("Direct", TimeIndexTableUpdater, direct_init)
SameName = updater("SameName", Shared, same_name_init)
PositionalOnly = updater("PositionalOnly", TimeIndexTableUpdater, positional_only_init)
PassedThrough = updater("PassedThrough", TimeIndexTableUpdater, passed_through_init)
Tagged = updater("Tagged", Shared, tagged_init)
Symbols = updater("Symbols", Shared, symbols_init)

CONFIG = TimeIndexTableUpdateConfig()
LATER = TimeIndexTableUpdateConfig(offset_start=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC))

AFFECTED = {
    "renamed-parameter": (Specific, (CONFIG,), {"series_config": CONFIG}, "specific_a48e4510bf18a5945d9f1c5d42694f8b"),
    "inherits-an-affected-constructor": (SpecificChild, (CONFIG,), {"series_config": CONFIG}, "specificchild_414bac3f6f6477905150a10b960a62fe"),
    "base-without-a-constructor": (Concrete, (CONFIG,), {"series_config": CONFIG}, "concrete_d7cefab27a570ea31a5cdd0d996888a6"),
    "passed-through": (
        PassedThrough, (CONFIG, Series), {"config": CONFIG, "output_table": Series}, "passedthrough_52307874fa367e4a45914aadbf7967c4"
    ),
    "extra-leading-parameter": (Tagged, ("t", CONFIG), {"tag": "t", "config": CONFIG}, "tagged_cb264abab8efbdc80cbbbf6e579a1c9d"),
}
UNAFFECTED = {
    "direct": (Direct, (CONFIG,), {"series_config": CONFIG}, "direct_6eaeb1b1e246c496d7e41fece8a29117"),
    "same-name": (SameName, (CONFIG,), {"config": CONFIG}, "samename_cca0f1395f48079391109c773039e6fc"),
    "declares-the-parameters": (Shared, (CONFIG,), {"config": CONFIG}, "shared_7e5e0b0aa680fa35e783c045e55b1c7c"),
    "inherited": (Inherited, (CONFIG, Other), {"config": CONFIG, "output_table": Other}, "inherited_84119f1fa0b7822926edf54afed9407b"),
}


@pytest.mark.parametrize(
    "cls, positional, keyword, expected", AFFECTED.values(), ids=AFFECTED
)
def test_affected_updater_gets_its_keyword_hash_by_position(cls, positional, keyword, expected):
    by_keyword, by_position = cls(**keyword), cls(*positional)
    assert by_keyword.update_hash == expected
    assert by_position.update_hash == expected
    assert by_position.build_configuration == by_keyword.build_configuration
    assert by_position.output_table is by_keyword.output_table


@pytest.mark.parametrize(
    "cls, positional, keyword, expected", UNAFFECTED.values(), ids=UNAFFECTED
)
def test_unaffected_updater_keeps_its_hash(cls, positional, keyword, expected):
    assert cls(**keyword).update_hash == expected
    assert cls(*positional).update_hash == expected
    assert cls(*positional).output_table is cls(**keyword).output_table


def test_positional_only_parameters_keep_their_hash():
    assert PositionalOnly(CONFIG).update_hash == "positionalonly_b4c82e8cd756975dfdc751b4f588bc9c"


def test_varargs_that_are_not_passed_on_still_distinguish_updaters():
    assert Symbols("A").update_hash == "symbols_ff80c6384c9a1af12cba7670c2be6863"
    assert Symbols("B").update_hash != Symbols("A").update_hash


def test_two_configurations_passed_through_do_not_share_a_hash():
    assert PassedThrough(CONFIG, Series).update_hash != PassedThrough(LATER, Series).update_hash


def test_hash_namespace_is_part_of_both_call_styles():
    by_position = Specific(CONFIG, hash_namespace="experiment")
    assert by_position.update_hash == Specific(series_config=CONFIG, hash_namespace="experiment").update_hash
    assert by_position.update_hash != Specific(CONFIG).update_hash


def test_a_constructor_from_outside_the_mro_still_constructs():
    # As when a class borrows another's constructor or a decorator rebuilds the class.
    Borrowed = updater("Borrowed", TimeIndexTableUpdater, Direct.__init__)
    by_position = Borrowed(CONFIG)
    assert by_position.update_hash == Borrowed(series_config=CONFIG).update_hash
    assert by_position.output_table is Series


def test_an_inner_positional_call_does_not_choose_the_output_table():
    def fixed_init(self, settings):
        Abstract.__init__(self, config=settings, output_table=Series)

    Fixed = updater("Fixed", Abstract, fixed_init)

    def middle_init(self, settings, target=None):
        Fixed.__init__(self, settings=settings)

    Middle = updater("Middle", Fixed, middle_init)

    def outer_init(self, series_config, target=None):
        Middle.__init__(self, series_config, target)

    Outer = updater("Outer", Middle, outer_init)
    # ``target`` is never passed on: 0.1.73 bound it to the base's output_table.
    assert Outer(series_config=CONFIG, target=Other).output_table is Series
