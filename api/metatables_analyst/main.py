"""Thin ASGI entry point for the MetaTables Analyst Harness Agent (ADR 0019)."""

from ms_tau_sdk import create_app

app = create_app()
