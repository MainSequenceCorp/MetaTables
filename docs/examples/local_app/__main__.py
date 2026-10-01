"""Run with python -m metatables.examples.local_app from your application's Git checkout."""

import json

from metatables import configure_local_client


def write_and_read(*, write: bool = True):
    from sqlalchemy import MetaData, select

    from metatables import MetaTable
    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement, dialect_insert
    from metatables.examples.local_app.tables import Note

    resource = MetaTable.get(identifier=Note.__metatable_identifier__)
    table = Note.__table__.to_metadata(MetaData(), schema=resource.physical_schema,
                                       name=resource.physical_table_name)
    if write:
        statement = dialect_insert(table).values(key='hello', message='My local MetaTables application')
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.key], set_={'message': statement.excluded.message})
        MetaTable.execute_operation(compile_sqlalchemy_statement(
            statement, operation='insert', data_source_uid=str(resource.data_source_uid)))
    result = MetaTable.execute_operation(compile_sqlalchemy_statement(
        select(table).order_by(table.c.key), operation='select',
        data_source_uid=str(resource.data_source_uid)))
    return result['rows']


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--read-only', action='store_true')
    args = parser.parse_args()
    configure_local_client()
    print(json.dumps(write_and_read(write=not args.read_only), indent=2))


if __name__ == '__main__':
    main()
