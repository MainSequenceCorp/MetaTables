"""Data-only updater configuration validation shared by client and API."""
from typing import Any

CONFIGURATION_SCHEMA_VERSION = 2
_LEGACY_CONFIGURATION_KEYS = frozenset(
    {
        "data_node_update",
        "data_node_update_uid",
        "time_series_class_import_path",
        "time_serie_class_import_path",
        "is_time_serie_instance",
        "is_api_time_serie_instance",
        "is_time_serie_pickled",
        "is_api_time_serie_pickled",
        "is_time_series_config",
        "data_node_storage",
        "data_node_storage_uid",
        "remote_table",
        "remote_table_hash_id",
        "storage_table",
    }
)
_LEGACY_DEPENDENCY_KINDS = frozenset(
    {
        "api_data_node",
        "api_time_serie",
        "data_node",
        "time_serie",
    }
)


def _legacy_configuration_paths(value: Any, *, path: str = "$") -> list[str]:
    paths: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            item_path = f"{path}.{key}"
            if key in _LEGACY_CONFIGURATION_KEYS:
                paths.append(item_path)
            if key == "kind" and isinstance(item, str) and item in _LEGACY_DEPENDENCY_KINDS:
                paths.append(item_path)
            paths.extend(_legacy_configuration_paths(item, path=item_path))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            paths.extend(_legacy_configuration_paths(item, path=f"{path}[{index}]"))
    return paths


def reject_legacy_configuration(value: Any) -> None:
    legacy_paths = _legacy_configuration_paths(value)
    if legacy_paths:
        raise ValueError(
            "Legacy time-index table update configuration is unsupported; "
            f"found {', '.join(legacy_paths)}."
        )


def validate_canonical_configuration(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise TypeError("Time-index table update configuration must be a dictionary.")
    reject_legacy_configuration(config)
    version = config.get("configuration_schema_version")
    if version != CONFIGURATION_SCHEMA_VERSION:
        raise ValueError(
            "Time-index table update configuration requires "
            f"configuration_schema_version={CONFIGURATION_SCHEMA_VERSION}; got {version!r}."
        )
    import_path = config.get("table_updater_class_import_path")
    if not isinstance(import_path, dict):
        raise ValueError(
            "Time-index table update configuration requires "
            "table_updater_class_import_path with module and qualname."
        )
    for field_name in ("module", "qualname"):
        if not isinstance(import_path.get(field_name), str) or not import_path[field_name].strip():
            raise ValueError(
                "Time-index table update configuration requires a non-empty "
                f"table_updater_class_import_path.{field_name}."
            )
