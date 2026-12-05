"""Property-based invariant tests for hybrid retrieval using Hypothesis."""

from __future__ import annotations

import copy
import math

from hypothesis import given
from hypothesis import strategies as st

from clintrai.analytics.retrieval import (
    HybridRetrievalQuery,
    _minmax_normalize,
    hybrid_retrieve,
)

_FINITE_FLOATS = st.floats(
    min_value=-1e6,
    max_value=1e6,
    allow_nan=False,
    allow_infinity=False,
)


@given(st.lists(_FINITE_FLOATS, min_size=0, max_size=40))
def test_minmax_normalize_bounds_and_order_preservation(scores: list[float]) -> None:
    """Normalized scores stay in [0, 1], preserve length, and preserve weak order."""
    normalized = _minmax_normalize(scores)
    assert len(normalized) == len(scores)
    assert all(0.0 <= value <= 1.0 for value in normalized)

    for left_idx in range(len(scores)):
        for right_idx in range(len(scores)):
            if scores[left_idx] < scores[right_idx]:
                assert normalized[left_idx] <= normalized[right_idx] + 1e-12


@given(
    records=st.lists(
        st.fixed_dictionaries(
            {
                "document_chunk_id": st.integers(min_value=1, max_value=10_000),
                "nct_id": st.from_regex(r"NCT[0-9]{4}", fullmatch=True),
                "chunk_text": st.text(
                    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ",
                    min_size=0,
                    max_size=60,
                ),
                "country": st.sampled_from(["US", "CA", "DE"]),
                "embedding": st.lists(
                    st.floats(
                        min_value=-10.0,
                        max_value=10.0,
                        allow_nan=False,
                        allow_infinity=False,
                    ),
                    min_size=3,
                    max_size=3,
                ),
            }
        ),
        min_size=0,
        max_size=25,
    ),
    query_text=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz ",
        min_size=0,
        max_size=30,
    ),
    query_embedding=st.one_of(
        st.none(),
        st.lists(
            st.floats(
                min_value=-10.0,
                max_value=10.0,
                allow_nan=False,
                allow_infinity=False,
            ),
            min_size=3,
            max_size=3,
        ),
    ),
    target_country=st.sampled_from(["US", "CA", "DE"]),
    top_k=st.integers(min_value=1, max_value=10),
    min_score=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
)
def test_hybrid_retrieve_invariants(
    records: list[dict[str, object]],
    query_text: str,
    query_embedding: list[float] | None,
    target_country: str,
    top_k: int,
    min_score: float,
) -> None:
    """Hybrid retrieval preserves filter, top-k, threshold, ordering, and immutability invariants."""
    original = copy.deepcopy(records)
    query = HybridRetrievalQuery(
        query_text=query_text,
        query_embedding=query_embedding,
        metadata_filters={"country": target_country},
        top_k=top_k,
        min_combined_score=min_score,
    )

    results = hybrid_retrieve(records, query)

    assert records == original
    assert len(results) <= top_k

    previous_key: tuple[float, float, float] | None = None
    for row in results:
        assert row["country"] == target_country
        combined = row["combined_score"]
        semantic = row["semantic_score"]
        lexical = row["lexical_score"]
        assert isinstance(combined, float)
        assert isinstance(semantic, float)
        assert isinstance(lexical, float)
        assert not math.isnan(combined)
        assert combined >= min_score
        current_key = (combined, semantic, lexical)
        if previous_key is not None:
            assert current_key <= previous_key
        previous_key = current_key
