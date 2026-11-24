"""Constraint names that every engine shares with PostgreSQL."""


def postgresql_constraint_name(table, columns, suffix):
    """The name PostgreSQL gives an unnamed constraint, truncated as it truncates."""
    table, columns = str(table), "_".join(map(str, columns))
    first, second = len(table), len(columns)
    while first + second > 63 - len(suffix) - 2:
        if first > second:
            first -= 1
        else:
            second -= 1
    return f"{table[:first]}_{columns[:second]}_{suffix}"
