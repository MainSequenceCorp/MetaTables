"""The instrument table and four time-index tables belong to this provider."""

from metatables.migrations import build_metatable_model_registry

from ..tables import Asset, Base, DailyClose, DailyReturn, MovingAverage, RollingVolatility


def metatable_provider_models():
    return build_metatable_model_registry(
        [Asset, DailyClose, DailyReturn, RollingVolatility, MovingAverage], base=Base
    )
