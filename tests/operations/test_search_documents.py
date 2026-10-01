"""Search logic is independently verified while persistence awaits approval."""
from types import SimpleNamespace

import pytest

from metatables.api.backend.operations.search_documents import (
    build_search_document,
    embedding_similarity,
    normalized_embedding,
    trigram_similarity,
)


def test_search_document_uses_contract_semantics_without_inventing_columns():
    table = SimpleNamespace(physical_schema='public', physical_table_name='prices', identifier='daily_prices',
        description='Daily closing prices', management_mode='platform_managed', table_contract={
            'columns': [{'name': 'close', 'data_type': 'float64', 'description': 'Closing price'}],
            'indexes': [], 'foreign_keys': []})
    doc = build_search_document(table, namespace='market')
    assert 'Closing price' in doc and 'Namespace: market' in doc
    assert '# Foreign Keys' in doc and 'open:' not in doc

def test_hybrid_similarity_and_invalid_vectors():
    assert trigram_similarity('daily prices', 'DAILY PRICES') == 1
    assert trigram_similarity('prices', 'weather') == 0
    assert embedding_similarity([1, 0], [1, 0]) == 1
    assert embedding_similarity([1, 0], [-1, 0]) == 0
    assert embedding_similarity([1], [1, 2]) is None
    with pytest.raises(ValueError):
        normalized_embedding([float('nan')])
