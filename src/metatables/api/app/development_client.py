"""Compatibility imports for existing local example/debug launchers."""

from metatables.local_connection import (
    CLIENT_FILE,
    clear_development_client,
    configure_development_client,
    publish_development_client,
)

__all__ = ["CLIENT_FILE", "clear_development_client", "configure_development_client", "publish_development_client"]
