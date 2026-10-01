"""Hosted workflow entrypoint; the server is installed as metatables.api."""

from metatables.api.metatables.main import app

__all__ = ["app"]
