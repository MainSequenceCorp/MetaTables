"""Portable deterministic search documents and hybrid scoring."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping


def build_search_document(table, *, namespace=None):
    contract = table.table_contract or {}
    lines = ['# Overview', f'Schema name: {table.physical_schema or "Default"}',
             f'Table name: {table.physical_table_name}', f'Identifier: {table.identifier or "Unknown"}',
             f'Namespace: {namespace or "Unknown"}', f'Description: {table.description or "Unknown"}',
             f'Management mode: {table.management_mode}', '', '# Search Index',
             'Registered table contract, physical identity, columns, indexes and foreign keys.', '', '# Columns']
    for column in contract.get('columns', []):
        lines.append(f"{column['name']}: type={column.get('data_type')}; logical={column.get('logical_name') or 'Unknown'}; "
                     f"description={column.get('description') or 'Unknown'}; label={column.get('label') or 'Unknown'}; "
                     f"nullable={column.get('nullable', True)}; primary_key={column.get('primary_key', False)}; "
                     f"unique={column.get('unique', False)}")
    lines.extend(['', '# Indexes'])
    for index in contract.get('indexes', []):
        lines.append(f"{index.get('name') or 'Unnamed'}: columns={index.get('columns', [])}; "
                     f"unique={index.get('unique', False)}; method={index.get('method') or 'btree'}")
    lines.extend(['', '# Foreign Keys'])
    for fk in contract.get('foreign_keys', []):
        lines.append(f"{fk.get('name') or 'Unnamed'}: {fk['source_columns']} -> "
                     f"{fk['target_meta_table_uid']} {fk['target_columns']}; on_delete={fk.get('on_delete', 'restrict')}")
    return '\n'.join(lines)


def _trigrams(value):
    grams = set()
    # Match pg_trgm's word-boundary padding and set similarity.
    for word in re.findall(r'[^\W_]+', (value or '').lower(), flags=re.UNICODE):
        padded = '  ' + word + ' '
        grams.update(padded[i:i + 3] for i in range(len(padded) - 2))
    return grams


def trigram_similarity(left, right):
    a, b = _trigrams(left), _trigrams(right)
    return len(a & b) / len(a | b) if a or b else 0.0


def normalized_embedding(values):
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError('Embedding must be a nonempty array')
    if len(values) > 8192 or any(isinstance(v, bool) for v in values):
        raise ValueError('Invalid embedding')
    normalized = [float(v) for v in values]
    if not all(math.isfinite(v) for v in normalized):
        raise ValueError('Embedding must contain finite numbers')
    return normalized


def embedding_similarity(left, right):
    if not left or not right or len(left) != len(right):
        return None
    a, b = normalized_embedding(left), normalized_embedding(right)
    denominator = math.sqrt(sum(v*v for v in a) * sum(v*v for v in b))
    if not denominator:
        return None
    cosine = max(-1.0, min(1.0, sum(x*y for x, y in zip(a, b)) / denominator))
    return (1 + cosine) / 2
