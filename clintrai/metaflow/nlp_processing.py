# clintrai/metaflow/nlp_processing.py
"""NLP processing functions for clinical trials pipeline."""

from __future__ import annotations

from collections import Counter
import subprocess
import sys
from typing import TYPE_CHECKING, Any, TypedDict

from loguru import logger
import nltk
from nltk.corpus import stopwords
import polars as pl
import spacy

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from spacy.language import Language


class NLPFeatures(TypedDict):
    """Extracted NLP metrics for a single study text."""

    token_count: int
    unique_tokens: int
    lexical_diversity: float
    entity_count: int
    top_words: dict[str, int]
    named_entities: list[tuple[str, str]]


class _PolarsNLPFeatures(TypedDict):
    """Parquet-safe native Polars struct representation for a single study text."""

    token_count: int
    unique_tokens: int
    lexical_diversity: float
    entity_count: int
    top_words: list[dict[str, str | int]]
    named_entities: list[dict[str, str]]


TOP_WORD_STRUCT_DTYPE = pl.Struct(
    [pl.Field("word", pl.String), pl.Field("count", pl.Int64)]
)
NAMED_ENTITY_STRUCT_DTYPE = pl.Struct(
    [pl.Field("text", pl.String), pl.Field("label", pl.String)]
)
NLP_FEATURES_STRUCT_DTYPE = pl.Struct(
    [
        pl.Field("token_count", pl.Int64),
        pl.Field("unique_tokens", pl.Int64),
        pl.Field("lexical_diversity", pl.Float64),
        pl.Field("entity_count", pl.Int64),
        pl.Field("top_words", pl.List(TOP_WORD_STRUCT_DTYPE)),
        pl.Field("named_entities", pl.List(NAMED_ENTITY_STRUCT_DTYPE)),
    ]
)
NLP_OUTPUT_SCHEMA: dict[str, pl.DataType | type[pl.DataType]] = {
    "nct_id": pl.String,
    "token_count": pl.Int64,
    "unique_tokens": pl.Int64,
    "lexical_diversity": pl.Float64,
    "entity_count": pl.Int64,
    "top_words": pl.List(TOP_WORD_STRUCT_DTYPE),
    "named_entities": pl.List(NAMED_ENTITY_STRUCT_DTYPE),
}


class NLPAggregateStats(TypedDict, total=False):
    """Aggregate statistics across combined NLP shard outputs."""

    total_processed: int
    avg_token_count: float
    avg_lexical_diversity: float
    total_unique_entities: int
    failed_shards: int
    successful_shards: int
    output_path: str


def load_spacy_model(
    model_name: str = "en_core_web_sm", allow_download: bool = False
) -> Language:
    """
    Load spaCy model with optional download fallback.

    Args:
        model_name: Name of the spaCy model to load
        allow_download: Whether to download model if not found (dev mode only)

    Returns:
        spacy.Language: Loaded spaCy model

    Raises:
        OSError: If model not found and download not allowed
    """
    try:
        return spacy.load(model_name)
    except OSError as e:
        if allow_download:
            logger.warning(
                f"Model {model_name} not found. Downloading (dev mode only). "
                "For production, pre-install models in container."
            )
            subprocess.run(
                [sys.executable, "-m", "spacy", "download", model_name], check=True
            )
            return spacy.load(model_name)
        else:
            logger.error(
                f"spaCy model '{model_name}' not found. "
                "For production, ensure models are pre-installed in the container. "
                "For development, set allow_download=True."
            )
            raise OSError(
                f"Model '{model_name}' not available. Pre-install in production environment."
            ) from e


def get_stopwords(language: str = "english") -> set[str]:
    """
    Get NLTK stopwords with automatic download if needed.

    Args:
        language: Language for stopwords

    Returns:
        set: Set of stopwords
    """
    try:
        nltk.data.find("stopwords")
    except LookupError:
        logger.info("Downloading NLTK stopwords")
        nltk.download("stopwords")

    return set(stopwords.words(language))


def extract_nlp_features(
    text: str,
    nlp_model: Language,
    stop_words: Collection[str],
    max_text_length: int = 1000000,
) -> NLPFeatures:
    """
    Extract NLP features from text.

    Args:
        text: Text to process
        nlp_model: Loaded spaCy model
        stop_words: Set of stopwords
        max_text_length: Maximum text length to process

    Returns:
        dict: Extracted NLP features
    """
    # Process with spaCy (limit text length)
    doc = nlp_model(text[:max_text_length])

    # Extract tokens excluding spaCy and provided stopwords
    tokens = [
        lowered
        for token in doc
        if not token.is_stop
        and token.is_alpha
        and (lowered := token.text.lower()) not in stop_words
    ]

    # Extract named entities
    entities = [(ent.text, ent.label_) for ent in doc.ents]

    # Calculate metrics
    word_freq = Counter(tokens)
    lexical_diversity = len(set(tokens)) / len(tokens) if tokens else 0.0

    return {
        "token_count": len(tokens),
        "unique_tokens": len(set(tokens)),
        "lexical_diversity": lexical_diversity,
        "entity_count": len(entities),
        "top_words": dict(word_freq.most_common(10)),
        "named_entities": entities[:20],  # Limit to top 20
    }


def process_shard(
    shard_path: str | Path,
    text_columns: Sequence[str],
    nlp_model: Language,
    stop_words: Collection[str],
) -> pl.DataFrame:
    """
    Process NLP for a single data shard using vectorized operations.

    Args:
        shard_path: Path to the shard file
        text_columns: List of text column names to process
        nlp_model: Loaded spaCy model
        stop_words: Set of stopwords

    Returns:
        pl.DataFrame: DataFrame with NLP features
    """
    logger.info(f"Processing shard: {shard_path}")

    # Load shard data
    df = pl.read_parquet(shard_path)
    if len(df) == 0:
        return pl.DataFrame(schema=NLP_OUTPUT_SCHEMA)

    # Combine text columns into a single column
    text_exprs = [pl.col(c).fill_null("").cast(pl.Utf8) for c in text_columns]
    df = df.with_columns(
        pl.concat_str(text_exprs, separator=" ").alias("combined_text")
    )

    # Convert extracted features into native Parquet-serializable Polars structs
    def process_text(text: str | None) -> _PolarsNLPFeatures:
        """Process a single text entry into native Polars-typed struct values."""
        if text and text.strip():
            extracted = extract_nlp_features(text, nlp_model, stop_words)
            return {
                "token_count": extracted["token_count"],
                "unique_tokens": extracted["unique_tokens"],
                "lexical_diversity": extracted["lexical_diversity"],
                "entity_count": extracted["entity_count"],
                "top_words": [
                    {"word": word, "count": count}
                    for word, count in extracted["top_words"].items()
                ],
                "named_entities": [
                    {"text": ent_text, "label": label}
                    for ent_text, label in extracted["named_entities"]
                ],
            }
        return {
            "token_count": 0,
            "unique_tokens": 0,
            "lexical_diversity": 0.0,
            "entity_count": 0,
            "top_words": [],
            "named_entities": [],
        }

    # Apply NLP processing to combined text
    features_df = df.select(
        pl.col("nct_id").cast(pl.String),
        pl.col("combined_text")
        .map_elements(
            process_text,
            return_dtype=NLP_FEATURES_STRUCT_DTYPE,
        )
        .alias("features"),
    ).unnest("features")

    return features_df


def _scalar_to_float(value: Any) -> float:
    """Convert an optional Polars scalar aggregation result to float."""
    if value is None:
        return 0.0
    return float(value)


def _scalar_to_int(value: Any) -> int:
    """Convert an optional Polars scalar aggregation result to int."""
    if value is None:
        return 0
    return int(value)


def combine_nlp_results(
    nlp_dataframes: Sequence[pl.DataFrame],
) -> tuple[pl.DataFrame, NLPAggregateStats]:
    """
    Combine NLP results from multiple shards.

    Args:
        nlp_dataframes: List of Polars DataFrames with NLP features

    Returns:
        tuple: (combined_dataframe, aggregate_statistics)
    """
    logger.info(f"Combining {len(nlp_dataframes)} NLP result shards")

    if nlp_dataframes:
        combined_df = pl.concat(nlp_dataframes)
    else:
        combined_df = pl.DataFrame(schema=NLP_OUTPUT_SCHEMA)

    # Calculate aggregate statistics
    stats: NLPAggregateStats = {
        "total_processed": len(combined_df),
        "avg_token_count": (
            _scalar_to_float(combined_df["token_count"].mean())
            if len(combined_df) > 0
            else 0.0
        ),
        "avg_lexical_diversity": (
            _scalar_to_float(combined_df["lexical_diversity"].mean())
            if len(combined_df) > 0
            else 0.0
        ),
        "total_unique_entities": (
            _scalar_to_int(combined_df["entity_count"].sum())
            if len(combined_df) > 0
            else 0
        ),
    }

    logger.info(f"Combined {stats['total_processed']:,} NLP-processed records")

    return combined_df, stats
