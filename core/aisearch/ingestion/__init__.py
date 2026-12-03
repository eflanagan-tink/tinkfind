"""Ingestion pipeline: clean, chunk, embed, upsert. See :mod:`aisearch.ingestion.service`."""

from aisearch.ingestion.service import DocumentRejected, IngestionService

__all__ = ["DocumentRejected", "IngestionService"]
