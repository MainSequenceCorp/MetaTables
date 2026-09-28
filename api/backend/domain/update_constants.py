"""API-independent updater state constants used by the server projection."""

from __future__ import annotations

from typing import Any


def update_constants() -> dict[str, Any]:
    """Return the current Django constants payload as independent values."""
    return {
        "UPDATE_SUCCESS_STATE": "S",
        "UPDATE_ERROR_STATE": "E",
        "UPDATE_QUEUED_STATE": "Q",
        "UPDATE_UPDATING_STATE": "U",
        "UPDATE_QUEUED_LOADED_STATE": "Q_L",
        "UPDATE_STALE_STATE": "ST",
        "UPDATE_INACTIVE": "I",
        "ACTIVE_UPDATE_CHOICES": [
            ["U", "Updating"],
            ["S", "Success"],
            ["E", "Error"],
            ["Q", "Queued"],
            ["I", "Innactive"],
            ["Q_L", "Queued and Loaded"],
            ["ST", "Stale"],
        ],
        "CHAT_OBJECT_PORTFOLIO_BACKTEST": "PORTFOLIO_BACKTEST",
        "CONNECTION_TYPE_POSTGRES": "connection_uri__postgres",
        "DATA_SOURCE_TYPE_POSTGRESQL_COMPATIBLE": ["postgresql", "timescale_db"],
        "DATA_SOURCE_TYPE_TIMESCALEDB": ["timescale_db"],
        "TDAG_RAY_CLUSTER_ADDRESS": "ray://127.0.0.1:10001",
    }
