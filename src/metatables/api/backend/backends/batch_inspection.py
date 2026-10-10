"""Reflection cached only for one physical inspection, never across requests or DDL."""

from sqlalchemy.engine.reflection import ObjectKind


class BatchInspector:
    def __init__(self, inspector, tables):
        self.inspector = inspector
        self.tables = {}
        for schema, name in tables:
            self.tables.setdefault(schema, set()).add(name)
        self.cache = {}
        self.inventories = {}

    def has_table(self, table_name, schema=None):
        if schema not in self.inventories:
            self.inventories[schema] = set(self.inspector.get_table_names(schema=schema))
        return table_name in self.inventories[schema] or self.inspector.has_table(
            table_name, schema=schema
        )

    def __getattr__(self, name):
        if name not in {
            "get_columns", "get_indexes", "get_pk_constraint", "get_foreign_keys",
            "get_unique_constraints", "get_check_constraints",
        }:
            return getattr(self.inspector, name)

        def reflect(table_name, schema=None):
            key = (name, schema)
            if key not in self.cache:
                try:
                    self.cache[key] = getattr(self.inspector, name.replace("get_", "get_multi_", 1))(
                        schema=schema, filter_names=sorted(self.tables[schema]), kind=ObjectKind.ANY
                    )
                except NotImplementedError:
                    self.cache[key] = {}
            result = self.cache[key]
            if (schema, table_name) in result:
                return result[(schema, table_name)]
            # Dialects without bulk support and objects outside the inventory
            # retain their existing reflection behavior (including errors).
            return getattr(self.inspector, name)(table_name, schema=schema)

        return reflect
