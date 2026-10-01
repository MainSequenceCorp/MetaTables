"""Registration-only connection validation through the backend registry."""
from metatables.api.backend.backends.registry import engine_descriptor


def validate_connection(source):
    return engine_descriptor(source.class_type).validate_connection(source)
