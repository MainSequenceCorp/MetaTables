"""Search documents, chunks, keyword terms and rank fusion (ADR 0018)."""

from types import SimpleNamespace
from uuid import uuid4

from metatables.api.backend.search.documents import (
    document_chunks,
    parse_document,
    render_document,
)
from metatables.api.backend.search.ranking import (
    fuse,
    index_document,
    keyword_ranking,
    matched_columns,
)
from metatables.api.backend.search.text import terms


def column(name, data_type, label=None, description=None, logical_name=None, encryption=None):
    return SimpleNamespace(name=name, data_type=data_type, label=label, description=description,
                           logical_name=logical_name,
                           contract_fragment={"encryption": encryption} if encryption else {})


VALMER = render_document(
    SimpleNamespace(identifier="valmer_mx_sovereign_eod", physical_schema="public",
                    physical_table_name="valmer_mx_sovereign_eod",
                    description="Daily end-of-day valuations of Mexican government debt\n(M Bonos, Udibonos and CETES)."),
    namespaces=[SimpleNamespace(name="valmer", description="Data delivered by Valmer.")],
    labels=["end-of-day", "fixed-income"],
    time_index=SimpleNamespace(time_index_name="valuation_date", cadence="1d"),
    columns=[
        column("valuation_date", "date", "Valuation date", "Business day the values apply to."),
        column("isin", "string", "ISIN", "Bond identifier"),
        column("clean_price", "float", "Clean price", "Price excluding accrued interest, per 100 nominal."),
        column("dirty_price", "float", "Dirty price"),
        column("ytm", "float", "Yield", "Annual yield to maturity, in percent.", logical_name="yield_to_maturity"),
        column("asset_uid", "uuid"),
    ],
)


def test_document_has_fixed_sections_and_leaves_empty_fields_out():
    assert VALMER == "\n".join([
        "# Table",
        "Identifier: valmer_mx_sovereign_eod",
        "Physical table: public.valmer_mx_sovereign_eod",
        "Description: Daily end-of-day valuations of Mexican government debt (M Bonos, Udibonos and CETES).",
        "Labels: end-of-day, fixed-income",
        "Time index: valuation_date, cadence 1d",
        "",
        "# Namespace",
        "Name: valmer",
        "Description: Data delivered by Valmer.",
        "",
        "# Columns",
        "valuation_date (date): Valuation date. Business day the values apply to.",
        "isin (string): ISIN. Bond identifier.",
        "clean_price (float): Clean price. Price excluding accrued interest, per 100 nominal.",
        "dirty_price (float): Dirty price.",
        "ytm (float, logical name yield_to_maturity): Yield. Annual yield to maturity, in percent.",
        "asset_uid (uuid)",
    ])
    bare = render_document(SimpleNamespace(identifier=None, physical_schema="", physical_table_name="t",
                                           description=" "))
    assert bare == "# Table\nPhysical table: t"
    assert "Unknown" not in VALMER and "Unknown" not in bare


def test_encrypted_columns_say_so_in_the_document():
    from metatables.api.backend.search.documents import column_line

    line = column_line(column("api_key", "string", "API key", "Broker key.", encryption={"secret": "K"}))
    assert line == "api_key (string, encrypted: values cannot be read or compared in SQL): API key. Broker key."
    assert column_line(column("isin", "string")) == "isin (string)"


def test_chunks_repeat_the_table_header_and_respect_the_budget():
    chunks = document_chunks(VALMER)
    assert len(chunks) == 2
    assert chunks[0].startswith("# Table") and "# Namespace" in chunks[0] and "# Columns" not in chunks[0]
    assert chunks[1].startswith("Identifier: valmer_mx_sovereign_eod\nDescription: Daily")
    assert chunks[1].count("\n") == 3 + 6
    wide = render_document(
        SimpleNamespace(identifier="wide", physical_schema="", physical_table_name="wide", description="Wide."),
        columns=[column(f"measure_{n}", "float", f"Measure {n}", "A measured quantity in units.") for n in range(200)],
    )
    column_chunks = document_chunks(wide)[1:]
    assert 9 <= len(column_chunks) <= 14
    assert all(len(chunk) <= 1200 and chunk.startswith("Identifier: wide\nDescription: Wide.")
               for chunk in column_chunks)
    assert sum(chunk.count("measure_") for chunk in column_chunks) == 200
    assert [name for name, _line in parse_document(VALMER).columns][-2:] == ["ytm", "asset_uid"]


def test_terms_split_identifiers_stem_and_drop_stopwords():
    assert terms("clean_price") == ["clean", "price"]
    assert terms("closePrice of the ISINs") == ["close", "price", "isin"]
    assert terms("Bond prices") == ["bond", "price"]
    assert terms("Bonos") == ["bono"]


def test_keyword_ranking_rewards_description_and_column_matches_together():
    def doc(text):
        uid = uuid4()
        return index_document(uid, "hash", text)

    both = doc("# Table\nDescription: Mexican government bonds.\n\n# Columns\nclean_price (float): Clean price.")
    description_only = doc("# Table\nDescription: Corporate bond ratings.\n\n# Columns\nrating (string): Rating.")
    columns_only = doc("# Table\nDescription: Equity closes.\n\n# Columns\nclose_price (float): Close price.")
    unrelated = doc("# Table\nDescription: Weather stations.\n\n# Columns\ntemperature (float): Temperature.")
    query = terms("bond prices")
    ranking = keyword_ranking([unrelated, columns_only, description_only, both], query)
    assert ranking[0] == both.uid
    assert unrelated.uid not in ranking
    assert matched_columns(both, query) == ["clean_price"]
    assert matched_columns(description_only, query) == []
    described = doc("# Table\nDescription: Bonds.\n\n# Columns\n"
                    "isin (string): ISIN. Bond identifier.\n"
                    "ytm (float, logical name yield_to_maturity): Yield.")
    assert matched_columns(described, terms("bond yield")) == ["ytm"]


def test_rank_fusion_prefers_tables_found_by_both_rankings():
    first, second, third = uuid4(), uuid4(), uuid4()
    scores = fuse([first, second], [third, second])
    assert max(scores, key=scores.get) == second
    assert set(scores) == {first, second, third}
