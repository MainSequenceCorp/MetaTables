"""Only the three application tables belong to this migration provider."""

from metatables.migrations import build_metatable_model_registry

from ..tables import Asset, Base, DailyClose, DailyReturn


def metatable_provider_models():
    return build_metatable_model_registry([Asset, DailyClose, DailyReturn], base=Base)
