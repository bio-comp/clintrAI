# clintrai/metaflow/embeddings.py
"""Embedding generation functions for clinical trials pipeline."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypedDict

from loguru import logger
import polars as pl
from sentence_transformers import SentenceTransformer
import torch

from clintrai.processing.schema import EMBEDDING_TEXT_COLUMNS

if TYPE_CHECKING:
    from collections.abc import Sequence


class EmbeddingStats(TypedDict, total=False):
    """Statistics or error metadata from embedding generation."""

    total_embeddings: int
    embedding_dimension: int
    model_name: str
    device: str
    error: str
    output_path: str


def load_embedding_model(model_name: str, device: str | None = None) -> tuple[Any, str]:
    """
    Load sentence transformer model.

    Args:
        model_name: Name of the model to load
        device: Device to use (cuda/cpu), auto-detect if None

    Returns:
        tuple: (model, device_used)
    """
    if device is None:
        device = "cuda" if torch.cuda.is_available() else "cpu"

    logger.info(f"Loading embedding model {model_name} on {device}")
    model = SentenceTransformer(model_name, device=device)

    return model, device


def prepare_texts_for_embedding(
    dataframe: pl.DataFrame,
    text_columns: Sequence[str],
    max_length: int = 500,
) -> tuple[list[str], list[str]]:
    """
    Prepare texts from dataframe for embedding generation using vectorized operations.

    Args:
        dataframe: Polars DataFrame with text data
        text_columns: List of column names to combine for embedding
        max_length: Maximum length per text field

    Returns:
        tuple: (texts_list, nct_ids_list)
    """
    # Vectorized text preparation
    text_exprs: list[pl.Expr] = []
    for col in text_columns:
        if col == "brief_summary":
            # Limit summary length
            text_exprs.append(pl.col(col).fill_null("").str.slice(0, max_length))
        else:
            text_exprs.append(pl.col(col).fill_null(""))

    # Combine text columns, normalize outer whitespace, and filter non-empty texts
    df_with_text = dataframe.with_columns(
        pl.concat_str(text_exprs, separator=" ")
        .str.strip_chars()
        .alias("combined_text")
    ).filter(pl.col("combined_text").str.len_chars() > 0)

    texts: list[str] = df_with_text["combined_text"].to_list()
    nct_ids: list[str] = df_with_text["nct_id"].to_list()

    logger.info(f"Prepared {len(texts)} texts for embedding")
    return texts, nct_ids


def create_embeddings_dataframe(
    nct_ids: Sequence[str], embeddings: Sequence[Sequence[float]]
) -> pl.DataFrame:
    """
    Create a Polars DataFrame with embeddings.

    Args:
        nct_ids: List of NCT identifiers
        embeddings: List of embedding vectors

    Returns:
        pl.DataFrame: DataFrame with nct_id and embedding columns
    """
    return pl.DataFrame(
        {
            "nct_id": list(nct_ids),
            "embedding": [list(vector) for vector in embeddings],
        }
    )


def generate_embeddings(
    dataframe: pl.DataFrame,
    model_name: str = "sentence-transformers/all-MiniLM-L6-v2",
    text_columns: Sequence[str] | None = None,
    batch_size: int = 32,
    device: str | None = None,
) -> tuple[pl.DataFrame, EmbeddingStats]:
    """
    Generate embeddings for clinical trial texts using vectorized operations.

    Args:
        dataframe: Polars DataFrame with text data
        model_name: Name of the embedding model
        text_columns: Columns to use for embedding (default: title, brief_summary)
        batch_size: Batch size for processing
        device: Device to use (cuda/cpu)

    Returns:
        tuple: (embeddings_dataframe, statistics_dict)
    """
    columns = (
        list(text_columns) if text_columns is not None else list(EMBEDDING_TEXT_COLUMNS)
    )

    try:
        # Load model
        model, device_used = load_embedding_model(model_name, device)

        # Prepare texts using vectorized operations
        texts, nct_ids = prepare_texts_for_embedding(dataframe, columns)

        if not texts:
            logger.warning("No texts to embed")
            return create_empty_embeddings_dataframe(), {"error": "No texts to embed"}

        # Generate embeddings - let SentenceTransformer handle batching
        logger.info(f"Generating embeddings for {len(texts)} texts")
        embeddings: list[list[float]] = model.encode(
            texts,
            batch_size=batch_size,
            show_progress_bar=True,
            convert_to_tensor=False,
        ).tolist()

        # Create dataframe
        embeddings_df = create_embeddings_dataframe(nct_ids, embeddings)

        # Statistics
        stats: EmbeddingStats = {
            "total_embeddings": len(embeddings_df),
            "embedding_dimension": len(embeddings[0]) if embeddings else 0,
            "model_name": model_name,
            "device": device_used,
        }

        logger.info(
            f"Generated {stats['total_embeddings']} embeddings "
            f"with dimension {stats['embedding_dimension']}"
        )

        return embeddings_df, stats

    except Exception as e:
        logger.error(f"Embedding generation failed: {e}")
        return create_empty_embeddings_dataframe(), {"error": str(e)}


def create_empty_embeddings_dataframe() -> pl.DataFrame:
    """
    Create an empty embeddings DataFrame.

    Returns:
        pl.DataFrame: Empty DataFrame with expected schema
    """
    return pl.DataFrame(
        schema={
            "nct_id": pl.String,
            "embedding": pl.List(pl.Float64),
        }
    )
