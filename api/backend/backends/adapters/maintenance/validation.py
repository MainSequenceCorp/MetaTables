"""Structured validation errors for database operations."""

from collections.abc import Mapping


class DatabaseValidationError(ValueError):
    def __init__(self, errors):
        self.message_dict = dict(errors) if isinstance(errors, Mapping) else {"non_field_errors": errors}
        self.messages = [str(value) for value in self.message_dict.values()]
        super().__init__("; ".join(self.messages))
